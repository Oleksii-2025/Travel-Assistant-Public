"""Travelpayouts ``month-matrix`` client and DTOs on ``httpx.MockTransport``:
request form, validation, parsing without guessing, error classes, and that the token never
leaks. No network: every request goes to a mock handler (the root conftest also blocks any
real non-loopback request)."""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app import __version__
from app.core.config import ConfigurationError
from app.core.errors import (
    ProviderAuthError,
    ProviderBadResponse,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.core.logging import _QUIET_LOGGERS as QUIET_LOGGERS
from app.modules.flights import client as client_module
from app.modules.flights.client import (
    MAX_RESPONSE_BYTES,
    MONTH_MATRIX_URL,
    USER_AGENT,
    MonthMatrixResult,
    TravelpayoutsClient,
)
from app.modules.flights.markets import ACCEPTED_MARKETS, PROJECT_MARKET, is_accepted_market
from app.modules.flights.schemas import (
    MonthMatrixFormatError,
    MonthMatrixQuery,
    MonthMatrixQueryError,
    parse_month_matrix,
)
from tests.fakes import FAKE_SECRETS, FakeFlightsBudget

TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
NOW = datetime(2026, 12, 12, 21, 35, tzinfo=UTC)
MARKET = "ch"  # any accepted value: tests do not choose the product's market

Handler = Callable[[httpx.Request], httpx.Response]


def query(**changes: Any) -> MonthMatrixQuery:
    values: dict[str, Any] = {
        "origin": "ZRH",
        "destination": "PAR",
        "month": date(2027, 1, 1),
        "currency": "CHF",
        "one_way": True,
        "limit": 31,
    }
    values.update(changes)
    return MonthMatrixQuery(**values)


# Invented values in the shape of the provider's answers.
RECORD: dict[str, Any] = {
    "depart_date": "2027-01-14",
    "return_date": "",
    "value": 59,
    "number_of_changes": 1,
    "found_at": "2026-12-06T15:18:27Z",
    "actual": True,
    "trip_class": 0,
    "gate": "Example Agency",
    "origin": "ZRH",
    "destination": "PAR",
    "distance": 489,
    "duration": 0,
    "show_to_affiliates": True,
}
MIDNIGHT_RECORD: dict[str, Any] = {
    **RECORD,
    "depart_date": "2027-01-16",
    "value": 65,
    "number_of_changes": 0,
    "found_at": "2026-12-12T00:00:00Z",
    "gate": "",
}


def answer(*records: dict[str, Any], currency: str = "chf", **top: Any) -> dict[str, Any]:
    return {"success": True, "data": list(records), "currency": currency, **top}


def ok(body: object = None) -> Handler:
    payload = answer(RECORD, MIDNIGHT_RECORD) if body is None else body

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    return handler


def make_client(handler: Handler, *, market: str = MARKET) -> TravelpayoutsClient:
    return TravelpayoutsClient(
        SecretStr(TOKEN),
        market=market,
        budget=FakeFlightsBudget(),
        transport=httpx.MockTransport(handler),
        clock=lambda: NOW,
    )


def run[T](call: Callable[[TravelpayoutsClient], Awaitable[T]], handler: Handler) -> T:
    async def main() -> T:
        async with make_client(handler) as client:
            return await call(client)

    return asyncio.run(main())


def fetch(handler: Handler, q: MonthMatrixQuery | None = None) -> MonthMatrixResult:
    return run(lambda client: client.month_matrix(q or query()), handler)


def recording(handler: Handler) -> tuple[Handler, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def wrapper(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    return wrapper, seen


# --- request form -------------------------------------------------------------------


def test_request_goes_to_the_month_matrix_endpoint() -> None:
    handler, seen = recording(ok())
    fetch(handler)
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "GET"
    assert f"{request.url.scheme}://{request.url.host}{request.url.path}" == MONTH_MATRIX_URL
    assert MONTH_MATRIX_URL == "https://api.travelpayouts.com/v2/prices/month-matrix"


def test_token_is_sent_only_in_the_header() -> None:
    handler, seen = recording(ok())
    fetch(handler)
    request = seen[0]
    assert request.headers["X-Access-Token"] == TOKEN
    assert TOKEN not in str(request.url)
    assert "token" not in dict(request.url.params)
    assert all(TOKEN not in value for value in request.url.params.values())
    assert request.headers["User-Agent"] == USER_AGENT == f"TravelAssistant/{__version__}"


def test_query_parameters_are_exactly_the_given_ones() -> None:
    handler, seen = recording(ok())
    fetch(handler)
    assert list(seen[0].url.params.multi_items()) == [
        ("origin", "ZRH"),
        ("destination", "PAR"),
        ("month", "2027-01-01"),
        ("currency", "chf"),
        ("market", "ch"),
        ("one_way", "true"),
        ("limit", "31"),
    ]


def test_optional_parameters_are_sent_only_when_given() -> None:
    handler, seen = recording(ok())
    fetch(handler, query(one_way=False, trip_duration=1, show_to_affiliates=False))
    params = dict(seen[0].url.params)
    assert params["one_way"] == "false"
    assert params["trip_duration"] == "1"
    assert params["show_to_affiliates"] == "false"


@pytest.mark.parametrize("market", sorted(ACCEPTED_MARKETS))
def test_market_is_always_sent_explicitly(market: str) -> None:
    handler, seen = recording(ok())

    async def main() -> None:
        async with make_client(handler, market=market) as client:
            await client.month_matrix(query())

    asyncio.run(main())
    assert seen[0].url.params.get_list("market") == [market]


@pytest.mark.parametrize(
    "market",
    ["", " ", "CH", "ch ", " ch", "Ch", "fr", "it", "at", "ru", "us", "de", "xx", "che", None, 1],
)
def test_client_refuses_a_missing_empty_or_unknown_market(market: Any) -> None:
    with pytest.raises(ConfigurationError) as caught:
        TravelpayoutsClient(
            SecretStr(TOKEN),
            market=market,
            budget=FakeFlightsBudget(),
            transport=httpx.MockTransport(ok()),
        )
    assert "market" in str(caught.value)
    if isinstance(market, str) and market.strip():
        assert market.strip() not in str(caught.value).split()


def test_market_is_a_required_argument() -> None:
    with pytest.raises(TypeError):
        TravelpayoutsClient(SecretStr(TOKEN), budget=FakeFlightsBudget())  # type: ignore[call-arg]


def test_the_one_accepted_market_is_ch() -> None:
    """``ch`` only; other markets are no fallback."""
    assert PROJECT_MARKET == "ch" and frozenset({"ch"}) == ACCEPTED_MARKETS
    assert is_accepted_market("ch") and not is_accepted_market("CH")
    for other in ("at", "fr", "it", "ru", "us", "de"):
        assert not is_accepted_market(other)
    assert not is_accepted_market("ch", frozenset({"it"}))


@pytest.mark.parametrize("token", ["", "with space", "tab\there", "ünïcode", "line\nbreak"])
def test_client_refuses_an_invalid_token(token: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        TravelpayoutsClient(
            SecretStr(token),
            market=MARKET,
            budget=FakeFlightsBudget(),
            transport=httpx.MockTransport(ok()),
        )
    assert token.strip() == "" or token not in str(caught.value)


def test_token_must_be_a_secret() -> None:
    with pytest.raises(ConfigurationError):
        TravelpayoutsClient(TOKEN, market=MARKET, budget=FakeFlightsBudget())  # type: ignore[arg-type]


# --- query validation ---------------------------------------------------------------


@pytest.mark.parametrize("currency", ["EUR", "chf", "RUB", "", None])
def test_only_chf_is_requested(currency: Any) -> None:
    with pytest.raises(MonthMatrixQueryError) as caught:
        query(currency=currency)
    assert caught.value.reason == "invalid_currency"


@pytest.mark.parametrize("code", ["zrh", "ZR", "ZRHX", "Z1H", "", " ZRH", "ÄRH", None, 123])
def test_iata_codes_are_three_latin_capitals(code: Any) -> None:
    for field in ("origin", "destination"):
        with pytest.raises(MonthMatrixQueryError) as caught:
            query(**{field: code})
        assert caught.value.reason == "invalid_iata"


def test_same_place_is_refused() -> None:
    with pytest.raises(MonthMatrixQueryError) as caught:
        query(origin="ZRH", destination="ZRH")
    assert caught.value.reason == "same_place"


@pytest.mark.parametrize(
    "month",
    [date(2027, 1, 2), datetime(2027, 1, 1), "2027-01-01", None, 202701],
)
def test_month_is_the_first_day_as_a_date(month: Any) -> None:
    with pytest.raises(MonthMatrixQueryError) as caught:
        query(month=month)
    assert caught.value.reason == "invalid_month"


def test_month_text_is_read_strictly() -> None:
    assert MonthMatrixQuery.month_of("2027-01-01") == date(2027, 1, 1)
    for text in ["2027-01-15", "2027-1-01", "2027-02-30", "2027-01-01T00:00", " 2027-01-01", ""]:
        with pytest.raises(MonthMatrixQueryError):
            MonthMatrixQuery.month_of(text)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("limit", 0, "invalid_limit"),
        ("limit", 32, "invalid_limit"),
        ("limit", True, "invalid_limit"),
        ("limit", "31", "invalid_limit"),
        ("one_way", "true", "invalid_one_way"),
        ("one_way", 1, "invalid_one_way"),
        ("trip_duration", 0, "invalid_trip_duration"),
        ("trip_duration", 53, "invalid_trip_duration"),
        ("trip_duration", True, "invalid_trip_duration"),
        ("show_to_affiliates", "false", "invalid_show_to_affiliates"),
    ],
)
def test_other_parameters_are_checked(field: str, value: Any, reason: str) -> None:
    with pytest.raises(MonthMatrixQueryError) as caught:
        query(**{field: value})
    assert caught.value.reason == reason


def test_required_values_have_no_defaults() -> None:
    with pytest.raises(TypeError):
        MonthMatrixQuery(origin="ZRH", destination="PAR", month=date(2027, 1, 1))  # type: ignore[call-arg]


def test_an_invalid_query_sends_nothing() -> None:
    handler, seen = recording(ok())
    with pytest.raises(TypeError):
        run(lambda client: client.month_matrix({"origin": "ZRH"}), handler)  # type: ignore[arg-type]
    assert seen == []


# --- parsing ------------------------------------------------------------------------


def test_valid_answer_is_parsed_field_by_field() -> None:
    result = fetch(ok())
    assert result.market == "ch" and result.query == query() and result.received_at == NOW
    assert result.answer.currency == "CHF"
    assert result.answer.rejected_records == 0
    first, second = result.answer.records
    assert first.depart_date == date(2027, 1, 14)
    assert first.value == Decimal(59) and isinstance(first.value, Decimal)
    assert first.origin == "ZRH" and first.destination == "PAR"
    assert first.found_at == datetime(2026, 12, 6, 15, 18, 27, tzinfo=UTC)
    assert first.found_at_is_midnight_utc is False
    assert first.actual is True and first.trip_class == 0 and first.number_of_changes == 1
    assert first.gate == "Example Agency"
    assert first.return_date is None
    assert second.number_of_changes == 0


def test_records_have_no_currency_or_unknown_fields() -> None:
    record = fetch(ok()).answer.records[0]
    assert not hasattr(record, "currency")
    assert not hasattr(record, "distance") and not hasattr(record, "show_to_affiliates")


def test_midnight_found_at_is_kept_as_sent() -> None:
    record = fetch(ok()).answer.records[1]
    assert record.found_at == datetime(2026, 12, 12, 0, 0, tzinfo=UTC)
    assert record.found_at_is_midnight_utc is True
    assert record.gate == ""


def test_found_at_with_an_offset_is_the_same_instant_in_utc() -> None:
    parsed = parse_month_matrix(
        answer({**RECORD, "found_at": "2026-12-06T16:18:27+01:00"}), currency="CHF"
    )
    assert parsed.records[0].found_at == datetime(2026, 12, 6, 15, 18, 27, tzinfo=UTC)


@pytest.mark.parametrize("value", [None, ""])
def test_return_date_null_or_empty_is_none(value: Any) -> None:
    parsed = parse_month_matrix(answer({**RECORD, "return_date": value}), currency="CHF")
    assert parsed.records[0].return_date is None


def test_return_date_is_parsed_when_given() -> None:
    parsed = parse_month_matrix(answer({**RECORD, "return_date": "2027-01-21"}), currency="CHF")
    assert parsed.records[0].return_date == date(2027, 1, 21)


def test_missing_and_null_optional_fields_are_none() -> None:
    minimal = {"depart_date": "2027-01-14", "value": 59}
    nulls = {
        **minimal,
        **dict.fromkeys(
            [
                "origin",
                "destination",
                "found_at",
                "actual",
                "trip_class",
                "number_of_changes",
                "gate",
            ]
        ),
    }
    for item in (minimal, nulls):
        record = parse_month_matrix(answer(item), currency="CHF").records[0]
        assert record.gate is None and record.found_at is None and record.actual is None
        assert record.origin is None and record.destination is None
        assert record.trip_class is None and record.number_of_changes is None
        assert record.found_at_is_midnight_utc is False


def test_float_value_is_kept_exactly() -> None:
    parsed = parse_month_matrix(answer({**RECORD, "value": 59.5}), currency="CHF")
    assert parsed.records[0].value == Decimal("59.5")


def test_origin_is_kept_even_when_it_differs_from_the_request() -> None:
    parsed = parse_month_matrix(answer({**RECORD, "origin": "EAP"}), currency="CHF")
    assert parsed.records[0].origin == "EAP"  # not replaced, not judged here


@pytest.mark.parametrize(
    "bad",
    [
        {"depart_date": None},
        {"depart_date": "2027-02-30"},
        {"depart_date": "14.01.2027"},
        {"value": "59"},
        {"value": True},
        {"value": None},
        {"return_date": "soon"},
        {"found_at": "2026-12-06T15:18:27"},  # no zone: never guessed
        {"found_at": "yesterday"},
        {"found_at": 1765034307},
        {"actual": "true"},
        {"trip_class": "0"},
        {"number_of_changes": 1.0},
        {"number_of_changes": False},
        {"gate": 5},
        {"origin": 7},
    ],
)
def test_an_unreadable_record_is_counted_not_guessed(bad: dict[str, Any]) -> None:
    parsed = parse_month_matrix(answer(RECORD, {**RECORD, **bad}), currency="CHF")
    assert len(parsed.records) == 1 and parsed.rejected_records == 1


def test_non_object_records_are_counted() -> None:
    parsed = parse_month_matrix(answer(RECORD, "x", 5, None, []), currency="CHF")  # type: ignore[arg-type]
    assert len(parsed.records) == 1 and parsed.rejected_records == 4


def test_empty_data_is_an_answer_without_records() -> None:
    result = fetch(ok(answer()))
    assert result.answer.records == () and result.answer.rejected_records == 0


def test_rejected_records_are_logged_as_a_count_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    fetch(ok(answer(RECORD, {**RECORD, "value": "secret-looking"})))
    assert "1 record(s) could not be read" in caplog.text
    assert "secret-looking" not in caplog.text and TOKEN not in caplog.text


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ([], "not_an_object"),
        ("text", "not_an_object"),
        ({"data": [], "currency": "chf"}, "success_false"),
        ({"success": False, "data": [], "currency": "chf", "error": "x"}, "success_false"),
        ({"success": "true", "data": [], "currency": "chf"}, "success_false"),
        ({"success": True, "currency": "chf"}, "data_not_a_list"),
        ({"success": True, "data": {}, "currency": "chf"}, "data_not_a_list"),
        ({"success": True, "data": []}, "currency_missing"),
        ({"success": True, "data": [], "currency": None}, "currency_missing"),
        ({"success": True, "data": [], "currency": "eur"}, "currency_mismatch"),
    ],
)
def test_wrong_top_level_is_a_bad_response(body: object, reason: str) -> None:
    with pytest.raises(MonthMatrixFormatError) as direct:
        parse_month_matrix(body, currency="CHF")
    assert direct.value.reason == reason
    with pytest.raises(ProviderBadResponse) as caught:
        fetch(ok(body))
    assert caught.value.reason == reason and caught.value.provider == "travelpayouts"


