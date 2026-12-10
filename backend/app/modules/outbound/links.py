"""Absolute ``/out`` links for the Mini App.

``Telegram.WebApp.openLink`` needs an absolute https URL. Its origin is taken from the
``MINIAPP_URL`` setting only (scheme and authority; any path is dropped) — never from
``Host``, ``X-Forwarded-*`` or any other request header. Without ``MINIAPP_URL`` or
without a usable signing key there is no builder, and callers show no link.

The builder takes a complete target URL; seller link formats (e.g. SBB) are not built
here (after the format is confirmed).
"""

from __future__ import annotations

from typing import Final
from urllib.parse import quote, urlencode, urlsplit

from app.core.config import Settings
from app.modules.outbound.signing import OutboundSigner

OUT_PATH: Final = "/out"


class OutboundLinkBuilder:
    """Builds ``<origin>/out?u=…&exp=…&sig=…`` for allowlisted targets."""

    __slots__ = ("_origin", "_signer")

    def __init__(self, signer: OutboundSigner, origin: str) -> None:
        self._signer = signer
        self._origin = origin

    @classmethod
    def from_settings(
        cls, settings: Settings, signer: OutboundSigner | None
    ) -> OutboundLinkBuilder | None:
        if signer is None or settings.miniapp_url is None:
            return None
        parts = urlsplit(settings.miniapp_url)  # validated: https, a host, no credentials
        return cls(signer, f"https://{parts.netloc}")

    @property
    def origin(self) -> str:
        return self._origin

    def link(self, target_url: str, *, now: float) -> str:
        """The signed link; ``OutboundLinkError`` if the target is not allowlisted."""
        signed = self._signer.sign(target_url, now=now)
        query = urlencode(
            [("u", signed.u), ("exp", str(signed.exp)), ("sig", signed.sig)], quote_via=quote
        )
        return f"{self._origin}{OUT_PATH}?{query}"
