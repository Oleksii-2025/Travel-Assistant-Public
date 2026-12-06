"""Stateless session tokens (model A).

Fixed time only: no clock, no sleep. ``forge`` signs arbitrary payloads with the test key,
so claim validation is tested behind a valid signature.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac
import json
import logging
import re
import traceback

import pytest
from pydantic import SecretStr

from app.core.config import MIN_SIGNING_KEY_LENGTH, load_settings
from app.modules.auth import (
    IssuedSessionToken,
    SessionClaims,
    SessionTokenError,
    SessionTokenErrorReason,
    SessionTokenService,
)
from app.modules.auth.sessions import CLOCK_SKEW, MAX_TOKEN_LENGTH
from tests.fakes import FAKE_SECRETS

KEY = FAKE_SECRETS["session_signing_key"]
OTHER_KEY = "fake-other-session-signing-key-for-tests-0017"
TTL = 43_200
NOW = 1_800_000_000
USER_ID = 4242
TELEGRAM_ID = 777_000_111
Reason = SessionTokenErrorReason
TOKEN_SHAPE = re.compile(r"v1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{43}")


@pytest.fixture
def service() -> SessionTokenService:
    return SessionTokenService(KEY, TTL)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign(prefix: str, payload: str, key: str = KEY) -> str:
    digest = hmac.new(key.encode(), f"{prefix}.{payload}".encode(), hashlib.sha256).digest()
    return b64(digest)


def canonical(claims: dict[str, object]) -> bytes:
    return json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()


def claims(**changes: object) -> dict[str, object]:
    base: dict[str, object] = {
        "v": 1,
        "user_id": USER_ID,
        "telegram_user_id": TELEGRAM_ID,
        "iat": NOW,
        "exp": NOW + TTL,
    }
    base.update(changes)
    return {k: v for k, v in base.items() if v is not ...}


def forge(payload: bytes | str | dict[str, object], *, prefix: str = "v1", key: str = KEY) -> str:
    """A token with exactly this payload, correctly signed with ``key``."""
    if isinstance(payload, dict):
        payload = canonical(payload)
    text = payload if isinstance(payload, str) else b64(payload)
    return f"{prefix}.{text}.{sign(prefix, text, key)}"


def reason_of(service: SessionTokenService, token: object, now: object = NOW) -> Reason:
    with pytest.raises(SessionTokenError) as excinfo:
        service.verify(token, now=now)  # type: ignore[arg-type]
    return excinfo.value.reason


def payload_of(token: str) -> dict[str, object]:
    text = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))


# --- Issue and verify ---------------------------------------------------------------------


def test_issued_token_verifies_to_the_same_ids(service: SessionTokenService) -> None:
    issued = service.issue(USER_ID, TELEGRAM_ID, now=NOW)

    result = service.verify(issued.token, now=NOW)

    assert result == SessionClaims(
        user_id=USER_ID, telegram_user_id=TELEGRAM_ID, issued_at=NOW, expires_at=NOW + TTL
    )
    assert issued.expires_at == NOW + TTL


def test_token_format_and_exact_claims(service: SessionTokenService) -> None:
    token = service.issue(USER_ID, TELEGRAM_ID, now=NOW).token
    prefix, payload, signature = token.split(".")

    assert TOKEN_SHAPE.fullmatch(token)
    assert len(token) < 200
    assert base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)) == canonical(claims())
    assert payload_of(token) == claims()  # only v, user_id, telegram_user_id, iat, exp
    assert signature == sign(prefix, payload)  # HMAC-SHA256(key, "v1." + payload)


def test_issuing_is_deterministic(service: SessionTokenService) -> None:
    first = service.issue(USER_ID, TELEGRAM_ID, now=NOW)

    assert service.issue(USER_ID, TELEGRAM_ID, now=NOW) == first
    assert service.issue(USER_ID, TELEGRAM_ID, now=NOW + 1).token != first.token


def test_fractional_now_is_rounded_down_on_issue(service: SessionTokenService) -> None:
    issued = service.issue(USER_ID, TELEGRAM_ID, now=NOW + 0.999)

    assert payload_of(issued.token)["iat"] == NOW
    assert issued.expires_at == NOW + TTL


def test_largest_bigint_ids_round_trip(service: SessionTokenService) -> None:
    big = 2**63 - 1
    token = service.issue(big, big, now=NOW).token

    result = service.verify(token, now=NOW)

    assert (result.user_id, result.telegram_user_id) == (big, big)


def test_from_settings_uses_session_signing_key_and_ttl() -> None:
    settings = load_settings(_env_file=None, session_signing_key=KEY)
    service = SessionTokenService.from_settings(settings)
    token = service.issue(USER_ID, TELEGRAM_ID, now=NOW).token

    assert service.ttl == 43_200
    assert SessionTokenService(SecretStr(KEY), TTL).verify(token, now=NOW).user_id == USER_ID


def test_from_settings_without_a_key_is_a_configuration_error() -> None:
    with pytest.raises(SessionTokenError) as excinfo:
        SessionTokenService.from_settings(load_settings(_env_file=None))

    assert excinfo.value.reason is Reason.CONFIGURATION


# --- Signature ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"v": 2},
        {"user_id": USER_ID + 1},
        {"telegram_user_id": TELEGRAM_ID + 1},
        {"iat": NOW - 1},
        {"exp": NOW + TTL + 1},
    ],
)
def test_changing_any_payload_field_breaks_the_signature(
    service: SessionTokenService, change: dict[str, object]
) -> None:
    prefix, _, signature = service.issue(USER_ID, TELEGRAM_ID, now=NOW).token.split(".")
    tampered = f"{prefix}.{b64(canonical(claims(**change)))}.{signature}"

    assert reason_of(service, tampered) is Reason.SIGNATURE_MISMATCH


def test_corrupted_signature_is_refused(service: SessionTokenService) -> None:
    token = service.issue(USER_ID, TELEGRAM_ID, now=NOW).token
    last = token[-1]

    for replacement in ("A", "B", "_", "-"):
        if replacement != last:
            assert reason_of(service, token[:-1] + replacement) is Reason.SIGNATURE_MISMATCH


def test_signature_of_another_token_is_refused(service: SessionTokenService) -> None:
    first = service.issue(USER_ID, TELEGRAM_ID, now=NOW).token
    second = service.issue(USER_ID + 1, TELEGRAM_ID, now=NOW).token
    swapped = ".".join([*first.split(".")[:2], second.split(".")[2]])

    assert reason_of(service, swapped) is Reason.SIGNATURE_MISMATCH


def test_token_signed_with_another_key_is_refused(service: SessionTokenService) -> None:
    other = SessionTokenService(OTHER_KEY, TTL)
    token = other.issue(USER_ID, TELEGRAM_ID, now=NOW).token

    assert other.verify(token, now=NOW).user_id == USER_ID
    assert reason_of(service, token) is Reason.SIGNATURE_MISMATCH


def test_signature_is_checked_before_the_payload(service: SessionTokenService) -> None:
    garbage = forge(b"not json at all", key=OTHER_KEY)

    assert reason_of(service, garbage) is Reason.SIGNATURE_MISMATCH


def test_signature_with_non_zero_padding_bits_is_refused(service: SessionTokenService) -> None:
    token = service.issue(USER_ID, TELEGRAM_ID, now=NOW).token
    # 43 characters carry 258 bits for a 256-bit digest; the last two must be zero.
    # Changing them gives another spelling of the same bytes, which is still refused.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    last = alphabet.index(token[-1])
    alias = token[:-1] + alphabet[last | 1]
    assert alias != token
    assert base64.urlsafe_b64decode(alias.split(".")[2] + "=") == base64.urlsafe_b64decode(
        token.split(".")[2] + "="
    )

    assert reason_of(service, alias) is Reason.SIGNATURE_MISMATCH


# --- Format and Base64URL -----------------------------------------------------------------


@pytest.mark.parametrize("token", ["", " ", ".", "..", "v1..", "v1", "abc", "v1.a.b.c"])
def test_empty_or_shapeless_token_is_refused(service: SessionTokenService, token: str) -> None:
    assert reason_of(service, token) is Reason.MALFORMED


def test_truncated_token_is_refused(service: SessionTokenService) -> None:
    token = service.issue(USER_ID, TELEGRAM_ID, now=NOW).token

    for length in (1, 3, 10, len(token) // 2, len(token) - 44, len(token) - 1):
        assert reason_of(service, token[:length]) in {Reason.MALFORMED, Reason.SIGNATURE_MISMATCH}
    assert reason_of(service, token[:-1]) is Reason.MALFORMED  # 42-character signature


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: t + ".",
        lambda t: t + "=",
        lambda t: " " + t,
        lambda t: t + "\n",
        lambda t: t.replace(".", ":", 1),
        lambda t: "Bearer " + t,
        lambda t: t.replace("v1.", "v1..", 1),
        lambda t: t[:10] + "+" + t[11:],  # standard Base64, not Base64URL
        lambda t: t[:10] + "/" + t[11:],
        lambda t: t[:10] + "é" + t[11:],
        lambda t: t + t,
    ],
)
def test_corrupted_token_is_refused(service: SessionTokenService, mutate) -> None:  # type: ignore[no-untyped-def]
    token = service.issue(USER_ID, TELEGRAM_ID, now=NOW).token

    assert reason_of(service, mutate(token)) is Reason.MALFORMED


@pytest.mark.parametrize("token", [None, 42, b"v1.a.b", ["v1"]])
def test_non_string_token_is_refused(service: SessionTokenService, token: object) -> None:
    assert reason_of(service, token) is Reason.MALFORMED


def test_too_long_token_is_refused(service: SessionTokenService) -> None:
    assert reason_of(service, "v1." + "A" * MAX_TOKEN_LENGTH) is Reason.MALFORMED
    assert reason_of(service, "v1." + "A" * 10_000_000) is Reason.MALFORMED


@pytest.mark.parametrize(
    "payload_text",
    [
        b64(canonical(claims())) + "A",  # length % 4 == 1: no Base64 decodes to that
        b64(canonical(claims()))[:-1] + "_",  # non-zero padding bits or invalid tail
        "AAAA",  # valid Base64URL, but not JSON
    ],
)
def test_signed_but_invalid_base64url_payload_is_refused(
    service: SessionTokenService, payload_text: str
) -> None:
    assert reason_of(service, forge(payload_text)) is Reason.INVALID_CLAIMS


def test_payload_that_is_not_utf8_is_refused(service: SessionTokenService) -> None:
    assert reason_of(service, forge(b'{"v":1,"x":"\xff"}')) is Reason.INVALID_CLAIMS


# --- Version ------------------------------------------------------------------------------


@pytest.mark.parametrize("prefix", ["v2", "v0", "v01", "v999"])
def test_unknown_version_prefix_is_refused(service: SessionTokenService, prefix: str) -> None:
    assert reason_of(service, forge(claims(), prefix=prefix)) is Reason.UNSUPPORTED_VERSION


@pytest.mark.parametrize("prefix", ["V1", "1", "vv1", "v1000", "v-1"])
def test_invalid_version_prefix_is_malformed(service: SessionTokenService, prefix: str) -> None:
    assert reason_of(service, forge(claims(), prefix=prefix)) is Reason.MALFORMED


@pytest.mark.parametrize("version", [2, 0, -1, True, "1", 1.0, None])
def test_payload_version_must_be_integer_one(service: SessionTokenService, version: object) -> None:
    assert reason_of(service, forge(claims(v=version))) is Reason.INVALID_CLAIMS


# --- Claims -------------------------------------------------------------------------------


@pytest.mark.parametrize("missing", ["v", "user_id", "telegram_user_id", "iat", "exp"])
def test_missing_claim_is_refused(service: SessionTokenService, missing: str) -> None:
    assert reason_of(service, forge(claims(**{missing: ...}))) is Reason.INVALID_CLAIMS


@pytest.mark.parametrize(
    "extra", [{"name": "Fakename-0011"}, {"username": "x"}, {"language": "en"}, {"jti": 1}]
)
def test_extra_claim_is_refused(service: SessionTokenService, extra: dict[str, object]) -> None:
    assert reason_of(service, forge(claims(**extra))) is Reason.INVALID_CLAIMS


@pytest.mark.parametrize("key", ["v", "user_id", "telegram_user_id", "iat", "exp"])
def test_duplicate_json_key_is_refused(service: SessionTokenService, key: str) -> None:
    text = canonical(claims()).decode()
    duplicated = text[:-1] + f',"{key}":{claims()[key]}' + "}"

    assert reason_of(service, forge(duplicated.encode())) is Reason.INVALID_CLAIMS


def _respell(text: str) -> list[str]:
    exp = NOW + TTL
    return [
        text.replace(",", ", "),  # whitespace
        " " + text,
        text + "\n",
        json.dumps(claims(), separators=(",", ":")),  # keys not sorted
        text.replace(f'"user_id":{USER_ID}', f'"user_id":{USER_ID}.0'),
        text.replace(f'"user_id":{USER_ID}', '"user_id":4.242e3'),
        text.replace('"user_id"', '"\\u0075ser_id"'),  # escaped key, same string
        text.replace(f'"exp":{exp}', f'"exp":{exp}  '),
    ]


@pytest.mark.parametrize("index", range(8))
def test_alternative_json_spelling_of_valid_claims_is_refused(
    service: SessionTokenService, index: int
) -> None:
    spelling = _respell(canonical(claims()).decode())[index]
    assert spelling.encode() != canonical(claims())

    assert reason_of(service, forge(spelling.encode())) is Reason.INVALID_CLAIMS


@pytest.mark.parametrize("payload", [b"[]", b"1", b'"v1"', b"null", b"{}", b'{"v":NaN}', b"{"])
def test_payload_that_is_not_a_claims_object_is_refused(
    service: SessionTokenService, payload: bytes
) -> None:
    assert reason_of(service, forge(payload)) is Reason.INVALID_CLAIMS


@pytest.mark.parametrize("field_name", ["user_id", "telegram_user_id", "iat", "exp"])
@pytest.mark.parametrize("value", [True, False, "4242", 4242.0, None, [4242], {"id": 1}])
def test_claim_of_a_wrong_type_is_refused(
    service: SessionTokenService, field_name: str, value: object
) -> None:
    assert reason_of(service, forge(claims(**{field_name: value}))) is Reason.INVALID_CLAIMS


@pytest.mark.parametrize("field_name", ["user_id", "telegram_user_id"])
@pytest.mark.parametrize("value", [0, -1, -(2**63), 2**63])
def test_zero_negative_or_too_large_id_is_refused(
    service: SessionTokenService, field_name: str, value: int
) -> None:
    assert reason_of(service, forge(claims(**{field_name: value}))) is Reason.INVALID_CLAIMS


# --- Time ---------------------------------------------------------------------------------


def test_token_is_valid_until_the_second_before_exp(service: SessionTokenService) -> None:
    token = service.issue(USER_ID, TELEGRAM_ID, now=NOW).token

    assert service.verify(token, now=NOW + TTL - 1).user_id == USER_ID
    assert service.verify(token, now=NOW + TTL - 0.001).user_id == USER_ID


@pytest.mark.parametrize("delay", [TTL, TTL + 0.5, TTL + 1, 10 * TTL])
def test_expired_token_is_refused(service: SessionTokenService, delay: float) -> None:
    token = service.issue(USER_ID, TELEGRAM_ID, now=NOW).token

    assert reason_of(service, token, now=NOW + delay) is Reason.EXPIRED


@pytest.mark.parametrize("ahead", [1, CLOCK_SKEW])
def test_iat_slightly_in_the_future_is_accepted(service: SessionTokenService, ahead: int) -> None:
    token = forge(claims(iat=NOW + ahead, exp=NOW + ahead + TTL))

    assert service.verify(token, now=NOW).issued_at == NOW + ahead


@pytest.mark.parametrize("ahead", [CLOCK_SKEW + 1, 3600, TTL - 1])
def test_iat_too_far_in_the_future_is_refused(service: SessionTokenService, ahead: int) -> None:
    token = forge(claims(iat=NOW + ahead, exp=NOW + ahead + TTL))

    assert reason_of(service, token) is Reason.FROM_THE_FUTURE


def test_clock_skew_is_sixty_seconds() -> None:
    assert CLOCK_SKEW == 60


@pytest.mark.parametrize(
    "change",
    [
        {"exp": NOW},  # exp == iat
        {"exp": NOW - 1},  # exp before iat
        {"iat": 0, "exp": TTL},
        {"iat": -5, "exp": NOW + TTL},
        {"exp": 2**63},
        {"iat": 2**63, "exp": 2**63 + TTL},
    ],
)
def test_inconsistent_or_invalid_times_are_refused(
    service: SessionTokenService, change: dict[str, object]
) -> None:
    assert reason_of(service, forge(claims(**change))) is Reason.INVALID_CLAIMS


def test_lifetime_longer_than_the_ttl_is_refused(service: SessionTokenService) -> None:
    longer = forge(claims(exp=NOW + TTL + 1))

    assert reason_of(service, longer) is Reason.INVALID_CLAIMS


def test_shorter_ttl_invalidates_longer_existing_tokens(service: SessionTokenService) -> None:
    token = service.issue(USER_ID, TELEGRAM_ID, now=NOW).token
    shorter = SessionTokenService(KEY, TTL // 2)

    assert reason_of(shorter, token) is Reason.INVALID_CLAIMS
    assert SessionTokenService(KEY, TTL * 2).verify(token, now=NOW).user_id == USER_ID


# --- Issuing: subject and configuration ---------------------------------------------------


@pytest.mark.parametrize("bad", [0, -1, True, False, "1", 1.0, None, 2**63])
def test_issue_refuses_invalid_ids(service: SessionTokenService, bad: object) -> None:
    for args in ((bad, TELEGRAM_ID), (USER_ID, bad)):
        with pytest.raises(SessionTokenError) as excinfo:
            service.issue(*args, now=NOW)  # type: ignore[arg-type]
        assert excinfo.value.reason is Reason.INVALID_SUBJECT


@pytest.mark.parametrize("now", [float("nan"), float("inf"), True, None, "1800000000", 0, -1])
def test_invalid_now_is_a_configuration_error(service: SessionTokenService, now: object) -> None:
    with pytest.raises(SessionTokenError) as excinfo:
        service.issue(USER_ID, TELEGRAM_ID, now=now)  # type: ignore[arg-type]
    assert excinfo.value.reason is Reason.CONFIGURATION
    if now not in (0, -1):
        assert reason_of(service, "v1.a." + "A" * 43, now=now) is Reason.CONFIGURATION


def test_issue_refuses_an_expiry_beyond_bigint() -> None:
    service = SessionTokenService(KEY, 2**63 - 1)

    with pytest.raises(SessionTokenError) as excinfo:
        service.issue(USER_ID, TELEGRAM_ID, now=NOW)
    assert excinfo.value.reason is Reason.CONFIGURATION


@pytest.mark.parametrize(
    "key",
    ["", " " * 40, None, "x" * (MIN_SIGNING_KEY_LENGTH - 1), SecretStr(""), SecretStr("short"), 42],
)
def test_empty_or_short_key_is_a_configuration_error(key: object) -> None:
    with pytest.raises(SessionTokenError) as excinfo:
        SessionTokenService(key, TTL)  # type: ignore[arg-type]

    assert excinfo.value.reason is Reason.CONFIGURATION


def test_key_of_exactly_the_minimum_length_is_accepted() -> None:
    service = SessionTokenService("k" * MIN_SIGNING_KEY_LENGTH, TTL)

    assert service.verify(service.issue(1, 2, now=NOW).token, now=NOW).user_id == 1


@pytest.mark.parametrize("ttl", [0, -1, True, 1.5, None, "43200", 2**63])
def test_invalid_ttl_is_a_configuration_error(ttl: object) -> None:
    with pytest.raises(SessionTokenError) as excinfo:
        SessionTokenService(KEY, ttl)  # type: ignore[arg-type]

    assert excinfo.value.reason is Reason.CONFIGURATION


# --- Privacy ------------------------------------------------------------------------------


def test_reprs_hide_the_key_the_token_and_the_ids(service: SessionTokenService) -> None:
    issued = service.issue(USER_ID, TELEGRAM_ID, now=NOW)
    verified = service.verify(issued.token, now=NOW)
    text = " ".join(map(repr, (service, issued, verified))) + str(verified)

    assert repr(service) == "SessionTokenService(ttl=43200)"
    assert repr(verified) == "SessionClaims()"
    for value in (KEY, issued.token, *issued.token.split("."), str(USER_ID), str(TELEGRAM_ID)):
        if value != "v1":
            assert value not in text
    assert [f.name for f in dataclasses.fields(IssuedSessionToken)] == ["token", "expires_at"]


def test_errors_contain_no_token_payload_key_or_ids(service: SessionTokenService) -> None:
    token = service.issue(USER_ID, TELEGRAM_ID, now=NOW).token
    cases = [
        (service, token, NOW + TTL),  # expired
        (SessionTokenService(OTHER_KEY, TTL), token, NOW),  # other key
        (service, forge(claims(user_id=True)), NOW),
        (service, forge(b'{"user_id":4242,"user_id":4242}'), NOW),
        (service, forge(b"\xff\xfe"), NOW),
        (service, token + "=", NOW),
        (service, forge(claims(), prefix="v2"), NOW),
    ]
    for svc, candidate, now in cases:
        with pytest.raises(SessionTokenError) as excinfo:
            svc.verify(candidate, now=now)
        error = excinfo.value
        assert error.__cause__ is None
        assert error.__context__ is None
        text = " ".join([str(error), repr(error), repr(error.args)])
        text += "".join(traceback.format_exception(error))
        parts = [p for p in candidate.split(".") if len(p) > 3]
        for value in (KEY, OTHER_KEY, candidate, *parts, str(USER_ID), str(TELEGRAM_ID)):
            assert value not in text


def test_error_messages_are_fixed_per_reason() -> None:
    messages = {str(SessionTokenError(reason)) for reason in SessionTokenErrorReason}

    assert len(messages) == len(SessionTokenErrorReason)


def test_issuing_and_verifying_write_no_logs(
    service: SessionTokenService, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    token = service.issue(USER_ID, TELEGRAM_ID, now=NOW).token
    service.verify(token, now=NOW)
    with pytest.raises(SessionTokenError):
        service.verify(token, now=NOW + TTL)

    assert caplog.records == []
