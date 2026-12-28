"""``POST /api/v1/auth/telegram``: exchange Telegram ``initData`` for a session.

Public endpoint (no Bearer token). Steps:

1. the body must be a JSON object with exactly one string field ``init_data`` → else 400;
2. Mini App auth must be configured (``Feature.MINIAPP_AUTH``) and the users storage
   available → else 503;
3. ``verify_init_data`` → any failure is 401, the reason is not returned;
4. the user is looked up by Telegram ID with ``UsersService.open_app``, which also stores
   the signed ``language_code`` as the user's language unless the user chose one by hand —
   never created: the record comes only from ``/start`` → missing: 403
   ``user_not_registered``; storage error: 503;
5. ``SessionTokenService.issue`` → ``access_token``, ``token_type``,
   ``expires_in``.

``POST /api/v1/auth/guest`` gives a website visitor without Telegram a guest
session of the same form (``SessionResponse``), if ``WEB_GUEST_ENABLED`` is on. The body is
exactly ``{}``: a visitor claims nothing, and nothing is stored. There is no cookie, so a
foreign site cannot use somebody's session; it cannot get one from its own pages either
(no CORS, and a request with a foreign ``Sec-Fetch-Site`` or ``Origin`` is refused).

Neither ``initData``, the bot token, the hash, the session token nor any Telegram user
data is stored or logged; logs carry only fixed reason codes and exception class names.
There is no cache of used ``initData``: the same string can be
exchanged again until it expires.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import ConfigurationError, Feature, Settings
from app.core.errors import ApiError
from app.core.ratelimit import RateLimits, client_ip, client_network
from app.modules.auth.initdata import InitDataError, InitDataErrorReason, verify_init_data
from app.modules.auth.schemas import SessionResponse, TelegramAuthRequest
from app.modules.auth.sessions import SessionTokenError, SessionTokenService
from app.modules.users.schemas import UserProfile

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

MAX_BODY_BYTES = 32 * 1024  # initData is at most 4096 characters; JSON escapes may grow it
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class UserLookup(Protocol):
    """The only part of ``UsersService`` this endpoint may use: no creation."""

    def open_app(
        self, telegram_user_id: int, telegram_language_code: str | None
    ) -> UserProfile | None: ...


@dataclass(frozen=True, slots=True)
class MiniAppAuth:
    """What the endpoint needs from the settings, checked once at start-up."""

    bot_token: SecretStr = field(repr=False)
    initdata_max_age: int
    sessions: SessionTokenService


def miniapp_auth_from_settings(settings: Settings) -> MiniAppAuth | None:
    """``None`` (the endpoint answers 503) unless ``Feature.MINIAPP_AUTH`` is usable."""
    problem: str | None = None
    sessions: SessionTokenService | None = None
    try:
        settings.require(Feature.MINIAPP_AUTH)
        sessions = SessionTokenService.from_settings(settings)
    except (ConfigurationError, SessionTokenError) as exc:
        problem = str(exc)  # names variables or a fixed reason, never values
    if sessions is None or settings.telegram_bot_token is None:
        logger.warning(
            "Mini App auth is disabled (POST /api/v1/auth/telegram answers 503): %s", problem
        )
        return None
    return MiniAppAuth(settings.telegram_bot_token, settings.initdata_max_age, sessions)


def guest_sessions_from_settings(settings: Settings) -> SessionTokenService | None:
    """``None`` unless ``WEB_GUEST_ENABLED`` is on and ``SESSION_SIGNING_KEY`` is usable."""
    if not settings.web_guest_enabled:
        return None
    problem: str | None = None
    sessions: SessionTokenService | None = None
    try:
        settings.require(Feature.WEB_GUEST)
        sessions = SessionTokenService.from_settings(settings)
    except (ConfigurationError, SessionTokenError) as exc:
        problem = str(exc)  # names variables or a fixed reason, never values
    if sessions is None:
        logger.warning("Guest access is on but unusable (it answers 503): %s", problem)
    return sessions


def _bad_request() -> ApiError:
    return ApiError(400, "bad_request", headers=dict(NO_STORE))


def _refused(status: int, code: str) -> ApiError:
    """401/403 of the exchange: like 400 and the session itself, never stored by a cache
    (the contract tests found these answers without ``no-store``)."""
    return ApiError(status, code, headers=dict(NO_STORE))


def _unavailable() -> ApiError:
    return ApiError(503, "service_unavailable", retryable=True)


def _rate_limited(retry_after: int, limiter: str) -> ApiError:
    logger.info("Mini App auth refused: rate limit exceeded (%s)", limiter)
    return ApiError(429, "rate_limited", retryable=True, headers={"Retry-After": str(retry_after)})


async def read_init_data(request: Request) -> str:
    """Step 1: the ``init_data`` string of a strict JSON body, else 400.

    First of all, the per-IP limit (before the body or initData is looked at).
    """
    limits: RateLimits | None = getattr(request.app.state, "rate_limits", None)
    if limits is not None and limits.auth_ip is not None:
        retry_after = limits.auth_ip.hit(client_ip(request.scope, limits.trusted_proxies))
        if retry_after is not None:
            raise _rate_limited(retry_after, "auth_ip")
    parsed = await _json_object(request)
    if set(parsed) != {"init_data"}:
        raise _bad_request()
    init_data = parsed["init_data"]
    if not isinstance(init_data, str):
        raise _bad_request()
    return init_data


async def _json_object(request: Request) -> dict[str, object]:
    """A small strict JSON object (declared as JSON, no duplicate keys), else 400."""
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise _bad_request()
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise _bad_request()
    parsed: object = None
    try:
        parsed = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):  # UnicodeDecodeError, JSONDecodeError, ours
        parsed = None
    if not isinstance(parsed, dict):
        raise _bad_request()
    return parsed


def _is_same_site_page(request: Request) -> bool:
    """Whether a browser request comes from our own page: ``Sec-Fetch-Site`` (a page cannot
    set it) or, without it, ``Origin`` against ``Host`` and ``MINIAPP_URL``. Without both
    headers there is no foreign page to protect from."""
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site == "same-origin"
    origin = request.headers.get("origin")
    if origin is None:
        return True
    try:
        host = urlsplit(origin).netloc.lower()
    except ValueError:
        return False
    settings: Settings = request.app.state.settings
    own = {request.headers.get("host", "").lower(), urlsplit(settings.miniapp_url or "").netloc}
    return host != "" and host in own


async def check_guest_request(request: Request) -> None:
    """The per-network limit, the switch, the page's origin, then the body ``{}``."""
    limits: RateLimits | None = getattr(request.app.state, "rate_limits", None)
    if limits is not None and limits.auth_ip is not None:
        # Its own key: guests cannot use up the Telegram exchange of the same address.
        key = ("guest", client_network(client_ip(request.scope, limits.trusted_proxies)))
        retry_after = limits.auth_ip.hit(key)
        if retry_after is not None:
            raise _rate_limited(retry_after, "auth_ip, guest")
    if not request.app.state.settings.web_guest_enabled:
        raise _refused(403, "guest_access_disabled")
    if not _is_same_site_page(request):
        logger.info("Guest session refused: request of another site")
        raise _refused(403, "forbidden")
    if await _json_object(request):
        raise _bad_request()


