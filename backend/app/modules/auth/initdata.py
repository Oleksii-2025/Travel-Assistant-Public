"""Server-side check of Telegram Mini App ``initData``.

Algorithm of the official documentation (https://core.telegram.org/bots/webapps,
"Validating data received via the Mini App"):

1. the raw ``Telegram.WebApp.initData`` string is parsed as a query string and every
   value is URL-decoded (``urllib.parse.parse_qsl``: ``%XX`` escapes as UTF-8, ``+`` as a
   space);
2. ``hash`` is taken out; every other received field, including ``signature`` when
   present, forms the data-check-string: ``key=value`` lines sorted by key and joined
   with ``\\n``;
3. ``secret_key = HMAC_SHA256(key="WebAppData", msg=bot_token)``;
4. the hex digest of ``HMAC_SHA256(key=secret_key, msg=data_check_string)`` must equal
   ``hash`` (``hmac.compare_digest``).

Stricter than the algorithm, never looser: the raw string has a length limit, contains
no spaces, control characters or lone surrogates (other non-ASCII characters are
allowed and must decode as UTF-8 like everything else), only valid percent escapes, and
no key may repeat. Only after the signature is valid are ``auth_date`` (age at most
``max_age`` seconds, at most ``CLOCK_SKEW`` seconds in the future — project decision)
and ``user`` (``id``; ``language_code`` only checked to be a string) read.

Privacy: the function is pure (no I/O, no database, no logging). The result keeps only
the Telegram user ID and ``language_code``; names, username, photo, ``hash`` and the raw
string are dropped, and neither the result's ``repr`` nor any error message contains
input data. Known limitation: there is no cache of used hashes, so
one valid string can be exchanged again until it expires.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final
from urllib.parse import parse_qsl

MAX_INIT_DATA_LENGTH: Final = 4096  # characters; real initData is well under 2 KB
MAX_FIELDS: Final = 32  # Telegram sends about ten fields
CLOCK_SKEW: Final = 60  # seconds an auth_date may lie in the future
MAX_TELEGRAM_USER_ID: Final = 2**63 - 1  # users.telegram_user_id is a BIGINT

_WEB_APP_DATA: Final = b"WebAppData"
# Refused raw characters: space and control characters (C0, DEL, C1 — category Cc), and
# lone surrogates (Cs), which have no UTF-8 form. Other non-ASCII characters are allowed:
# values are signed after decoding, and a raw character decodes to itself exactly like
# its %XX form, so accepting it adds no ambiguity.
_FORBIDDEN_RAW: Final = re.compile(r"[\x00-\x20\x7f-\x9f\ud800-\udfff]")
_BAD_PERCENT: Final = re.compile(r"%(?![0-9A-Fa-f]{2})")
_HASH: Final = re.compile(r"[0-9A-Fa-f]{64}")
_AUTH_DATE: Final = re.compile(r"[0-9]{1,12}")


class InitDataErrorReason(StrEnum):
    """Why a check failed. Every reason except ``CONFIGURATION`` means "not authorized"."""

    CONFIGURATION = "configuration"  # the verifier itself: empty bot token, bad max_age/now
    TOO_LONG = "too_long"
    MALFORMED = "malformed"  # not a string, empty, bad characters, encoding or query syntax
    DUPLICATE_KEY = "duplicate_key"
    HASH_MISSING = "hash_missing"
    HASH_INVALID = "hash_invalid"
    SIGNATURE_MISMATCH = "signature_mismatch"
    AUTH_DATE_INVALID = "auth_date_invalid"
    EXPIRED = "expired"
    FROM_THE_FUTURE = "from_the_future"
    USER_INVALID = "user_invalid"


_MESSAGES: Final = {
    InitDataErrorReason.CONFIGURATION: "initData verifier is not configured correctly",
    InitDataErrorReason.TOO_LONG: "initData is too long",
    InitDataErrorReason.MALFORMED: "initData is malformed",
    InitDataErrorReason.DUPLICATE_KEY: "initData repeats a field",
    InitDataErrorReason.HASH_MISSING: "initData has no hash",
    InitDataErrorReason.HASH_INVALID: "initData hash has an invalid format",
    InitDataErrorReason.SIGNATURE_MISMATCH: "initData signature does not match",
    InitDataErrorReason.AUTH_DATE_INVALID: "initData auth_date is missing or invalid",
    InitDataErrorReason.EXPIRED: "initData has expired",
    InitDataErrorReason.FROM_THE_FUTURE: "initData auth_date is in the future",
    InitDataErrorReason.USER_INVALID: "initData user is missing or invalid",
}


class InitDataError(Exception):
    """The single error type of the check. Its message is a fixed text per reason and
    never contains the input, the bot token, the hash or user data; it is raised outside
    ``except`` blocks, so no original exception (which could quote the input) is chained."""

    def __init__(self, reason: InitDataErrorReason) -> None:
        self.reason = reason
        super().__init__(_MESSAGES[reason])


@dataclass(frozen=True, slots=True)
class VerifiedInitData:
    """What a valid ``initData`` gives the server; hidden from ``repr`` (personal data)."""

    telegram_user_id: int = field(repr=False)
    language_code: str | None = field(default=None, repr=False)


def verify_init_data(
    init_data: str, *, bot_token: str, now: float, max_age: int
) -> VerifiedInitData:
    """Check ``init_data`` (the raw ``Telegram.WebApp.initData`` string).

    ``now`` is the current Unix time in seconds; ``max_age`` is ``INITDATA_MAX_AGE``.
    An ``auth_date`` exactly ``max_age`` seconds old, or exactly ``CLOCK_SKEW`` seconds in
    the future, is still accepted. Raises ``InitDataError`` for every failure.
    """
    _check_configuration(bot_token, now, max_age)
    fields = _parse(init_data)
    received_hash = fields.pop("hash", None)
    if received_hash is None:
        raise InitDataError(InitDataErrorReason.HASH_MISSING)
    if not _HASH.fullmatch(received_hash):
        raise InitDataError(InitDataErrorReason.HASH_INVALID)
    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret_key = hmac.new(_WEB_APP_DATA, bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256)
    if not hmac.compare_digest(expected.hexdigest(), received_hash.lower()):
        raise InitDataError(InitDataErrorReason.SIGNATURE_MISMATCH)
    # Authentic from here on: only now are the signed values interpreted.
    _check_auth_date(fields.get("auth_date"), now, max_age)
    return _read_user(fields.get("user"))


def _check_configuration(bot_token: object, now: object, max_age: object) -> None:
    valid = (
        isinstance(bot_token, str)
        and bool(bot_token.strip())
        and isinstance(now, int | float)
        and not isinstance(now, bool)
        and math.isfinite(now)
        and isinstance(max_age, int)
        and not isinstance(max_age, bool)
        and max_age > 0
    )
    if not valid:
        raise InitDataError(InitDataErrorReason.CONFIGURATION)


def _parse(init_data: object) -> dict[str, str]:
    if not isinstance(init_data, str) or not init_data:
        raise InitDataError(InitDataErrorReason.MALFORMED)
    if len(init_data) > MAX_INIT_DATA_LENGTH:
        raise InitDataError(InitDataErrorReason.TOO_LONG)
    if _FORBIDDEN_RAW.search(init_data) or _BAD_PERCENT.search(init_data):
        raise InitDataError(InitDataErrorReason.MALFORMED)
    pairs: list[tuple[str, str]] | None
    try:
        pairs = parse_qsl(
            init_data,
            keep_blank_values=True,
            strict_parsing=True,
            encoding="utf-8",
            errors="strict",  # invalid UTF-8 in an escape is an error, not U+FFFD
            max_num_fields=MAX_FIELDS,
        )
    except ValueError:  # includes UnicodeDecodeError
        pairs = None
    if not pairs or any(not key for key, _ in pairs):
        raise InitDataError(InitDataErrorReason.MALFORMED)
    if any(count > 1 for count in Counter(key for key, _ in pairs).values()):
        raise InitDataError(InitDataErrorReason.DUPLICATE_KEY)
    return dict(pairs)


def _check_auth_date(value: str | None, now: float, max_age: int) -> None:
    if value is None or not _AUTH_DATE.fullmatch(value) or int(value) <= 0:
        raise InitDataError(InitDataErrorReason.AUTH_DATE_INVALID)
    age = now - int(value)
    if age > max_age:
        raise InitDataError(InitDataErrorReason.EXPIRED)
    if -age > CLOCK_SKEW:
        raise InitDataError(InitDataErrorReason.FROM_THE_FUTURE)


class _RejectedJson(ValueError):
    pass


def _no_duplicate_members(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise _RejectedJson
    return dict(pairs)


def _reject_constant(_: str) -> object:
    raise _RejectedJson  # NaN, Infinity, -Infinity are not JSON


def _read_user(raw: str | None) -> VerifiedInitData:
    user: object = None
    if raw is not None:
        try:
            user = json.loads(
                raw, object_pairs_hook=_no_duplicate_members, parse_constant=_reject_constant
            )
        except (ValueError, RecursionError):  # JSONDecodeError and _RejectedJson are ValueError
            user = None
    if not isinstance(user, dict):
        raise InitDataError(InitDataErrorReason.USER_INVALID)
    user_id = user.get("id")
    if type(user_id) is not int or not 0 < user_id <= MAX_TELEGRAM_USER_ID:
        raise InitDataError(InitDataErrorReason.USER_INVALID)  # bool is not int here
    # Only the type is checked: any string signed by Telegram is accepted as is, and the
    # i18n layer maps unknown or unusual values to a supported language.
    language_code = user.get("language_code")
    if "language_code" in user and not isinstance(language_code, str):
        raise InitDataError(InitDataErrorReason.USER_INVALID)
    return VerifiedInitData(telegram_user_id=user_id, language_code=language_code)