def test_upper_case_currency_in_the_answer_is_accepted() -> None:
    assert fetch(ok(answer(RECORD, currency="CHF"))).answer.currency == "CHF"


# --- errors -------------------------------------------------------------------------


def raising(exc: Exception) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


def status(code: int, **kwargs: Any) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(code, **kwargs)

    return handler


@pytest.mark.parametrize(
    "exc", [httpx.ReadTimeout("t"), httpx.ConnectTimeout("t"), httpx.PoolTimeout("t")]
)
def test_timeout(exc: Exception) -> None:
    with pytest.raises(ProviderTimeout) as caught:
        fetch(raising(exc))
    assert caught.value.reason == "timeout" and caught.value.retryable


@pytest.mark.parametrize(
    "exc", [httpx.ConnectError("x"), httpx.ReadError("x"), httpx.RemoteProtocolError("x")]
)
def test_network_error(exc: Exception) -> None:
    with pytest.raises(ProviderUnavailable) as caught:
        fetch(raising(exc))
    assert caught.value.reason == "network"


@pytest.mark.parametrize("code", [500, 502, 503, 504])
def test_server_errors(code: int) -> None:
    with pytest.raises(ProviderUnavailable) as caught:
        fetch(status(code, text="internal details"))
    assert caught.value.reason == f"http_{code}"
    assert "internal details" not in str(caught.value)


