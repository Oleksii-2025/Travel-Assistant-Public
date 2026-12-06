"""Stateless server session tokens (model A). Format (version 1):: v1.<payload>.<signature>
``payload`` — unpadded Base64URL of the canonical JSON of exactly five claims:
``{"exp":…,"iat":…,"telegram_user_id":…,"user_id":…,"v":1}`` (keys sorted, no spaces, ASCII
only; every value is an integer); ``signature`` — unpadded Base64URL (43 characters) of
``HMAC_SHA256(key=SESSION_SIGNING_KEY as UTF-8, msg="v1." + payload)``. ``user_id`` is
``users.id``; ``iat`` / ``exp`` are Unix seconds, ``exp = iat + ttl`` (``SESSION_TTL``). The
token carries no name, username, language, settings or ``initData``. Verification order:
format and version prefix → signature (``hmac.compare_digest`` on the canonical Base64URL
text, before anything in the payload is decoded) → payload: strict Base64URL, UTF-8, JSON
without duplicate keys, and byte-for-byte equal to the canonical serialization of its own
claims (so no alternative spelling of the same claims is accepted) → claim types and values
→ time. Existence of ``users.id`` is checked by the caller against the database, not here.
Pure: no I/O, no database, no logging. Neither the token nor the key appears in a ``repr``
or an error message.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from pydantic import SecretStr

from app.core.config import MIN_SIGNING_KEY_LENGTH, Settings

VERSION: Final = 1
CLOCK_SKEW: Final = 60  # seconds an iat may lie in the future (clocks of API processes)
MAX_TOKEN_LENGTH: Final = 512  # a real v1 token is about 200 characters
MAX_ID: Final = 2**63 - 1  # users.id and users.telegram_user_id are BIGINT
MAX_TIMESTAMP: Final = 2**63 - 1

_PREFIX: Final = f"v{VERSION}"
_CLAIMS: Final = frozenset({"v", "user_id", "telegram_user_id", "iat", "exp"})
_TOKEN: Final = re.compile(r"(v[0-9]{1,3})\.([A-Za-z0-9_-]{1,400})\.([A-Za-z0-9_-]{43})")


class SessionTokenErrorReason(StrEnum):
    """Why issuing or verifying failed. ``CONFIGURATION`` and ``INVALID_SUBJECT`` are
    server errors; every other reason means "no valid session" (401)."""

    CONFIGURATION = "configuration"  # missing/short key, bad TTL or bad ``now``
    INVALID_SUBJECT = "invalid_subject"  # issue(): user_id / telegram_user_id not valid
    MALFORMED = "malformed"
    UNSUPPORTED_VERSION = "unsupported_version"
    SIGNATURE_MISMATCH = "signature_mismatch"
    INVALID_CLAIMS = "invalid_claims"
    EXPIRED = "expired"
    FROM_THE_FUTURE = "from_the_future"


_MESSAGES: Final = {
    SessionTokenErrorReason.CONFIGURATION: "session tokens are not configured correctly",
    SessionTokenErrorReason.INVALID_SUBJECT: "session subject is invalid",
    SessionTokenErrorReason.MALFORMED: "session token is malformed",
    SessionTokenErrorReason.UNSUPPORTED_VERSION: "session token version is not supported",
    SessionTokenErrorReason.SIGNATURE_MISMATCH: "session token signature does not match",
    SessionTokenErrorReason.INVALID_CLAIMS: "session token claims are invalid",
    SessionTokenErrorReason.EXPIRED: "session token has expired",
    SessionTokenErrorReason.FROM_THE_FUTURE: "session token was issued in the future",
}


class SessionTokenError(Exception):
    """The single error type. Fixed message per reason, no input data; raised outside
    ``except`` blocks, so no original exception is chained."""

    def __init__(self, reason: SessionTokenErrorReason) -> None:
        self.reason = reason
        super().__init__(_MESSAGES[reason])


@dataclass(frozen=True, slots=True)
class IssuedSessionToken:
    """A new token for the client; the token text is hidden from ``repr``."""

    token: str = field(repr=False)
    expires_at: int


@dataclass(frozen=True, slots=True)
class SessionClaims:
    """The verified claims of a token; values hidden from ``repr`` (personal data)."""

    user_id: int = field(repr=False)
    telegram_user_id: int = field(repr=False)
    issued_at: int = field(repr=False)
    expires_at: int = field(repr=False)


class SessionTokenService:
    """Issues and verifies v1 session tokens with one signing key and TTL."""

    __slots__ = ("_key", "_ttl")

    def __init__(self, signing_key: str | SecretStr | None, ttl: int) -> None:
        key = signing_key.get_secret_value() if isinstance(signing_key, SecretStr) else signing_key
        # Same minimum length as Settings.require(Feature.MINIAPP_AUTH), in any environment.
        if not isinstance(key, str) or not key.strip() or len(key) < MIN_SIGNING_KEY_LENGTH:
            raise SessionTokenError(SessionTokenErrorReason.CONFIGURATION)
        if not _is_int(ttl) or not 0 < ttl <= MAX_TIMESTAMP:
            raise SessionTokenError(SessionTokenErrorReason.CONFIGURATION)
        self._key = key.encode("utf-8")
        self._ttl = ttl

    @classmethod
    def from_settings(cls, settings: Settings) -> SessionTokenService:
        """``SESSION_SIGNING_KEY`` and ``SESSION_TTL`` from the application settings."""
        return cls(settings.session_signing_key, settings.session_ttl)

    @property
    def ttl(self) -> int:
        return self._ttl

    def __repr__(self) -> str:
        return f"SessionTokenService(ttl={self._ttl})"

    def issue(self, user_id: int, telegram_user_id: int, *, now: float) -> IssuedSessionToken:
        """A token for ``users.id`` / Telegram ID, valid from ``now`` for ``ttl`` seconds."""
        issued_at = _whole_seconds(now)
        if not (_is_id(user_id) and _is_id(telegram_user_id)):
            raise SessionTokenError(SessionTokenErrorReason.INVALID_SUBJECT)
        expires_at = issued_at + self._ttl
        if issued_at <= 0 or expires_at > MAX_TIMESTAMP:
            raise SessionTokenError(SessionTokenErrorReason.CONFIGURATION)
        claims = {
            "v": VERSION,
            "user_id": user_id,
            "telegram_user_id": telegram_user_id,
            "iat": issued_at,
            "exp": expires_at,
        }
        payload = _b64encode(_canonical(claims))
        token = f"{_PREFIX}.{payload}.{self._sign(_PREFIX, payload)}"
        return IssuedSessionToken(token=token, expires_at=expires_at)

    def verify(self, token: str, *, now: float) -> SessionClaims:
        """The claims of a valid, unexpired token; ``SessionTokenError`` otherwise.

        Valid while ``now < exp``; ``iat`` may be at most ``CLOCK_SKEW`` seconds after
        ``now``; ``exp - iat`` must be positive and at most the current TTL.
        """
        current = _finite(now)
        if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH:
            raise SessionTokenError(SessionTokenErrorReason.MALFORMED)
        match = _TOKEN.fullmatch(token)
        if match is None:
            raise SessionTokenError(SessionTokenErrorReason.MALFORMED)
        prefix, payload, signature = match.groups()
        if prefix != _PREFIX:
            raise SessionTokenError(SessionTokenErrorReason.UNSUPPORTED_VERSION)
        if not hmac.compare_digest(self._sign(prefix, payload), signature):
            raise SessionTokenError(SessionTokenErrorReason.SIGNATURE_MISMATCH)
        # Authentic from here on.
        claims = _read_claims(payload)
        if current >= claims.expires_at:
            raise SessionTokenError(SessionTokenErrorReason.EXPIRED)
        if claims.issued_at - current > CLOCK_SKEW:
            raise SessionTokenError(SessionTokenErrorReason.FROM_THE_FUTURE)
        if claims.expires_at - claims.issued_at > self._ttl:
            raise SessionTokenError(SessionTokenErrorReason.INVALID_CLAIMS)
        return claims

    def _sign(self, prefix: str, payload: str) -> str:
        message = f"{prefix}.{payload}".encode("ascii")
        return _b64encode(hmac.new(self._key, message, hashlib.sha256).digest())


def _is_int(value: object) -> bool:
    return type(value) is int  # excludes bool and int subclasses


def _is_id(value: object) -> bool:
    return _is_int(value) and 0 < value <= MAX_ID  # type: ignore[operator]


def _finite(now: object) -> float:
    if isinstance(now, bool) or not isinstance(now, int | float) or not math.isfinite(now):
        raise SessionTokenError(SessionTokenErrorReason.CONFIGURATION)
    return now


def _whole_seconds(now: object) -> int:
    return math.floor(_finite(now))


def _canonical(claims: dict[str, int]) -> bytes:
    return json.dumps(claims, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "ascii"
    )


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes | None:
    """Strict unpadded Base64URL; ``None`` unless ``text`` is the canonical encoding."""
    if len(text) % 4 == 1:
        return None
    try:
        data = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        return None
    return data if _b64encode(data) == text else None  # rejects non-zero padding bits


class _RejectedJson(ValueError):
    pass


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    if len(pairs) != len({key for key, _ in pairs}):
        raise _RejectedJson
    return dict(pairs)


def _reject_constant(_: str) -> object:
    raise _RejectedJson


def _read_claims(payload: str) -> SessionClaims:
    raw = _b64decode(payload)
    claims: object = None
    if raw is not None:
        try:
            claims = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_no_duplicates,
                parse_constant=_reject_constant,
            )
        except (ValueError, RecursionError):  # UnicodeDecodeError, JSONDecodeError, ours
            claims = None
    if not isinstance(claims, dict) or set(claims) != _CLAIMS:
        raise SessionTokenError(SessionTokenErrorReason.INVALID_CLAIMS)
    values = (claims["user_id"], claims["telegram_user_id"], claims["iat"], claims["exp"])
    valid = (
        _is_int(claims["v"])
        and claims["v"] == VERSION
        and _is_id(claims["user_id"])
        and _is_id(claims["telegram_user_id"])
        and _is_int(claims["iat"])
        and _is_int(claims["exp"])
        and 0 < claims["iat"] < claims["exp"] <= MAX_TIMESTAMP
        and raw == _canonical(claims)  # the one and only spelling of these claims
    )
    if not valid:
        raise SessionTokenError(SessionTokenErrorReason.INVALID_CLAIMS)
    user_id, telegram_user_id, issued_at, expires_at = values
    return SessionClaims(
        user_id=user_id,  # type: ignore[arg-type]
        telegram_user_id=telegram_user_id,  # type: ignore[arg-type]
        issued_at=issued_at,  # type: ignore[arg-type]
        expires_at=expires_at,  # type: ignore[arg-type]
    )
