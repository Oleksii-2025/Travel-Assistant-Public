"""The built Mini App (``miniapp/dist``) served from the backend's own origin.

Same origin as the API (a project decision): relative API URLs, no CORS. Enabled only
when ``MINIAPP_DIST_PATH`` points to a build with an ``index.html``; otherwise nothing
here is installed and the app behaves exactly as before.

How it is wired: ``MiniAppSite`` replaces ``app.router.default``, the handler Starlette
calls only when **no** route matches at all. Every existing route keeps priority, and a
route that matches the path but not the method still answers 405 (a catch-all route or
``Mount("/")`` would win over such partial matches). ``SessionAuthMiddleware`` runs
before routing and still guards ``/api/v1/*``; the Mini App's own files are public (it
needs them to load before it can authenticate).

Rules (GET and HEAD only; any other method goes to the normal 404):

* reserved paths — ``/api``, ``/health``, ``/ready``, ``/docs``, ``/redoc``,
  ``/openapi.json`` and anything below them — are never answered with the Mini App: they
  get the normal uniform 404 (or 401 from the middleware under ``/api/v1``);
* ``/assets/<name>``: only files listed when the build was loaded (no path from the
  request ever reaches the file system, so ``..``, encoded slashes or absolute paths
  cannot escape the build); fingerprinted, so ``Cache-Control: public, max-age=31536000,
  immutable``; unknown names → 404, never ``index.html``;
* other files at the top of the build (e.g. a favicon), also from the list → ``no-cache``;
* a path whose last segment has a dot (looks like a file) and is not listed → 404;
* any other path → ``index.html`` with ``Cache-Control: no-cache`` (SPA fallback).

The build uses relative asset URLs (``./assets/…``, Vite ``base: "./"``). ``index.html``
is served with them rewritten to ``{root_path}/assets/…``, so a deep fallback path and a
reverse-proxy prefix (``uvicorn --root-path``) both load the right files. ``root_path``
comes from the ASGI server, never from a client header (``X-Forwarded-Prefix`` is not
read). Paths are taken as Starlette routing sees them: without ``root_path``.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

from starlette.responses import FileResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import Settings
from app.modules.auth.middleware import route_path

logger = logging.getLogger(__name__)

RESERVED_PREFIXES: Final = ("/api", "/health", "/ready", "/docs", "/redoc", "/openapi.json")
ASSETS_PREFIX: Final = "/assets/"
IMMUTABLE: Final = "public, max-age=31536000, immutable"
REVALIDATE: Final = "no-cache"

# Only these file types are served; anything else in the build is ignored.
MEDIA_TYPES: Final = MappingProxyType(
    {
        ".js": "text/javascript; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".ico": "image/x-icon",
        ".woff": "font/woff",
        ".woff2": "font/woff2",
        ".json": "application/json",
        ".webmanifest": "application/manifest+json",
        ".txt": "text/plain; charset=utf-8",
    }
)
_FILE_NAME: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_RELATIVE_ASSET_URL: Final = re.compile(r"""(?P<attr>(?:src|href)=)(?P<q>["'])\./assets/""")


class MiniAppBuildError(Exception):
    """The configured build cannot be served (missing or unreadable ``index.html``)."""


@dataclass(frozen=True, slots=True)
class _File:
    path: Path
    media_type: str


def _listed_files(directory: Path, root: Path) -> dict[str, _File]:
    """Regular files of ``directory`` (not recursive) with a plain name and a known type,
    resolved inside ``root`` (a symlink pointing outside the build is skipped)."""
    files: dict[str, _File] = {}
    if not directory.is_dir():
        return files
    for entry in sorted(directory.iterdir()):
        media_type = MEDIA_TYPES.get(entry.suffix.lower())
        if media_type is None or not _FILE_NAME.fullmatch(entry.name) or not entry.is_file():
            continue
        resolved = entry.resolve()
        if not resolved.is_relative_to(root):
            continue
        files[entry.name] = _File(resolved, media_type)
    return files


class MiniAppSite:
    """An ASGI app for ``Router.default``; ``fallback`` is the router's previous default
    (Starlette's uniform 404 through the app's exception handlers)."""

    def __init__(
        self,
        index_html: str,
        assets: dict[str, _File],
        top_files: dict[str, _File],
        fallback: ASGIApp,
    ) -> None:
        self._index_html = index_html
        self.assets = MappingProxyType(dict(assets))
        self.top_files = MappingProxyType(dict(top_files))
        self._fallback = fallback

    @classmethod
    def load(cls, dist: Path, fallback: ASGIApp) -> MiniAppSite:
        root = dist.resolve()
        index = root / "index.html"
        if not index.is_file():
            raise MiniAppBuildError(f"no index.html in the Mini App build: {root}")
        try:
            index_html = index.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise MiniAppBuildError(
                f"cannot read the Mini App index.html: {root} ({type(exc).__name__})"
            ) from None
        top = {k: v for k, v in _listed_files(root, root).items() if k != "index.html"}
        return cls(index_html, _listed_files(root / "assets", root), top, fallback)

    def index_html(self, root_path: str) -> str:
        """``index.html`` with relative asset URLs made absolute under ``root_path``."""
        prefix = html.escape(root_path.rstrip("/"), quote=True)
        return _RELATIVE_ASSET_URL.sub(
            lambda m: f"{m['attr']}{m['q']}{prefix}/assets/", self._index_html
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in ("GET", "HEAD"):
            await self._fallback(scope, receive, send)
            return
        path = route_path(scope)
        if _is_reserved(path):
            await self._fallback(scope, receive, send)
            return
        response = self._response(path, scope.get("root_path", ""))
        if response is None:
            await self._fallback(scope, receive, send)
            return
        await response(scope, receive, send)

    def _response(self, path: str, root_path: str) -> Response | None:
        if path.startswith(ASSETS_PREFIX):
            asset = self.assets.get(path[len(ASSETS_PREFIX) :])
            return _file_response(asset, IMMUTABLE) if asset else None
        name = path.rsplit("/", 1)[-1]
        if path == f"/{name}" and name in self.top_files:
            return _file_response(self.top_files[name], REVALIDATE)
        if "." in name and path != "/index.html":
            return None  # looks like a file that is not in the build: 404, not HTML
        return Response(
            self.index_html(root_path),
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": REVALIDATE, "X-Content-Type-Options": "nosniff"},
        )


def _is_reserved(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in RESERVED_PREFIXES)


def _file_response(file: _File, cache_control: str) -> FileResponse:
    return FileResponse(
        file.path,
        media_type=file.media_type,
        headers={"Cache-Control": cache_control, "X-Content-Type-Options": "nosniff"},
    )


def load_miniapp(settings: Settings, fallback: ASGIApp) -> MiniAppSite | None:
    """The site for ``MINIAPP_DIST_PATH``, or None (unset, or the build is unusable)."""
    if settings.miniapp_dist_path is None:
        return None
    try:
        site = MiniAppSite.load(settings.miniapp_dist_path, fallback)
    except MiniAppBuildError as exc:
        # The build is not secret: its path and problem are logged as they are.
        logger.warning("Mini App not served: %s", exc)
        return None
    logger.info("Mini App served from %s (%d assets)", settings.miniapp_dist_path, len(site.assets))
    return site