@pytest.mark.parametrize("code", [401, 403])
def test_auth_errors(code: int) -> None:
    with pytest.raises(ProviderAuthError) as caught:
        fetch(status(code, json={"error": "bad token"}))
    assert caught.value.reason == f"http_{code}" and not caught.value.retryable


@pytest.mark.parametrize("code", [400, 404, 405, 418, 422])
def test_other_client_errors(code: int) -> None:
    with pytest.raises(ProviderBadResponse) as caught:
        fetch(status(code, json={"error": "details"}))
    assert caught.value.reason == f"http_{code}"


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("30", 30),
        (" 7 ", 7),
        ("0", 1),
        ("9999999", 60),
        ("Wed, 21 Oct 2026 07:28:00 GMT", 1),  # in the past of the fake budget's clock
        (None, 60),
        ("999999", 60),
    ],
)
def test_rate_limited(header: str | None, expected: int) -> None:
    """A 429 is raised with the shared pause as ``retry_after``: Retry-After
    bounded to 1..60 s, 60 s without a usable value (Travelpayouts blocks until the end
    of the minute). Both header forms: tests/test_flights_retry_after.py."""
    headers = {"Retry-After": header} if header is not None else {}
    with pytest.raises(ProviderRateLimited) as caught:
        fetch(status(429, headers=headers))
    assert caught.value.reason == "http_429" and caught.value.retry_after == expected


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_redirect_is_not_followed(code: int) -> None:
    handler, seen = recording(status(code, headers={"Location": "https://elsewhere.example/x"}))
    with pytest.raises(ProviderBadResponse) as caught:
        fetch(handler)
    assert caught.value.reason == f"http_{code}"
    assert len(seen) == 1  # the token went nowhere else


