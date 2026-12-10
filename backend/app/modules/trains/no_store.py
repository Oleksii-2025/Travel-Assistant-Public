"""``Cache-Control: no-store`` on every response of ``/api/v1/trains/*``.

Search answers are per user and short-lived, so no browser, Telegram webview or proxy may
keep any of them — not the results, and not the errors either. Many of those errors are
not made by the trains router: 401 and the per-user 429 come from
``SessionAuthMiddleware`` before routing, 422 ``validation_error`` from the shared
validation handler, 405 from routing and 500 from ``ServerErrorMiddleware``. So the header
is set by a pure ASGI wrapper around the app's whole middleware stack (outside
``ServerErrorMiddleware``, as ``install_security_headers`` does), for every response whose
route path is the prefix or under it; any ``Cache-Control`` set inside is replaced. Other
paths pass through untouched: their cache policy does not change.

The path is the one Starlette routing matches (``route_path``: without ``root_path``), so
``uvicorn --root-path`` does not move a trains route out of the rule.
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import FastAPI
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.modules.auth.middleware import route_path

NO_STORE = b"no-store"


class NoStoreMiddleware:
    def __init__(self, app: ASGIApp, prefix: str) -> None:
        self.app = app
        self.prefix = prefix.rstrip("/")

    def applies(self, path: str) -> bool:
        return path == self.prefix or path.startswith(self.prefix + "/")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.applies(route_path(scope)):
            await self.app(scope, receive, send)
            return

        async def send_no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != b"cache-control"
                ]
                headers.append((b"cache-control", NO_STORE))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_no_store)


def install_no_store(app: FastAPI, prefix: str) -> None:
    """Wrap the app's whole middleware stack (outside ServerErrorMiddleware): see above."""
    build: Callable[[], ASGIApp] = app.build_middleware_stack

    def build_with_no_store() -> ASGIApp:
        return NoStoreMiddleware(build(), prefix)

    app.build_middleware_stack = build_with_no_store  # type: ignore[method-assign]
