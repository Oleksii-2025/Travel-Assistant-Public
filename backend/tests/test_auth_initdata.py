"""Server-side check of Telegram Mini App ``initData``.

Every payload is signed here with a fake bot token by the algorithm of the Telegram
documentation. Time is fixed: no clock, no sleep.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import logging
import traceback
from urllib.parse import quote, unquote, urlencode

import pytest

from app.modules.auth import (
    CLOCK_SKEW,
    MAX_INIT_DATA_LENGTH,
    InitDataError,
    InitDataErrorReason,
    VerifiedInitData,
    verify_init_data,
)
from tests.fakes import FAKE_SECRETS

BOT_TOKEN = FAKE_SECRETS["telegram_bot_token"]
OTHER_BOT_TOKEN = "fake-other-telegram-token-for-tests-0013"
NOW = 1_800_000_000
MAX_AGE = 3600
USER_ID = 777_000_111
FIRST_NAME = "Fakename-0011"
USERNAME = "fake_username_0012"
PHOTO_URL = "https://t.me/i/userpic/320/fake-photo-0014.svg"
QUERY_ID = "AAHfake-query-id-0015"
SIGNATURE = "fake-ed25519-signature-0016"
USER = {
    "id": USER_ID,
    "first_name": FIRST_NAME,
    "last_name": "Фамилия",
    "username": USERNAME,
    "language_code": "ru",
    "is_premium": True,
    "allows_write_to_pm": True,
    "photo_url": PHOTO_URL,
}
Reason = InitDataErrorReason


def _hash(fields: dict[str, str], bot_token: str = BOT_TOKEN) -> str:
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()


def _fields(*, user: object = USER, auth_date: object = NOW, **extra: str) -> dict[str, str]:
    fields = {"query_id": QUERY_ID, "signature": SIGNATURE, **extra}
    if user is not None:
        fields["user"] = user if isinstance(user, str) else json.dumps(user, ensure_ascii=False)
    if auth_date is not None:
        fields["auth_date"] = str(auth_date)
    return fields


def signed(
    fields: dict[str, str] | None = None,
    *,
    bot_token: str = BOT_TOKEN,
    plus_for_spaces: bool = False,
) -> str:
    """A query string as Telegram sends it, with a valid ``hash`` appended."""
    fields = _fields() if fields is None else fields
    items = [*fields.items(), ("hash", _hash(fields, bot_token))]
    if plus_for_spaces:
        return urlencode(items)  # quote_plus: space -> "+"
    return urlencode(items, quote_via=quote)  # space -> "%20"


def verify(init_data: object, **overrides: object) -> VerifiedInitData:
    kwargs: dict[str, object] = {"bot_token": BOT_TOKEN, "now": NOW, "max_age": MAX_AGE}
    kwargs.update(overrides)
    return verify_init_data(init_data, **kwargs)  # type: ignore[arg-type]


def reason_of(init_data: object, **overrides: object) -> InitDataErrorReason:
    with pytest.raises(InitDataError) as excinfo:
        verify(init_data, **overrides)
    return excinfo.value.reason


# --- Valid data -------------------------------------------------------------------------


def test_correct_signature_gives_only_the_user_id_and_language() -> None:
    result = verify(signed())

    assert result == VerifiedInitData(telegram_user_id=USER_ID, language_code="ru")
    assert [f.name for f in dataclasses.fields(result)] == ["telegram_user_id", "language_code"]


@pytest.mark.parametrize("plus_for_spaces", [False, True])
def test_percent_encoded_values_are_decoded_before_signing(plus_for_spaces: bool) -> None:
    user = {**USER, "first_name": "Jean Émile & Co = 100% «ок»", "last_name": "a+b/c?d"}
    fields = _fields(user=user, start_param="x y")

    result = verify(signed(fields, plus_for_spaces=plus_for_spaces))

    assert result.telegram_user_id == USER_ID


def test_data_check_string_is_sorted_by_key_and_url_decoded() -> None:
    # Fields arrive unsorted and encoded; Telegram signs the decoded values sorted by key.
    raw_user = '{"id":42,"first_name":"A B"}'
    data_check_string = f"auth_date={NOW}\nchat_type=sender\nquery_id=Q\nuser={raw_user}"
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    init_data = (
        "user=%7B%22id%22%3A42%2C%22first_name%22%3A%22A%20B%22%7D"
        f"&query_id=Q&hash={digest}&chat_type=sender&auth_date={NOW}"
    )

    assert verify(init_data).telegram_user_id == 42


def test_signature_field_is_part_of_the_checked_data() -> None:
    init_data = signed()
    tampered = init_data.replace(SIGNATURE, "fake-ed25519-signature-9999")

    assert verify(init_data).telegram_user_id == USER_ID
    assert reason_of(tampered) is Reason.SIGNATURE_MISMATCH


def test_upper_case_hash_is_accepted() -> None:
    fields = _fields()
    init_data = urlencode([*fields.items(), ("hash", _hash(fields).upper())], quote_via=quote)

    assert verify(init_data).telegram_user_id == USER_ID


@pytest.mark.parametrize(
    "language_code",
    # Any string passes: normalizing it to a supported language is the job of i18n.
    ["en", "pt-br", "zh-hans", "de_CH", "", "e", "e1", "en us", "en\n", "x" * 100, "日本語"],
)
def test_any_string_language_code_is_accepted_as_is(language_code: str) -> None:
    result = verify(signed(_fields(user={**USER, "language_code": language_code})))

    assert result.language_code == language_code


def test_language_code_is_optional() -> None:
    user = {key: value for key, value in USER.items() if key != "language_code"}

    assert verify(signed(_fields(user=user))).language_code is None


def test_largest_bigint_user_id_is_accepted() -> None:
    result = verify(signed(_fields(user={"id": 2**63 - 1})))

    assert result.telegram_user_id == 2**63 - 1


# --- Signature --------------------------------------------------------------------------


def test_wrong_signature_is_refused() -> None:
    fields = _fields()
    good = _hash(fields)
    bad = ("0" if good[0] != "0" else "1") + good[1:]
    init_data = urlencode([*fields.items(), ("hash", bad)], quote_via=quote)

    assert reason_of(init_data) is Reason.SIGNATURE_MISMATCH


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        (f"auth_date={NOW}", f"auth_date={NOW - 1}"),
        (f"%22id%22%3A%20{USER_ID}", f"%22id%22%3A%20{USER_ID + 1}"),
        (f"query_id={QUERY_ID}", "query_id=AAHother"),
    ],
)
def test_field_changed_after_signing_is_refused(original: str, replacement: str) -> None:
    init_data = signed()
    assert original in init_data

    assert reason_of(init_data.replace(original, replacement)) is Reason.SIGNATURE_MISMATCH


def test_added_field_after_signing_is_refused() -> None:
    assert reason_of(signed() + "&start_param=extra") is Reason.SIGNATURE_MISMATCH


def test_removed_field_after_signing_is_refused() -> None:
    init_data = signed().replace(f"query_id={QUERY_ID}&", "")

    assert reason_of(init_data) is Reason.SIGNATURE_MISMATCH


def test_signature_by_another_bot_token_is_refused() -> None:
    init_data = signed(bot_token=OTHER_BOT_TOKEN)

    assert verify(init_data, bot_token=OTHER_BOT_TOKEN).telegram_user_id == USER_ID
    assert reason_of(init_data) is Reason.SIGNATURE_MISMATCH


def test_missing_hash_is_refused() -> None:
    init_data = urlencode(_fields(), quote_via=quote)

    assert reason_of(init_data) is Reason.HASH_MISSING


@pytest.mark.parametrize(
    "bad_hash",
    ["", "abc", "a" * 63, "a" * 65, "g" * 64, "z" + "0" * 63, "0x" + "0" * 62, "%20" * 21 + "0"],
)
def test_hash_with_a_wrong_format_is_refused(bad_hash: str) -> None:
    init_data = urlencode(_fields(), quote_via=quote) + "&hash=" + bad_hash

    assert reason_of(init_data) is Reason.HASH_INVALID


# --- Query string format ----------------------------------------------------------------


@pytest.mark.parametrize("key", ["hash", "auth_date", "user", "query_id"])
def test_repeated_query_parameter_is_refused(key: str) -> None:
    init_data = signed()
    value = next(part for part in init_data.split("&") if part.startswith(f"{key}="))

    assert reason_of(f"{init_data}&{value}") is Reason.DUPLICATE_KEY
    assert reason_of(f"{value}&{init_data}") is Reason.DUPLICATE_KEY


def test_repeated_key_spelled_with_an_escape_is_refused() -> None:
    init_data = signed()

    assert reason_of(f"{init_data}&%61uth_date={NOW}") is Reason.DUPLICATE_KEY  # %61 = "a"


@pytest.mark.parametrize(
    "fragment",
    [
        "start_param=%zz",  # not hex
        "start_param=%4",  # one digit
        "start_param=%",  # nothing after %
        "start_param=%FF",  # not UTF-8
        "start_param=%C3",  # truncated UTF-8 sequence
        "start_param=%ED%A0%80",  # UTF-8 encoded surrogate
    ],
)
def test_invalid_percent_encoding_is_refused(fragment: str) -> None:
    assert reason_of(f"{signed()}&{fragment}") is Reason.MALFORMED


@pytest.mark.parametrize(
    "init_data",
    [
        "",
        "&",
        "a=1&&b=2",
        "no_equals_sign",
        "=value_without_key",
        "user=a b",  # raw space
        "user=a\nb",  # control characters: C0, DEL, C1
        "user=a\tb",
        "user=a\x00b",
        "user=a\x7fb",
        "user=a\x85b",
        "user=a\x9fb",
        "user=a\ud800b",  # lone surrogate: no UTF-8 form
        "user=a\udfffb",
    ],
)
def test_malformed_query_string_is_refused(init_data: str) -> None:
    assert reason_of(init_data) is Reason.MALFORMED


# Raw (unescaped) UTF-8 text in a value: Telegram signs the decoded values, and a raw
# character decodes to itself exactly like its %XX form.
RAW_TEXTS = ["Zürich", "Женева", "東京", "🙂 family 👨‍👩‍👧", " nbsp", "a​b"]


def _unescape_non_ascii(init_data: str) -> str:
    """The same query string with every escaped non-ASCII character written raw."""

    def high_byte_at(k: int) -> bool:
        return init_data[k : k + 1] == "%" and int(init_data[k + 1 : k + 3], 16) >= 0x80

    out, i = [], 0
    while i < len(init_data):
        if high_byte_at(i):
            j = i
            while high_byte_at(j):
                j += 3  # escaped bytes >= 0x80 only: whole UTF-8 encoded characters
            out.append(unquote(init_data[i:j], errors="strict"))
            i = j
        else:
            out.append(init_data[i])
            i += 1
    return "".join(out)


def _with_raw_value(start_param: str) -> str:
    return _unescape_non_ascii(signed(_fields(start_param=start_param)))


@pytest.mark.parametrize("text", RAW_TEXTS)
def test_valid_raw_utf8_value_is_accepted(text: str) -> None:
    init_data = _with_raw_value(text)
    assert not init_data.isascii()

    assert verify(init_data).telegram_user_id == USER_ID


def test_raw_and_escaped_forms_of_a_value_verify_alike() -> None:
    raw = _with_raw_value("Zürich")
    mixed = raw.replace("Zürich", "Z%C3%BCrich", 1)

    assert raw != mixed
    assert verify(raw) == verify(mixed)


def test_raw_utf8_in_user_json_is_accepted() -> None:
    user = {**USER, "first_name": "Jörg", "last_name": "Иванов"}
    init_data = _unescape_non_ascii(signed(_fields(user=user)))

    assert "Jörg" in init_data
    assert "Иванов" in init_data
    assert verify(init_data).telegram_user_id == USER_ID


def test_raw_utf8_cannot_change_a_signed_value() -> None:
    init_data = _with_raw_value("Zürich")

    assert reason_of(init_data.replace("Zürich", "Zurich")) is Reason.SIGNATURE_MISMATCH
    assert reason_of(init_data.replace("Zürich", "Zürich")) is Reason.SIGNATURE_MISMATCH


@pytest.mark.parametrize(
    "fragment",
    [
        "start_param=Zür%FFich",  # raw UTF-8 next to an escape that is not UTF-8
        "start_param=é%C3",  # truncated escaped sequence after raw text
        "start_param=%C3é",  # escaped lead byte followed by a raw character
        "start_param=é%zz",  # malformed escape
        "start_param=é\x85",  # raw C1 control character
        "start_param=é\ud83d",  # lone high surrogate (half of an emoji)
    ],
)
def test_invalid_sequence_next_to_raw_utf8_is_refused(fragment: str) -> None:
    assert reason_of(f"{signed()}&{fragment}") is Reason.MALFORMED


@pytest.mark.parametrize("init_data", [None, b"user=1", 42, ["user=1"]])
def test_non_string_input_is_refused(init_data: object) -> None:
    assert reason_of(init_data) is Reason.MALFORMED


def test_too_many_fields_are_refused() -> None:
    extra = {f"f{i}": "x" for i in range(40)}

    assert reason_of(signed(_fields(**extra))) is Reason.MALFORMED


def _padded_to(length: int) -> str:
    base = signed(_fields(start_param=""))
    padding = "p" * (length - len(base))
    return signed(_fields(start_param=padding))


def test_input_of_exactly_the_maximum_length_is_accepted() -> None:
    init_data = _padded_to(MAX_INIT_DATA_LENGTH)

    assert len(init_data) == MAX_INIT_DATA_LENGTH
    assert verify(init_data).telegram_user_id == USER_ID


def test_too_long_input_is_refused() -> None:
    init_data = _padded_to(MAX_INIT_DATA_LENGTH + 1)

    assert len(init_data) == MAX_INIT_DATA_LENGTH + 1
    assert reason_of(init_data) is Reason.TOO_LONG
    assert reason_of("a" * 1_000_000) is Reason.TOO_LONG


# --- auth_date ----------------------------------------------------------------------------


def test_missing_auth_date_is_refused() -> None:
    assert reason_of(signed(_fields(auth_date=None))) is Reason.AUTH_DATE_INVALID


@pytest.mark.parametrize(
    "auth_date", ["", "abc", "-5", "+5", "1.5", "1e9", " 1", "0", "0x10", "٣", "1" * 13]
)
def test_invalid_auth_date_is_refused(auth_date: str) -> None:
    assert reason_of(signed(_fields(auth_date=auth_date))) is Reason.AUTH_DATE_INVALID


def test_auth_date_exactly_max_age_old_is_accepted() -> None:
    init_data = signed(_fields(auth_date=NOW - MAX_AGE))

    assert verify(init_data).telegram_user_id == USER_ID


def test_expired_init_data_is_refused() -> None:
    assert reason_of(signed(_fields(auth_date=NOW - MAX_AGE - 1))) is Reason.EXPIRED
    assert reason_of(signed(_fields(auth_date=NOW - 86_400))) is Reason.EXPIRED


def test_max_age_parameter_is_honoured() -> None:
    init_data = signed(_fields(auth_date=NOW - 100))

    assert verify(init_data, max_age=100).telegram_user_id == USER_ID
    assert reason_of(init_data, max_age=99) is Reason.EXPIRED


def test_fractional_now_on_the_age_boundary() -> None:
    init_data = signed(_fields(auth_date=NOW - MAX_AGE))

    assert reason_of(init_data, now=NOW + 0.5) is Reason.EXPIRED


@pytest.mark.parametrize("seconds_ahead", [1, 30, CLOCK_SKEW])
def test_future_auth_date_within_clock_skew_is_accepted(seconds_ahead: int) -> None:
    init_data = signed(_fields(auth_date=NOW + seconds_ahead))

    assert verify(init_data).telegram_user_id == USER_ID


@pytest.mark.parametrize("seconds_ahead", [CLOCK_SKEW + 1, 3600, 10**9])
def test_future_auth_date_beyond_clock_skew_is_refused(seconds_ahead: int) -> None:
    init_data = signed(_fields(auth_date=NOW + seconds_ahead))

    assert reason_of(init_data) is Reason.FROM_THE_FUTURE


def test_clock_skew_is_sixty_seconds() -> None:
    assert CLOCK_SKEW == 60


def test_signature_is_checked_before_auth_date() -> None:
    init_data = signed(_fields(auth_date=NOW - MAX_AGE - 1))

    assert reason_of(init_data, bot_token=OTHER_BOT_TOKEN) is Reason.SIGNATURE_MISMATCH


# --- user ---------------------------------------------------------------------------------


def test_missing_user_is_refused() -> None:
    fields = _fields()
    del fields["user"]

    assert reason_of(signed(fields)) is Reason.USER_INVALID


@pytest.mark.parametrize(
    "raw_user",
    [
        "",
        "{",
        '{"id": 1,}',
        "{'id': 1}",
        '{"id": 1} trailing',
        '{"id": 1, "id": 2}',  # duplicate member
        '{"id": 1, "x": NaN}',
        '{"id": 1, "x": Infinity}',
    ],
)
def test_broken_user_json_is_refused(raw_user: str) -> None:
    assert reason_of(signed(_fields(user=raw_user))) is Reason.USER_INVALID


@pytest.mark.parametrize("open_, close", [("[", "]"), ('{"a":', "}")])
def test_deeply_nested_user_json_is_refused_without_a_crash(open_: str, close: str) -> None:
    # Brackets left unescaped (they are printable ASCII), so the nesting fits the limit.
    depth = 600 if open_ == "{" + '"a":' else 1800
    fields = _fields(user=open_ * depth + close * depth)
    items = [*fields.items(), ("hash", _hash(fields))]
    init_data = urlencode(items, quote_via=quote, safe='[]{}":')

    assert len(init_data) <= MAX_INIT_DATA_LENGTH
    assert reason_of(init_data) is Reason.USER_INVALID


@pytest.mark.parametrize("raw_user", ["[]", '[{"id": 1}]', '"id"', "42", "null", "true"])
def test_user_that_is_not_an_object_is_refused(raw_user: str) -> None:
    assert reason_of(signed(_fields(user=raw_user))) is Reason.USER_INVALID


@pytest.mark.parametrize(
    "user",
    [
        {"first_name": FIRST_NAME},  # no id
        {"id": 0},
        {"id": -1},
        {"id": True},
        {"id": False},
        {"id": 1.0},
        {"id": "42"},
        {"id": None},
        {"id": 2**63},
    ],
)
def test_invalid_user_id_is_refused(user: dict[str, object]) -> None:
    assert reason_of(signed(_fields(user=user))) is Reason.USER_INVALID


@pytest.mark.parametrize("language_code", [5, 1.5, None, True, [], {}, ["en"], {"en": 1}])
def test_language_code_of_a_wrong_type_is_refused(language_code: object) -> None:
    user = {**USER, "language_code": language_code}

    assert reason_of(signed(_fields(user=user))) is Reason.USER_INVALID


# --- Configuration of the verifier --------------------------------------------------------


@pytest.mark.parametrize("bot_token", ["", "   ", None, b"token"])
def test_empty_bot_token_is_a_configuration_error(bot_token: object) -> None:
    assert reason_of(signed(), bot_token=bot_token) is Reason.CONFIGURATION


@pytest.mark.parametrize("max_age", [0, -1, True, 1.5, None])
def test_invalid_max_age_is_a_configuration_error(max_age: object) -> None:
    assert reason_of(signed(), max_age=max_age) is Reason.CONFIGURATION


@pytest.mark.parametrize("now", [float("nan"), float("inf"), True, None, "1800000000"])
def test_invalid_now_is_a_configuration_error(now: object) -> None:
    assert reason_of(signed(), now=now) is Reason.CONFIGURATION


def test_configuration_is_checked_before_the_input() -> None:
    assert reason_of("", bot_token="") is Reason.CONFIGURATION


# --- Privacy --------------------------------------------------------------------------------

SENSITIVE = (
    BOT_TOKEN,
    OTHER_BOT_TOKEN,
    str(USER_ID),
    FIRST_NAME,
    USERNAME,
    "fake-photo-0014",
    QUERY_ID,
    SIGNATURE,
)

FAILING_INPUTS = [
    pytest.param(lambda: signed(bot_token=OTHER_BOT_TOKEN), {}, id="other-bot-token"),
    pytest.param(lambda: signed(_fields(auth_date=NOW - 10**6)), {}, id="expired"),
    pytest.param(lambda: signed(_fields(auth_date=NOW + 10**6)), {}, id="future"),
    pytest.param(lambda: signed() + "&" + signed(), {}, id="duplicate"),
    pytest.param(lambda: signed() + "&start_param=%FF", {}, id="encoding"),
    pytest.param(lambda: signed(_fields(user={**USER, "id": True})), {}, id="bool-id"),
    pytest.param(lambda: signed(_fields(user="{" + json.dumps(USER))), {}, id="json"),
    pytest.param(lambda: signed(_fields(user={**USER, "language_code": 5})), {}, id="language"),
    pytest.param(lambda: signed() + " " + USERNAME, {}, id="space"),
    pytest.param(lambda: signed() * 20, {}, id="too-long"),
    pytest.param(lambda: signed(), {"bot_token": " "}, id="configuration"),
]


@pytest.mark.parametrize(("make_input", "overrides"), FAILING_INPUTS)
def test_errors_contain_no_secret_hash_or_user_data(make_input, overrides) -> None:  # type: ignore[no-untyped-def]
    init_data = make_input()
    with pytest.raises(InitDataError) as excinfo:
        verify(init_data, **overrides)
    error = excinfo.value

    assert error.__cause__ is None
    assert error.__context__ is None  # nothing chained that could quote the input
    text = " ".join([str(error), repr(error), repr(error.args), str(error.reason)])
    text += "".join(traceback.format_exception(error))
    hashes = [part[5:] for part in init_data.split("&") if part.startswith("hash=")]
    for value in (*SENSITIVE, *hashes, init_data):
        assert value not in text


def test_error_messages_are_fixed_per_reason() -> None:
    messages = {reason: str(InitDataError(reason)) for reason in InitDataErrorReason}

    assert len(set(messages.values())) == len(InitDataErrorReason)
    assert reason_of(signed(bot_token=OTHER_BOT_TOKEN)) is Reason.SIGNATURE_MISMATCH
    with pytest.raises(InitDataError, match="^initData signature does not match$"):
        verify(signed(bot_token=OTHER_BOT_TOKEN))


def test_result_repr_hides_personal_data() -> None:
    result = verify(signed())
    text = repr(result) + str(result)

    assert text == "VerifiedInitData()VerifiedInitData()"
    assert str(USER_ID) not in text


def test_the_check_writes_no_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    verify(signed())
    with pytest.raises(InitDataError):
        verify(signed(bot_token=OTHER_BOT_TOKEN))

    assert caplog.records == []


def test_the_check_is_pure_and_repeatable() -> None:
    init_data = signed()

    first = verify(init_data)
    second = verify(init_data)

    assert first == second  # no state: a second exchange within the window still passes
