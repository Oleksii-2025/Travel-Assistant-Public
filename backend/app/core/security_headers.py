"""Security headers on every HTTP response.

A pure ASGI middleware that wraps the WHOLE application, including Starlette's
ServerErrorMiddleware, so unhandled 500 answers get the headers too (see
``install_security_headers``). On each ``http.response.start`` it removes any copies of
the headers it manages and sets exactly one of each — no duplicates, no conflicts:

* ``Content-Security-Policy`` or ``Content-Security-Policy-Report-Only`` (``CSP_MODE``;
  report-only by default, enforce only by an explicit setting), never both:
  - HTML (the Mini App index and SPA fallback): a strict policy — only the app's own
    origin plus ``https://telegram.org`` for the official Web Apps script; no
    ``unsafe-inline``, no ``unsafe-eval``, no wildcard; ``frame-ancestors`` from
    ``CSP_FRAME_ANCESTORS`` (Telegram Web);
  - everything else (JSON, assets): ``default-src 'none'; frame-ancestors 'none'``;
  - ``/docs`` and ``/redoc`` outside production: no CSP (Swagger UI uses a CDN and inline
    code; in production these paths do not exist);
* ``X-Content-Type-Options: nosniff``;
* ``Referrer-Policy: strict-origin-when-cross-origin`` (same as the meta tag of index.html);
* ``Permissions-Policy`` denying device APIs the app does not use;
* ``Strict-Transport-Security`` only when ``HSTS_MAX_AGE`` > 0 **and** the request is
  https (off by default; never for a temporary tunnel);
* ``X-Frame-Options`` is never sent (and removed if present): it would block the Telegram
  Web frame; ``frame-ancestors`` controls embedding instead.

Note: browsers ignore ``frame-ancestors`` in a report-only policy, so embedding is
restricted only once CSP is enforced.

'self' in CSP is the origin, so a reverse-proxy path prefix (``root_path``) needs no change;
the docs paths are matched as Starlette routing sees them (without ``root_path``).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from fastapi import FastAPI
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import Settings
from app.modules.auth.middleware import route_path

TELEGRAM_SCRIPT_ORIGIN: Final = "https://telegram.org"
REFERRER_POLICY: Final = "strict-origin-when-cross-origin"
PERMISSIONS_POLICY: Final = (
    "camera=(), microphone=(), geolocation=(), payment=(), usb=(), display-capture=()"
)
API_CSP: Final = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
DOCS_PATHS: Final = ("/docs", "/redoc")

_MANAGED: Final = frozenset(
    {
        b"content-security-policy",
        b"content-security-policy-report-only",
        b"x-content-type-options",
        b"referrer-policy",
        b"permissions-policy",
        b"strict-transport-security",
        b"x-frame-options",
    }
)


def miniapp_csp(frame_ancestors: str) -> str:
    """The policy for HTML responses (the Mini App)."""
    return "; ".join(
        (
            "default-src 'none'",
            f"script-src 'self' {TELEGRAM_SCRIPT_ORIGIN}",
            "style-src 'self'",
            "img-src 'self'",
            "font-src 'self'",
            "connect-src 'self'",
            "manifest-src 'self'",
            "base-uri 'none'",
            "form-action 'none'",
            "object-src 'none'",
            f"frame-ancestors {frame_ancestors}",
        )
    )


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.csp_header = (
            b"content-security-policy"
            if settings.csp_mode == "enforce"
            else b"content-security-policy-report-only"
        )
        self.html_csp = miniapp_csp(settings.csp_frame_ancestors).encode("latin-1")
        self.api_csp = API_CSP.encode("latin-1")
        self.docs_without_csp = not settings.is_production
        self.hsts = (
            f"max-age={settings.hsts_max_age}".encode("latin-1")
            if settings.hsts_max_age > 0
            else None
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        is_docs = self.docs_without_csp and _is_docs(route_path(scope))
        is_https = scope.get("scheme") == "https"

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = self._headers(message.get("headers", []), is_docs, is_https)
            await send(message)

        await self.app(scope, receive, send_with_headers)

    def _headers(
        self, raw: list[tuple[bytes, bytes]], is_docs: bool, is_https: bool
    ) -> list[tuple[bytes, bytes]]:
        headers = [(name, value) for name, value in raw if name.lower() not in _MANAGED]
        content_type = next((value for name, value in raw if name.lower() == b"content-type"), b"")
        if not is_docs:
            is_html = content_type.lower().startswith(b"text/html")
            headers.append((self.csp_header, self.html_csp if is_html else self.api_csp))
        headers.append((b"x-content-type-options", b"nosniff"))
        headers.append((b"referrer-policy", REFERRER_POLICY.encode("latin-1")))
        headers.append((b"permissions-policy", PERMISSIONS_POLICY.encode("latin-1")))
        if self.hsts is not None and is_https:
            headers.append((b"strict-transport-security", self.hsts))
        return headers


def _is_docs(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in DOCS_PATHS)


def install_security_headers(app: FastAPI, settings: Settings) -> None:
    """Wrap the app's whole middleware stack (outside ServerErrorMiddleware).

    ``app.add_middleware`` would place the middleware inside ServerErrorMiddleware, which
    sends 500 answers itself, bypassing everything inside it. Starlette builds the stack
    lazily with ``build_middleware_stack``; wrapping its result puts these headers on every
    response, unhandled errors included.
    """
    build: Callable[[], ASGIApp] = app.build_middleware_stack

    def build_with_security_headers() -> ASGIApp:
        return SecurityHeadersMiddleware(build(), settings)

    app.build_middleware_stack = build_with_security_headers  # type: ignore[method-assign]