@pytest.mark.parametrize(
    "content", [b"", b"not json", b"{", b'{"success": true, "data": [NaN]}', b"\xff\xfe\x00"]
)
def test_invalid_json(content: bytes) -> None:
    with pytest.raises(ProviderBadResponse) as caught:
        fetch(status(200, content=content))
    assert caught.value.reason == "invalid_json"


def test_too_large_by_content_length() -> None:
    body = b"x" * 10
    handler = status(200, content=body, headers={"Content-Length": str(MAX_RESPONSE_BYTES + 1)})
    with pytest.raises(ProviderBadResponse) as caught:
        fetch(handler)
    assert caught.value.reason == "too_large"


def test_too_large_after_decompression() -> None:
    raw = b" " * (MAX_RESPONSE_BYTES + 10)
    handler = status(200, content=gzip.compress(raw), headers={"Content-Encoding": "gzip"})
    with pytest.raises(ProviderBadResponse) as caught:
        fetch(handler)
    assert caught.value.reason == "too_large"


def test_gzip_answer_is_read() -> None:
    payload = json.dumps(answer(RECORD)).encode()
    handler = status(200, content=gzip.compress(payload), headers={"Content-Encoding": "gzip"})
    assert len(fetch(handler).answer.records) == 1


def test_undecodable_body() -> None:
    handler = status(200, content=b"not gzip", headers={"Content-Encoding": "gzip"})
    with pytest.raises(ProviderBadResponse) as caught:
        fetch(handler)
    assert caught.value.reason == "undecodable_body"


