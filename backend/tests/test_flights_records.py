"""Record-level handling of ``month-matrix`` answers, through
``FlightsService`` on ``httpx.MockTransport``: an empty answer, a partial answer and an
answer none of whose records can be read are three different outcomes, counted exactly and
logged as counts only. No network (the root conftest also blocks real requests)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from app.core.config import load_settings
from app.core.errors import (
    ProviderAuthError,
    ProviderBadResponse,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.core.logging import _QUIET_LOGGERS as QUIET_LOGGERS
from app.modules.flights.client import MonthMatrixResult
from app.modules.flights.schemas import (
    MAX_VALUE,
    MonthMatrixFormatError,
    MonthMatrixQuery,
    parse_month_matrix,
)
from app.modules.flights.service import FlightsService
from tests.fakes import FAKE_SECRETS, FakeFlightsBudget

TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
MARKET = "ch"  # any accepted value: tests do not choose the product's market
QUERY = MonthMatrixQuery(
    origin="GVA", destination="ROM", month=date(2027, 1, 1), currency="CHF", one_way=True, limit=31
)
GOOD: dict[str, Any] = {
    "depart_date": "2027-01-14",
    "return_date": "",
    "value": 59,
    "number_of_changes": 1,
    "found_at": "2026-12-06T15:18:27Z",
    "actual": True,
    "trip_class": 0,
    "gate": "Example Agency",
    "origin": "GVA",
    "destination": "FCO",
}
GOOD_2: dict[str, Any] = {**GOOD, "depart_date": "2027-01-20", "value": 72.5, "gate": ""}
MIDNIGHT: dict[str, Any] = {**GOOD, "depart_date": "2027-01-16", "found_at": "2026-12-12T00:00:00Z"}
# A recognisable marker inside a bad record: it must never reach a log.
LEAK = "leak-marker-7f3c"
BAD_DATE: dict[str, Any] = {**GOOD, "depart_date": f"2027-02-30-{LEAK}"}
BAD_VALUE: dict[str, Any] = {**GOOD, "value": LEAK}
BAD_FOUND_AT: dict[str, Any] = {**GOOD, "found_at": f"yesterday {LEAK}"}
NAIVE_FOUND_AT: dict[str, Any] = {**GOOD, "found_at": "2026-12-06T15:18:27"}


# The GOOD record as JSON members without ``value``, ready for a value written as JSON text.
GOOD_JSON = json.dumps({k: v for k, v in GOOD.items() if k != "value"})[1:-1] + ", "


def body(*records: object, **top: Any) -> dict[str, Any]:
    return {"success": True, "data": list(records), "currency": "chf", **top}


def service_for(handler: Any) -> FlightsService:
    settings = load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_api_token=TOKEN,
        travelpayouts_market=MARKET,
    )
    service = FlightsService.from_settings(
        settings, transport=httpx.MockTransport(handler), budget=FakeFlightsBudget()
    )
    assert service is not None
    return service


def fetch(payload: object) -> MonthMatrixResult:
    async def main() -> MonthMatrixResult:
        async with service_for(lambda request: httpx.Response(200, json=payload)) as service:
            return await service._month_matrix(QUERY)

    return asyncio.run(main())


def fetch_with(handler: Any) -> MonthMatrixResult:
    async def main() -> MonthMatrixResult:
        async with service_for(handler) as service:
            return await service._month_matrix(QUERY)

    return asyncio.run(main())


@pytest.fixture
def logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    """Everything at DEBUG, httpx/httpcore as the application configures them (WARNING:
    they print full URLs at INFO, see app.core.logging)."""
    assert {"httpx", "httpcore"} <= set(QUIET_LOGGERS)
    caplog.set_level(logging.DEBUG)
    for name in ("httpx", "httpcore"):
        caplog.set_level(logging.WARNING, logger=name)
    return caplog


# --- A. Empty answer: a normal answer without records ---------------------------------


def test_empty_data_is_a_normal_answer_without_records(logs: pytest.LogCaptureFixture) -> None:
    answer = fetch(body()).answer
    assert answer.records == ()
    assert answer.rejected_records == 0 and answer.received_records == 0
    assert "could not be read" not in logs.text


def test_missing_data_is_a_top_level_error_not_an_empty_answer() -> None:
    """The documented answer always carries ``data``: its absence is not "no data"."""
    payload = {"success": True, "currency": "chf"}
    with pytest.raises(ProviderBadResponse) as caught:
        fetch(payload)
    assert caught.value.reason == "data_not_a_list"


@pytest.mark.parametrize("data", [None, {}, "x", 0])
def test_data_that_is_not_a_list_is_refused(data: object) -> None:
    with pytest.raises(ProviderBadResponse) as caught:
        fetch({"success": True, "data": data, "currency": "chf"})
    assert caught.value.reason == "data_not_a_list"


# --- B. Valid and partial answers -----------------------------------------------------


def test_one_valid_record() -> None:
    answer = fetch(body(GOOD)).answer
    assert len(answer.records) == 1
    assert answer.rejected_records == 0 and answer.received_records == 1
    record = answer.records[0]
    assert record.depart_date == date(2027, 1, 14)
    assert record.value == Decimal(59) and isinstance(record.value, Decimal)
    assert (record.origin, record.destination) == ("GVA", "FCO")
    assert record.return_date is None
    assert record.actual is True and record.trip_class == 0
    assert record.number_of_changes == 1 and record.gate == "Example Agency"


def test_several_valid_records_keep_their_order_and_values() -> None:
    answer = fetch(body(GOOD, GOOD_2, MIDNIGHT)).answer
    assert [r.depart_date.day for r in answer.records] == [14, 20, 16]
    assert answer.records[1].value == Decimal("72.5")
    assert answer.records[1].gate == ""  # kept as sent, not dropped or replaced
    assert answer.rejected_records == 0 and answer.received_records == 3


def test_a_return_date_is_kept_when_present() -> None:
    answer = fetch(body({**GOOD, "return_date": "2027-01-21"})).answer
    assert answer.records[0].return_date == date(2027, 1, 21)


def test_one_bad_record_among_good_ones_is_left_out() -> None:
    answer = fetch(body(GOOD, BAD_VALUE)).answer
    assert len(answer.records) == 1 and answer.records[0].depart_date == date(2027, 1, 14)
    assert answer.rejected_records == 1 and answer.received_records == 2


def test_a_mixed_answer_is_returned_partially_with_exact_counts() -> None:
    sent = [GOOD, BAD_DATE, GOOD_2, BAD_VALUE, "not-a-record", MIDNIGHT, BAD_FOUND_AT, None]
    answer = fetch(body(*sent)).answer
    assert [r.depart_date.day for r in answer.records] == [14, 20, 16]
    assert answer.rejected_records == 5
    assert answer.received_records == len(sent) == len(answer.records) + answer.rejected_records


@pytest.mark.parametrize("bad_count", [1, 2, 7])
def test_rejected_count_is_exact(bad_count: int) -> None:
    answer = fetch(body(GOOD, *([BAD_VALUE] * bad_count))).answer
    assert answer.rejected_records == bad_count
    assert answer.received_records == bad_count + 1


# --- C. No record readable: refused, never an empty answer ----------------------------


@pytest.mark.parametrize(
    "records",
    [
        [BAD_VALUE],
        [BAD_DATE, BAD_VALUE, BAD_FOUND_AT],
        ["x", 5, None, []],
        [NAIVE_FOUND_AT, {**GOOD, "actual": "true"}],
    ],
)
def test_an_answer_with_no_readable_record_is_refused(records: list[object]) -> None:
    with pytest.raises(ProviderBadResponse) as caught:
        fetch(body(*records))
    assert caught.value.reason == "all_records_rejected"
    assert caught.value.__cause__ is None


def test_all_rejected_counts_every_entry_sent() -> None:
    with pytest.raises(MonthMatrixFormatError) as caught:
        parse_month_matrix(body(BAD_DATE, BAD_VALUE, "x"), currency="CHF")
    assert caught.value.reason == "all_records_rejected"
    assert caught.value.rejected_records == 3


# A found_at at the edge of the date range with an
# offset has no UTC instant; converting it raised OverflowError, which escaped the record
# check and broke the whole answer (HTTP 500). It now rejects that record only.
POSITIVE_EDGE: dict[str, Any] = {**GOOD, "found_at": "0001-01-01T00:30:00+01:00"}
NEGATIVE_EDGE: dict[str, Any] = {**GOOD, "found_at": "9999-12-31T23:59:59-01:00"}


@pytest.mark.parametrize("edge", [POSITIVE_EDGE, NEGATIVE_EDGE], ids=["plus", "minus"])
def test_an_edge_found_at_rejects_only_that_record(edge: dict[str, Any]) -> None:
    answer = parse_month_matrix(body(edge, GOOD_2), currency="CHF")
    assert answer.rejected_records == 1 and answer.received_records == 2
    assert [r.depart_date for r in answer.records] == [date(2027, 1, 20)]
    answer = fetch(body(edge, GOOD_2)).answer  # through the client as well
    assert answer.rejected_records == 1 and len(answer.records) == 1


def test_edge_found_at_values_at_the_limit_without_overflow_are_kept() -> None:
    # The same edges in UTC exist: kept as instants (their class is decided elsewhere).
    for text in ("9999-12-31T23:59:59Z", "0001-01-01T00:30:00Z", "9999-12-31T23:59:59+01:00"):
        answer = parse_month_matrix(body({**GOOD, "found_at": text}), currency="CHF")
        assert answer.rejected_records == 0 and answer.records[0].found_at is not None


def test_only_edge_found_at_records_refuse_the_answer_as_all_rejected() -> None:
    with pytest.raises(MonthMatrixFormatError) as caught:
        parse_month_matrix(body(POSITIVE_EDGE, NEGATIVE_EDGE), currency="CHF")
    assert caught.value.reason == "all_records_rejected"
    assert caught.value.rejected_records == 2
    with pytest.raises(ProviderBadResponse) as provider_error:
        fetch(body(POSITIVE_EDGE, NEGATIVE_EDGE))
    assert provider_error.value.reason == "all_records_rejected"


def test_a_midnight_utc_found_at_written_with_another_offset_is_flagged() -> None:
    sent = {**GOOD, "found_at": "2026-12-19T01:00:00+01:00"}
    record = parse_month_matrix(body(sent), currency="CHF").records[0]
    assert record.found_at == datetime(2026, 12, 19, 0, 0, tzinfo=UTC)
    assert record.found_at_is_midnight_utc


def test_all_rejected_is_logged_as_counts_only(logs: pytest.LogCaptureFixture) -> None:
    with pytest.raises(ProviderBadResponse):
        fetch(body(BAD_DATE, BAD_VALUE))
    assert "2 record(s) could not be read (of 2)" in logs.text
    assert "ProviderBadResponse (all_records_rejected)" in logs.text
    assert LEAK not in logs.text


# --- Single-record checks --------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"depart_date": "2027-02-30"},
        {"depart_date": "14.01.2027"},
        {"depart_date": "2027-1-14"},
        {"depart_date": None},
        {"depart_date": 20270114},
    ],
)
def test_an_invalid_departure_date_rejects_only_that_record(bad: dict[str, Any]) -> None:
    answer = fetch(body(GOOD, {**GOOD, **bad})).answer
    assert len(answer.records) == 1 and answer.rejected_records == 1


@pytest.mark.parametrize(
    "value",
    ["59", None, True, float("nan"), float("inf"), float("-inf"), [59], {"amount": 59}],
)
def test_an_invalid_value_rejects_only_that_record(value: object) -> None:
    # NaN/Infinity cannot be sent as JSON by httpx: checked on the parser directly.
    parsed = parse_month_matrix(body(GOOD, {**GOOD, "value": value}), currency="CHF")
    assert len(parsed.records) == 1 and parsed.rejected_records == 1


# --- value range (one record, 0 < value <= 10 000 CHF) -----------------


def test_the_highest_value_is_10000_chf() -> None:
    assert MAX_VALUE == Decimal("10000") and isinstance(MAX_VALUE, Decimal)


# Each value is parsed from JSON text, exactly as the client decodes an answer.
@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("0.01", Decimal("0.01")),
        ("0.00001", Decimal("0.00001")),
        ("1", Decimal(1)),
        ("9999.99", Decimal("9999.99")),
        ("10000", Decimal(10000)),
        ("10000.00", Decimal("10000.0")),
    ],
)
def test_a_value_in_range_is_kept_exactly(text: str, kept: Decimal) -> None:
    record = json.loads(f'{{{GOOD_JSON}"value": {text}}}')
    parsed = parse_month_matrix(body(record), currency="CHF")
    assert parsed.rejected_records == 0
    assert parsed.records[0].value == kept and isinstance(parsed.records[0].value, Decimal)


@pytest.mark.parametrize(
    "text",
    ["0", "0.0", "-0.0", "-0.01", "-1", "-5", "10000.01", "10001", "1e300", "10" + "0" * 40],
)
def test_a_value_out_of_range_rejects_only_that_record(text: str) -> None:
    bad = json.loads(f'{{{GOOD_JSON}"value": {text}}}')
    parsed = parse_month_matrix(body(GOOD, bad), currency="CHF")
    assert parsed.received_records == 2 and parsed.rejected_records == 1
    assert [record.value for record in parsed.records] == [Decimal(59)]


def test_only_out_of_range_values_refuse_the_answer() -> None:
    records = [{**GOOD, "value": value} for value in (0, -1, 10000.01, 10**12)]
    with pytest.raises(MonthMatrixFormatError) as caught:
        parse_month_matrix(body(*records), currency="CHF")
    assert caught.value.reason == "all_records_rejected"
    assert caught.value.rejected_records == 4


@pytest.mark.parametrize(
    "found_at",
    ["yesterday", "2026-12-06T15:18:27", "2026-12-06", "", 1733500000, "2026-13-06T15:18:27Z"],
)
def test_an_invalid_found_at_rejects_only_that_record(found_at: object) -> None:
    answer = fetch(body(GOOD, {**GOOD, "found_at": found_at})).answer
    assert len(answer.records) == 1 and answer.rejected_records == 1


def test_found_at_keeps_the_exact_instant() -> None:
    sent = {**GOOD, "found_at": "2026-12-06T17:18:27.250+02:00"}
    record = fetch(body(sent)).answer.records[0]
    expected = datetime(2026, 12, 6, 17, 18, 27, 250000, tzinfo=timezone(timedelta(hours=2)))
    assert record.found_at == expected  # the same instant: not rounded, not shifted
    assert record.found_at is not None and record.found_at.tzinfo is not None
    assert record.found_at.microsecond == 250000
    assert not record.found_at_is_midnight_utc


def test_found_at_is_not_replaced_by_the_receive_time() -> None:
    result = fetch(body(GOOD))
    assert result.answer.records[0].found_at == datetime(2026, 12, 6, 15, 18, 27, tzinfo=UTC)
    assert result.answer.records[0].found_at != result.received_at


def test_midnight_found_at_is_kept_and_only_flagged() -> None:
    record = fetch(body(MIDNIGHT)).answer.records[0]
    assert record.found_at == datetime(2026, 12, 12, 0, 0, tzinfo=UTC)
    assert record.found_at_is_midnight_utc
    # Nothing else is derived from it: the other fields stay as sent.
    assert record.actual is True and record.gate == "Example Agency"


def test_missing_found_at_stays_unknown() -> None:
    sent = {key: value for key, value in GOOD.items() if key != "found_at"}
    record = fetch(body(sent)).answer.records[0]
    assert record.found_at is None and not record.found_at_is_midnight_utc


# --- Logs ------------------------------------------------------------------------------


def test_logs_hold_no_record_content_token_or_url(logs: pytest.LogCaptureFixture) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=body(GOOD, BAD_DATE, BAD_VALUE, BAD_FOUND_AT))

    answer = fetch_with(handler).answer
    assert answer.rejected_records == 3
    assert "3 record(s) could not be read (of 4)" in logs.text
    text = logs.text
    assert LEAK not in text
    assert TOKEN not in text
    assert str(seen[0].url) not in text and "?" not in text
    for fragment in ("GVA", "ROM", "FCO", "2027-01", "Example Agency", "month-matrix", MARKET):
        assert fragment not in text
    # Only fixed texts and numbers: every record of the module's own logger.
    own = [r for r in logs.records if r.name.startswith("app.modules.flights")]
    assert own and all(r.args is None or all(isinstance(a, int | str) for a in r.args) for r in own)
    assert all("could not be read" in r.getMessage() for r in own)


# --- Provider errors keep the client's behaviour ------------------------------------


def _raise(exc: Exception) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


@pytest.mark.parametrize(
    ("handler", "error", "reason"),
    [
        (_raise(httpx.ReadTimeout("t")), ProviderTimeout, "timeout"),
        (_raise(httpx.ConnectError("c")), ProviderUnavailable, "network"),
        (lambda r: httpx.Response(503), ProviderUnavailable, "http_503"),
        (lambda r: httpx.Response(401), ProviderAuthError, "http_401"),
        (lambda r: httpx.Response(403), ProviderAuthError, "http_403"),
        (lambda r: httpx.Response(404), ProviderBadResponse, "http_404"),
        (lambda r: httpx.Response(200, content=b"{not json"), ProviderBadResponse, "invalid_json"),
        (
            lambda r: httpx.Response(200, json={"success": False, "data": [GOOD]}),
            ProviderBadResponse,
            "success_false",
        ),
        (
            lambda r: httpx.Response(200, json={**body(GOOD), "currency": "eur"}),
            ProviderBadResponse,
            "currency_mismatch",
        ),
    ],
)
def test_provider_errors_are_unchanged(handler: Any, error: type[Exception], reason: str) -> None:
    calls: list[httpx.Request] = []

    def counting(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    with pytest.raises(error) as caught:
        fetch_with(counting)
    assert getattr(caught.value, "reason", None) == reason
    assert len(calls) == 1  # no retry


def test_rate_limit_is_unchanged() -> None:
    with pytest.raises(ProviderRateLimited) as caught:
        fetch_with(lambda r: httpx.Response(429, headers={"Retry-After": "30"}))
    assert caught.value.retry_after == 30
