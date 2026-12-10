"""Signatures of ``/out`` links.

Format (version 1). A link carries three query parameters:

* ``u`` — the target URL, accepted only by ``targets.is_allowed_target``;
* ``exp`` — expiry, Unix seconds as a decimal integer without sign or leading zeros;
* ``sig`` — unpadded Base64URL (43 characters) of
  ``HMAC_SHA256(key=OUTBOUND_SIGNING_KEY as UTF-8, msg="out.v1\\n" + u + "\\n" + exp)``.

``exp = floor(now) + LINK_TTL`` (24 hours). The version lives only in the signed message,
so a future format uses another prefix and no v1 signature can ever match it.

Verification order: format of ``u`` / ``exp`` / ``sig`` → signature (``hmac.compare_digest``
before anything else is interpreted) → time: refused when ``now >= exp`` (expired) or when
``exp - now > MAX_TTL`` (24 hours; a signed expiry further away is never accepted) → the
target is checked against the allowlist again, so removing a host from the code also
invalidates links that were signed earlier.

Pure: no I/O, no logging. Neither the key nor a signature appears in a ``repr`` or an
error message.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import math
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from pydantic import SecretStr

from app.core.config import MIN_SIGNING_KEY_LENGTH, ConfigurationError, Feature, Settings
from app.modules.outbound.targets import MAX_TARGET_LENGTH, is_allowed_target

logger = logging.getLogger(__name__)

VERSION: Final = "out.v1"
LINK_TTL: Final = 24 * 60 * 60  # seconds a new link stays valid
MAX_TTL: Final = 24 * 60 * 60  # the longest remaining validity a link may claim
MAX_TIMESTAMP: Final = 2**63 - 1

_EXP: Final = re.compile(r"[1-9][0-9]{0,18}")
_SIG: Final = re.compile(r"[A-Za-z0-9_-]{43}")


class OutboundLinkErrorReason(StrEnum):
    """Why signing or verifying failed. ``CONFIGURATION`` is a server error; every other
    reason means "no valid link" (the endpoint answers the same 400 for all of them)."""

    CONFIGURATION = "configuration"
    INVALID_TARGET = "invalid_target"
    MALFORMED = "malformed"
    SIGNATURE_MISMATCH = "signature_mismatch"
    EXPIRED = "expired"
    TTL_EXCEEDED = "ttl_exceeded"


class OutboundLinkError(Exception):
    """The single error type; a fixed message per reason, never input data."""

    def __init__(self, reason: OutboundLinkErrorReason) -> None:
        self.reason = reason
        super().__init__(f"outbound link refused: {reason}")


@dataclass(frozen=True, slots=True)
class SignedTarget:
    """The three query parameters of a new link."""

    u: str
    exp: int
    sig: str = field(repr=False)


class OutboundSigner:
    """Signs and verifies v1 ``/out`` parameters with one key."""

    __slots__ = ("_key", "_ttl")

    def __init__(self, signing_key: str | SecretStr | None, ttl: int = LINK_TTL) -> None:
        key = signing_key.get_secret_value() if isinstance(signing_key, SecretStr) else signing_key
        # Same minimum as Settings.require(Feature.OUTBOUND_REDIRECT), in any environment.
        if not isinstance(key, str) or not key.strip() or len(key) < MIN_SIGNING_KEY_LENGTH:
            raise OutboundLinkError(OutboundLinkErrorReason.CONFIGURATION)
        if type(ttl) is not int or not 0 < ttl <= MAX_TTL:
            raise OutboundLinkError(OutboundLinkErrorReason.CONFIGURATION)
        self._key = key.encode("utf-8")
        self._ttl = ttl

    @classmethod
    def from_settings(cls, settings: Settings) -> OutboundSigner:
        return cls(settings.outbound_signing_key)

    def __repr__(self) -> str:
        return f"OutboundSigner(ttl={self._ttl})"

    def sign(self, url: str, *, now: float) -> SignedTarget:
        """Parameters for ``url``, valid for the TTL from ``now``; only allowlisted URLs."""
        if not is_allowed_target(url):
            raise OutboundLinkError(OutboundLinkErrorReason.INVALID_TARGET)
        exp = math.floor(_finite(now)) + self._ttl
        if not 0 < exp <= MAX_TIMESTAMP:
            raise OutboundLinkError(OutboundLinkErrorReason.CONFIGURATION)
        return SignedTarget(u=url, exp=exp, sig=self._signature(url, str(exp)))

    def verify(self, u: object, exp: object, sig: object, *, now: float) -> str:
        """The target URL of valid, unexpired parameters; ``OutboundLinkError`` otherwise."""
        current = _finite(now)
        if (
            not isinstance(u, str)
            or not isinstance(exp, str)
            or not isinstance(sig, str)
            or not 0 < len(u) <= MAX_TARGET_LENGTH
            or not u.isascii()
            or _EXP.fullmatch(exp) is None
            or _SIG.fullmatch(sig) is None
        ):
            raise OutboundLinkError(OutboundLinkErrorReason.MALFORMED)
        if not hmac.compare_digest(self._signature(u, exp), sig):
            raise OutboundLinkError(OutboundLinkErrorReason.SIGNATURE_MISMATCH)
        # Authentic from here on.
        expires_at = int(exp)
        if current >= expires_at:
            raise OutboundLinkError(OutboundLinkErrorReason.EXPIRED)
        if expires_at - current > MAX_TTL:
            raise OutboundLinkError(OutboundLinkErrorReason.TTL_EXCEEDED)
        if not is_allowed_target(u):
            raise OutboundLinkError(OutboundLinkErrorReason.INVALID_TARGET)
        return u

    def _signature(self, u: str, exp: str) -> str:
        message = f"{VERSION}\n{u}\n{exp}".encode()
        digest = hmac.new(self._key, message, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _finite(now: object) -> float:
    if isinstance(now, bool) or not isinstance(now, int | float) or not math.isfinite(now):
        raise OutboundLinkError(OutboundLinkErrorReason.CONFIGURATION)
    return now


def outbound_signer_from_settings(settings: Settings) -> OutboundSigner | None:
    """``None`` (``/out`` answers 503) unless ``Feature.OUTBOUND_REDIRECT`` is usable."""
    try:
        settings.require(Feature.OUTBOUND_REDIRECT)
        return OutboundSigner.from_settings(settings)
    except (ConfigurationError, OutboundLinkError) as exc:
        # Names the variable or a fixed reason, never a value.
        logger.warning("Outbound redirect is disabled (GET /out answers 503): %s", exc)
        return None