def test_no_retry_after_any_error() -> None:
    for handler in (raising(httpx.ReadTimeout("t")), status(503), status(429), status(200)):
        counted, seen = recording(handler)
        with pytest.raises(ProviderError):
            fetch(counted)
        assert len(seen) == 1


# --- secrets, network, lifecycle ----------------------------------------------------

ALL_FAILURES = [
    raising(httpx.ReadTimeout("t")),
    raising(httpx.ConnectError("x")),
    status(401),
    status(429),
    status(500),
    status(302),
    status(200, content=b"bad"),
    ok({"success": False}),
]


@pytest.mark.parametrize("handler", ALL_FAILURES)
def test_token_is_not_in_logs_or_errors(handler: Handler, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ProviderError) as caught:
        fetch(handler)
    assert TOKEN not in str(caught.value) and TOKEN not in repr(caught.value)
    assert TOKEN not in caplog.text
    assert any("Travelpayouts request failed" in r.getMessage() for r in caplog.records)
    error = caught.value
    assert error.__cause__ is None and (error.__context__ is None or error.__suppress_context__)


def test_token_is_not_in_success_logs_or_repr(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    result = fetch(ok())
    client = make_client(ok())
    try:
        assert TOKEN not in caplog.text
        assert TOKEN not in repr(client) and TOKEN not in repr(result)
    finally:
        asyncio.run(client.aclose())


def quiet_http_libraries(caplog: pytest.LogCaptureFixture) -> None:
    """As ``configure_logging`` does in the app: httpx logs request URLs (with the route in
    the query string) at INFO, so the project keeps it at WARNING at any LOG_LEVEL."""
    assert {"httpx", "httpcore"} <= set(QUIET_LOGGERS)
    for name in QUIET_LOGGERS:
        caplog.set_level(logging.WARNING, logger=name)


@pytest.mark.parametrize("handler", [ok(), *ALL_FAILURES])
def test_route_and_dates_are_not_logged(handler: Handler, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    quiet_http_libraries(caplog)
    try:
        fetch(handler)
    except ProviderError:
        pass
    assert "ZRH" not in caplog.text and "2027-01" not in caplog.text
    assert "month-matrix" not in caplog.text


def test_client_is_closed_by_async_with() -> None:
    async def main() -> TravelpayoutsClient:
        async with make_client(ok()) as client:
            assert not client.is_closed
            await client.month_matrix(query())
        return client

    assert asyncio.run(main()).is_closed


def test_client_is_closed_after_an_error_and_aclose_twice_is_safe() -> None:
    async def main() -> TravelpayoutsClient:
        client = make_client(status(500))
        try:
            async with client:
                await client.month_matrix(query())
        except ProviderUnavailable:
            pass
        await client.aclose()
        return client

    assert asyncio.run(main()).is_closed


def test_building_the_client_sends_nothing() -> None:
    handler, seen = recording(ok())
    client = make_client(handler)
    asyncio.run(client.aclose())
    assert seen == []


def test_import_creates_no_http_client() -> None:
    assert not any(
        isinstance(value, httpx.AsyncClient | httpx.Client)
        for value in vars(client_module).values()
    )


def test_without_a_mock_no_real_request_can_leave() -> None:
    """The root conftest refuses non-loopback requests: a client without a mock transport
    fails before any byte is sent to Travelpayouts."""

    async def main() -> None:
        async with TravelpayoutsClient(
            SecretStr(TOKEN), market=MARKET, budget=FakeFlightsBudget()
        ) as client:
            await client.month_matrix(query())

    with pytest.raises(AssertionError, match="real network access in tests"):
        asyncio.run(main())