@router.post(
    "/guest",
    response_model=SessionResponse,
    responses={
        400: {"description": "Malformed body (it must be the empty JSON object)"},
        403: {"description": "guest_access_disabled, or a request of another site"},
        429: {"description": "rate_limited: too many requests (Retry-After)"},
        503: {"description": "Guest sessions are not configured"},
    },
    dependencies=[Depends(check_guest_request)],
)
def start_guest_session(request: Request) -> JSONResponse:
    state = request.app.state
    sessions: SessionTokenService | None = state.guest_sessions
    if sessions is None:
        raise _unavailable()
    issued = sessions.issue_guest(now=state.clock())
    body = SessionResponse(
        access_token=issued.token,
        token_type="bearer",  # noqa: S106 (the scheme name, not a secret)
        expires_in=sessions.guest_ttl,
    )
    return JSONResponse(content=body.model_dump(), headers=NO_STORE)


@router.post(
    "/telegram",
    response_model=SessionResponse,
    responses={
        400: {"description": "Malformed body"},
        401: {"description": "initData is invalid or expired"},
        403: {"description": "user_not_registered: start the bot with /start first"},
        429: {"description": "rate_limited: too many requests (Retry-After)"},
        503: {"description": "Mini App auth or the database is unavailable"},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": TelegramAuthRequest.model_json_schema()}},
        }
    },
)
def exchange_init_data(request: Request, init_data: str = Depends(read_init_data)) -> JSONResponse:
    # Plain ``def``: FastAPI runs it in the threadpool (synchronous database layer).
    state = request.app.state
    auth: MiniAppAuth | None = state.miniapp_auth
    users: UserLookup | None = state.users
    if auth is None or users is None:
        raise _unavailable()
    clock: Callable[[], float] = state.clock
    now = clock()

    reason: InitDataErrorReason | None = None
    try:
        verified = verify_init_data(
            init_data,
            bot_token=auth.bot_token.get_secret_value(),
            now=now,
            max_age=auth.initdata_max_age,
        )
    except InitDataError as exc:
        reason = exc.reason
    if reason is InitDataErrorReason.CONFIGURATION:
        raise _unavailable()
    if reason is not None:
        logger.info("Mini App auth refused: initData %s", reason.value)
        raise _refused(401, "unauthorized")

    # Per-Telegram-user limit, only after the signature proved the ID.
    limits: RateLimits | None = getattr(state, "rate_limits", None)
    if limits is not None and limits.auth_user is not None:
        retry_after = limits.auth_user.hit(verified.telegram_user_id)
        if retry_after is not None:
            raise _rate_limited(retry_after, "auth_user")

    storage_error: str | None = None
    profile: UserProfile | None = None
    try:
        profile = users.open_app(verified.telegram_user_id, verified.language_code)
    except SQLAlchemyError as exc:
        storage_error = type(exc).__name__  # driver messages may contain host or user names
    if storage_error is not None:
        logger.warning("Mini App auth: user lookup failed (%s)", storage_error)
        raise _unavailable()
    if profile is None:
        logger.info("Mini App auth refused: user not registered")
        raise _refused(403, "user_not_registered")

    issued = auth.sessions.issue(profile.id, profile.telegram_user_id, now=now)
    body = SessionResponse(
        access_token=issued.token,
        token_type="bearer",  # noqa: S106 - the OAuth token type, not a secret
        expires_in=auth.sessions.ttl,
    )
    return JSONResponse(content=body.model_dump(), headers=NO_STORE)


class _RejectedJson(ValueError):
    pass


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    if len(pairs) != len({key for key, _ in pairs}):
        raise _RejectedJson
    return dict(pairs)


def _reject_constant(_: str) -> object:
    raise _RejectedJson
