"""Private-by-default protection of ``/api/v1/*``. A pure ASGI middleware checks every HTTP
request whose path is ``/api/v1`` or starts with ``/api/v1/``, before routing — so a new
route is protected however it is registered (``api_v1_router``, a nested router, or
``app.get`` directly), and FastAPI's nested ``_IncludedRouter`` structure does not matter.
Only the exact (HTTP method, path) pairs of the allowlist (``PUBLIC_API_V1_ROUTES`` in
``app.api``) skip the check; another method on a public path is private. ``/health`` and
``/ready`` are outside the prefix. The path is taken as Starlette routing sees it:
``scope["path"]`` without ``scope["root_path"]`` (same rule as
``starlette._utils.get_route_path``, reimplemented here), so ``uvicorn --root-path`` cannot
move a route out of the check. Only the ASGI server sets ``root_path``; a client's
``X-Forwarded-Prefix`` header is not read. WebSocket connections under the prefix are always
refused before ``accept`` (close code 1008): there are no public WebSocket routes and a
browser cannot send the header. For a private request: 1. exactly one ``Authorization:
Bearer <token>`` header → else 401; 2. Mini App auth configured and the users storage
present → else 503; 3. ``SessionTokenService.verify`` → any failure 401; 4. Bearer`` and
never say which check failed. Logs contain fixed reason codes and exception class names
only.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass, field

import anyio.to_thread
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.status import WS_1008_POLICY_VIOLATION
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from app.core.errors import error_body
from app.modules.auth.sessions import SessionTokenError, SessionTokenErrorReason
from app.modules.users.schemas import UserProfile

logger = logging.getLogger(__name__)

STATE_KEY = "current_user"
_BEARER = re.compile(r"Bearer +([A-Za-z0-9._~+/=-]+)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class CurrentUser:
    """The authenticated user of a private request; values hidden from ``repr``."""

    user_id: int = field(repr=False)  # users.id
    telegram_user_id: int = field(repr=False)
    language: str = field(repr=False)  # users.language (one of the five)


@dataclass(frozen=True, slots=True)
class _Refusal:
    status_code: int
    code: str
    log: str
    retry_after: int | None = None


_UNAUTHORIZED = "unauthorized"


def _unauthorized(log: str) -> _Refusal:
    return _Refusal(401, _UNAUTHORIZED, log)


def _unavailable(log: str) -> _Refusal:
    return _Refusal(503, "service_unavailable", log)


def authenticate(authorization: list[str], state: object, now: float) -> CurrentUser | _Refusal:
    """Steps 1–4 (synchronous: runs in a worker thread because of the database)."""
    if len(authorization) != 1:
        return _unauthorized("authorization header missing or repeated")
    match = _BEARER.fullmatch(authorization[0].strip())
    if match is None:
        return _unauthorized("authorization header is not a bearer token")
    auth = getattr(state, "miniapp_auth", None)
    users = getattr(state, "users", None)
    if auth is None or users is None:
        return _unavailable("Mini App auth or users storage not configured")

    reason: SessionTokenErrorReason | None = None
    try:
        claims = auth.sessions.verify(match.group(1), now=now)
    except SessionTokenError as exc:
        reason = exc.reason
    if reason is SessionTokenErrorReason.CONFIGURATION:
        return _unavailable("session tokens not configured")
    if reason is not None:
        return _unauthorized(f"session token {reason.value}")

    # Per-user limit, keyed by the signed users.id, before the database.
    limits = getattr(state, "rate_limits", None)
    limiter = getattr(limits, "api_user", None)
    if limiter is not None:
        retry_after = limiter.hit(claims.user_id)
        if retry_after is not None:
            return _Refusal(429, "rate_limited", "rate limit exceeded (api_user)", retry_after)

    storage_error: str | None = None
    profile: UserProfile | None = None
    try:
        profile = users.get(claims.telegram_user_id)
    except SQLAlchemyError as exc:
        storage_error = type(exc).__name__
    if storage_error is not None:
        return _unavailable(f"user lookup failed ({storage_error})")
    if profile is None:
        return _unauthorized("user not found")
    if profile.id != claims.user_id or profile.telegram_user_id != claims.telegram_user_id:
        return _unauthorized("user does not match the token")
    return CurrentUser(profile.id, profile.telegram_user_id, profile.language)


def route_path(scope: Scope) -> str:
    """The path Starlette routing matches: ``path`` without ``root_path``.

    Mirrors ``starlette._utils.get_route_path`` (Starlette 1.x) without importing a
    private function; a test pins the two together.
    """
    path: str = scope["path"]
    root_path: str = scope.get("root_path", "")
    if not root_path or not path.startswith(root_path):
        return path
    if path == root_path:
        return ""
    if path[len(root_path)] == "/":
        return path[len(root_path) :]
    return path


class SessionAuthMiddleware:
    def __init__(
        self, app: ASGIApp, *, prefix: str, public_routes: Collection[tuple[str, str]]
    ) -> None:
        self.app = app
        self.prefix = prefix.rstrip("/")
        self.public_routes = frozenset(public_routes)

    def is_private(self, method: str | None, path: str) -> bool:
        """``method`` is ``None`` for a WebSocket: never public."""
        under_prefix = path == self.prefix or path.startswith(self.prefix + "/")
        return under_prefix and (method, path) not in self.public_routes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        method = scope["method"] if scope["type"] == "http" else None
        if not self.is_private(method, route_path(scope)):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            logger.info("API request refused: websocket under the private prefix")
            await WebSocketClose(code=WS_1008_POLICY_VIOLATION)(scope, receive, send)
            return
        state = scope["app"].state
        clock: Callable[[], float] = state.clock
        authorization = Headers(scope=scope).getlist("authorization")
        result = await anyio.to_thread.run_sync(authenticate, authorization, state, clock())
        if isinstance(result, _Refusal):
            logger.info("API request refused: %s", result.log)
            retryable = result.status_code in (429, 503)
            headers: dict[str, str] | None = None
            if result.status_code == 401:
                headers = {"WWW-Authenticate": "Bearer"}
            elif result.retry_after is not None:
                headers = {"Retry-After": str(result.retry_after)}
            response = JSONResponse(
                status_code=result.status_code,
                content=error_body(result.code, retryable=retryable),
                headers=headers,
            )
            await response(scope, receive, send)
            return
        scope.setdefault("state", {})[STATE_KEY] = result
        await self.app(scope, receive, send)
