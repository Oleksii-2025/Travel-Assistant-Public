"""Normalization of ``month-matrix`` results: the pure function on parsed
answers, and ``FlightsService.estimate`` on ``httpx.MockTransport``. No network (the root
conftest also blocks real requests)."""

from __future__ import annotations

import ast
import asyncio
import copy
import dataclasses
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.core.config import FLIGHT_AMOUNTS_HIDDEN, FLIGHT_AMOUNTS_T1T2_V1, load_settings
from app.core.errors import ProviderBadResponse, ProviderUnavailable
from app.modules.flights import normalize as normalize_module
from app.modules.flights.client import MonthMatrixResult as ClientResult
from app.modules.flights.normalize import (
    DayEstimate,
    EstimateCounts,
    FlightEstimate,
    normalize_month_matrix,
)
from app.modules.flights.schemas import (
    MonthMatrixQuery,
    MonthMatrixQueryError,
    MonthMatrixResult,
    parse_month_matrix,
)
from app.modules.flights.service import FlightsService
from tests.fakes import FAKE_SECRETS, FakeFlightsBudget

TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
NOW = datetime(2026, 12, 12, 21, 0, tzinfo=UTC)
DAY = date(2027, 1, 14)
TODAY = date(2026, 12, 12)  # NOW in Europe/Zurich
# The found_at of rec() as parsed (kept on each day), and the backend's time
# given to FlightsService.estimate: 3 hours later, so these observations are T1.
FOUND = datetime(2026, 12, 6, 15, 18, 27, tzinfo=UTC)
SERVICE_NOW = FOUND + timedelta(hours=3)
# found_at of the invented record (fixtures/travelpayouts).
EXAMPLE_FOUND = datetime(2026, 11, 20, 10, 20, 30, tzinfo=UTC)


def rec(day: int, value: Any = 60, **changes: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "depart_date": f"2027-01-{day:02d}",
        "return_date": "",
        "value": value,
        "number_of_changes": 0,
        "found_at": "2026-12-06T15:18:27Z",
        "actual": True,
        "trip_class": 0,
        "gate": "Example Agency",
        "origin": "ZRH",
        "destination": "PAR",
    }
    record.update(changes)
    return record


def result(*records: object, origin: str = "ZRH", destination: str = "PAR") -> MonthMatrixResult:
    query = MonthMatrixQuery(
        origin=origin,
        destination=destination,
        month=date(2027, 1, 1),
        currency="CHF",
        one_way=True,
        limit=31,
    )
    body = {"success": True, "data": list(records), "currency": "chf"}
    answer = parse_month_matrix(body, currency="CHF")
    return MonthMatrixResult(query=query, market="ch", answer=answer, received_at=NOW)


def norm(res: MonthMatrixResult, day: date = DAY, **kw: Any) -> FlightEstimate:
    args: dict[str, Any] = {"cabin": "economy", "one_way": True, **kw}
    today = kw.get("today", TODAY)
    return normalize_month_matrix(res, day, args["cabin"], args["one_way"], today=today)


def balanced(counts: EstimateCounts) -> bool:
    on_route = (
        counts.received_records
        - counts.rejected_records
        - counts.missing_gate_records
        - counts.route_mismatch_records
    )
    if not 0 <= counts.alias_route_records <= on_route:
        return False
    return counts.received_records == (
        counts.rejected_records
        + counts.missing_gate_records
        + counts.route_mismatch_records
        + counts.out_of_month_records
        + counts.unsupported_trip_class_records
        + counts.outside_date_window_records
        + counts.duplicate_date_records
        + counts.accepted_records
    )


# --- C. Chosen day and other days -----------------------------------------------------


def test_exact_date_match_is_the_chosen_day_estimate() -> None:
    estimate = norm(result(rec(14, 59)))
    assert estimate.selected == DayEstimate(date(2027, 1, 14), Decimal(59), 0, FOUND)
    assert estimate.other_dates == () and estimate.unsupported_reason is None


def test_no_record_for_the_chosen_day_means_no_estimate_for_it() -> None:
    estimate = norm(result(rec(13, 50), rec(15, 70)))
    assert estimate.selected is None
    assert [d.depart_date.day for d in estimate.other_dates] == [13, 15]


def test_a_neighbouring_date_is_returned_separately_with_its_own_date() -> None:
    estimate = norm(result(rec(14, 59), rec(15, 40)))
    assert estimate.selected is not None and estimate.selected.amount == Decimal(59)
    assert estimate.other_dates == (DayEstimate(date(2027, 1, 15), Decimal(40), 0, FOUND),)


def test_a_neighbouring_date_never_becomes_the_chosen_day_price() -> None:
    estimate = norm(result(rec(13, 10), rec(15, 20)))  # cheaper days around, none on the 14th
    assert estimate.selected is None
    assert all(d.depart_date != DAY for d in estimate.other_dates)


def test_the_chosen_day_is_not_repeated_among_other_dates() -> None:
    estimate = norm(result(rec(14), rec(2), rec(30)))
    assert DAY not in [d.depart_date for d in estimate.other_dates]


def test_other_dates_are_sorted_by_date_not_by_price_or_found_at() -> None:
    estimate = norm(
        result(
            rec(20, 10, found_at="2026-12-12T00:00:00Z"),
            rec(3, 99, found_at="2026-11-01T10:00:00Z"),
            rec(9, 50, found_at="2026-12-11T23:59:59Z"),
        )
    )
    assert [d.depart_date.day for d in estimate.other_dates] == [3, 9, 20]


def test_found_at_does_not_change_the_result() -> None:
    """found_at decides neither acceptance, order nor amounts (it is only
    carried along, exactly as parsed, for the freshness check in the service)."""
    plain = norm(result(rec(14), rec(15, 40)))
    other = norm(result(rec(14, found_at="2026-12-12T00:00:00Z"), rec(15, 40, found_at=None)))
    strip = lambda e: dataclasses.replace(  # noqa: E731
        e,
        selected=dataclasses.replace(e.selected, found_at=None),
        other_dates=tuple(dataclasses.replace(d, found_at=None) for d in e.other_dates),
    )
    assert strip(plain) == strip(other)
    assert plain.selected is not None and other.selected is not None
    assert plain.selected.found_at == FOUND
    assert other.selected.found_at == datetime(2026, 12, 12, 0, 0, tzinfo=UTC)
    assert other.other_dates[0].found_at is None  # missing stays missing: never filled in


def test_normalization_keeps_found_at_and_sets_no_freshness() -> None:
    """Never the answer's received_at, the time of the normalization or the cache: the
    instant written in the record, as an aware UTC datetime; the class is the service's."""
    estimate = norm(result(rec(14, found_at="2026-12-06T16:18:27+01:00"), rec(15)))
    assert estimate.selected is not None
    assert estimate.selected.found_at == FOUND
    assert estimate.selected.found_at.utcoffset() == timedelta(0)
    assert estimate.selected.found_at != NOW
    assert all(d.freshness is None for d in (estimate.selected, *estimate.other_dates))


def test_actual_does_not_decide_acceptance() -> None:
    estimate = norm(result(rec(14, actual=False), rec(15, actual=None), rec(16, actual=True)))
    assert estimate.selected is not None
    assert estimate.counts.accepted_records == 3


def test_a_day_outside_the_requested_month_is_refused() -> None:
    with pytest.raises(ValueError, match="outside the requested month"):
        norm(result(rec(14)), day=date(2027, 2, 14))


# --- A. Route -------------------------------------------------------------------------


def test_a_record_of_another_origin_is_left_out() -> None:
    estimate = norm(result(rec(14, origin="GVA"), rec(15)))
    assert estimate.selected is None
    assert estimate.counts.route_mismatch_records == 1 and estimate.counts.accepted_records == 1


def test_a_record_of_another_destination_is_left_out() -> None:
    estimate = norm(result(rec(14, destination="CDG"), rec(15)))
    assert estimate.selected is None  # a city (PAR) and its airport (CDG) are not equal
    assert estimate.counts.route_mismatch_records == 1


# EAP is accepted for a requested BSL (one airport, project decision); every
# other code of Basel, Rome or a city stays a mismatch.


def test_bsl_accepts_eap_but_the_code_is_never_rewritten() -> None:
    res = result(rec(14, 59, origin="EAP", destination="VIE"), origin="BSL", destination="VIE")
    estimate = norm(res)
    assert estimate.selected == DayEstimate(date(2027, 1, 14), Decimal(59), 0, FOUND)
    assert estimate.counts.route_mismatch_records == 0
    assert estimate.counts.alias_route_records == 1 and estimate.counts.accepted_records == 1
    assert balanced(estimate.counts)
    assert res.answer.records[0].origin == "EAP"  # the code is never rewritten
    assert res.query.origin == "BSL"  # nor the request


def test_bsl_still_accepts_its_own_code_without_counting_an_alias() -> None:
    estimate = norm(
        result(rec(14, origin="BSL", destination="VIE"), origin="BSL", destination="VIE")
    )
    assert estimate.selected is not None
    assert estimate.counts.alias_route_records == 0 and estimate.counts.accepted_records == 1


def test_a_destination_eap_is_accepted_for_a_requested_bsl() -> None:
    res = result(
        rec(14, origin="VIE", destination="EAP"),
        rec(15, origin="VIE", destination="BSL"),
        rec(16, origin="VIE", destination="MLH"),
        origin="VIE",
        destination="BSL",
    )
    estimate = norm(res)
    assert estimate.selected is not None
    assert [d.depart_date.day for d in estimate.other_dates] == [15]
    assert estimate.counts.alias_route_records == 1
    assert estimate.counts.route_mismatch_records == 1  # MLH
    assert balanced(estimate.counts)


def test_mlh_is_not_accepted_for_bsl() -> None:
    estimate = norm(
        result(rec(14, origin="MLH", destination="VIE"), origin="BSL", destination="VIE")
    )
    assert estimate.selected is None and estimate.other_dates == ()
    assert estimate.counts.route_mismatch_records == 1
    assert estimate.counts.alias_route_records == 0


@pytest.mark.parametrize("code", ["ROM", "CIA"])
def test_fco_accepts_neither_rome_city_nor_ciampino(code: str) -> None:
    estimate = norm(
        result(rec(14, origin="GVA", destination=code), origin="GVA", destination="FCO")
    )
    assert estimate.selected is None and estimate.other_dates == ()
    assert estimate.counts.route_mismatch_records == 1
    assert estimate.counts.alias_route_records == 0


def test_the_alias_works_only_for_a_requested_bsl() -> None:
    # Directed: a requested EAP does not accept BSL; EAP does not stand for another code.
    cases = [
        result(rec(14, origin="BSL", destination="VIE"), origin="EAP", destination="VIE"),
        result(rec(14, origin="EAP", destination="PAR")),  # requested ZRH
        result(rec(14, origin="ZRH", destination="EAP")),  # requested PAR
        result(rec(14, origin="EAP", destination="VIE"), origin="MLH", destination="VIE"),
    ]
    for res in cases:
        estimate = norm(res)
        assert estimate.selected is None and estimate.counts.route_mismatch_records == 1


def test_the_expected_route_comes_from_the_request() -> None:
    # Every record agrees on one route, but it is not the requested one: all left out.
    res = result(rec(14, origin="EAP"), rec(15, origin="EAP"), origin="ZRH")
    estimate = norm(res)
    assert estimate.counts.route_mismatch_records == 2 and estimate.counts.accepted_records == 0
    res = result(rec(14, origin="MLH"), rec(15, origin="MLH"), origin="BSL")
    estimate = norm(res)
    assert estimate.counts.route_mismatch_records == 2 and estimate.counts.accepted_records == 0


def test_an_alias_needs_the_other_side_to_match_too() -> None:
    res = result(rec(14, origin="EAP", destination="MUC"), origin="BSL", destination="VIE")
    estimate = norm(res)
    assert estimate.selected is None and estimate.counts.route_mismatch_records == 1
    assert estimate.counts.alias_route_records == 0


@pytest.mark.parametrize("code", ["eap", "Eap", " EAP", "EAP ", "E AP", "", None, "EAPX"])
def test_a_code_not_written_exactly_is_no_alias(code: Any) -> None:
    res = result(rec(14, origin=code, destination="VIE"), origin="BSL", destination="VIE")
    estimate = norm(res)
    assert estimate.selected is None and estimate.counts.route_mismatch_records == 1
    assert estimate.counts.alias_route_records == 0


def test_bsl_and_eap_on_one_date_give_no_price() -> None:
    res = result(
        rec(14, 59, origin="BSL", destination="VIE"),
        rec(14, 61, origin="EAP", destination="VIE"),
        rec(15, 70, origin="EAP", destination="VIE"),
        origin="BSL",
        destination="VIE",
    )
    estimate = norm(res)
    assert estimate.selected is None  # ambiguous date: neither figure
    assert [(d.depart_date.day, d.amount) for d in estimate.other_dates] == [(15, Decimal(70))]
    assert estimate.counts.duplicate_date_records == 2
    assert estimate.counts.alias_route_records == 2 and estimate.counts.accepted_records == 1
    assert balanced(estimate.counts)


def test_eap_without_gate_is_missing_gate_not_an_alias() -> None:
    res = result(rec(14, origin="EAP", destination="VIE", gate=""), origin="BSL", destination="VIE")
    estimate = norm(res)
    assert estimate.selected is None
    assert estimate.counts.missing_gate_records == 1
    assert estimate.counts.alias_route_records == 0 and estimate.counts.route_mismatch_records == 0


def test_eap_records_still_go_through_month_cabin_and_window() -> None:
    res = result(
        rec(14, origin="EAP", destination="VIE"),
        rec(15, origin="EAP", destination="VIE", trip_class=1),
        rec(16, origin="EAP", destination="VIE", depart_date="2027-02-16"),
        origin="BSL",
        destination="VIE",
    )
    estimate = norm(res, today=date(2027, 1, 15))  # day 14 of another record: in the past
    counts = estimate.counts
    assert counts.unsupported_trip_class_records == 1 and counts.out_of_month_records == 1
    assert counts.alias_route_records == 3
    assert balanced(counts)
    late = norm(
        result(
            rec(10, origin="EAP", destination="VIE"),
            rec(14, origin="EAP", destination="VIE"),
            origin="BSL",
            destination="VIE",
        ),
        today=date(2027, 1, 12),
    )
    assert late.counts.outside_date_window_records == 1 and late.counts.accepted_records == 1
    assert balanced(late.counts)


@pytest.mark.parametrize("codes", [{"origin": None}, {"destination": None}, {"origin": "zrh"}])
def test_missing_or_differently_written_codes_are_mismatches(codes: dict[str, Any]) -> None:
    estimate = norm(result(rec(14, **codes)))
    assert estimate.selected is None and estimate.counts.route_mismatch_records == 1


# --- D. Unsupported modes -------------------------------------------------------------


def test_business_gets_no_figures() -> None:
    estimate = norm(result(rec(14), rec(15)), cabin="business")
    assert estimate.unsupported_reason == "unsupported_cabin"
    assert estimate.selected is None and estimate.other_dates == ()
    assert estimate.counts == EstimateCounts(0, 0, 0, 0, 0, 0, 0, 0, 0, 0)


def test_round_trip_gets_no_figures() -> None:
    estimate = norm(result(rec(14), rec(15)), one_way=False)
    assert estimate.unsupported_reason == "unsupported_trip_type"
    assert estimate.selected is None and estimate.other_dates == ()


def test_business_round_trip_reports_the_cabin_first() -> None:
    assert norm(result(rec(14)), cabin="business", one_way=False).unsupported_reason == (
        "unsupported_cabin"
    )


@pytest.mark.parametrize(("cabin", "one_way"), [("first", True), ("economy", 1), ("ECONOMY", True)])
def test_unknown_mode_values_are_refused(cabin: Any, one_way: Any) -> None:
    with pytest.raises(ValueError):
        norm(result(rec(14)), cabin=cabin, one_way=one_way)


def test_a_round_trip_request_is_never_normalized_as_one_way() -> None:
    res = result(rec(14))
    res = dataclasses.replace(res, query=dataclasses.replace(res.query, one_way=False))
    with pytest.raises(ValueError, match="not one-way"):
        norm(res)


# --- E. Amount ------------------------------------------------------------------------


def test_amount_is_the_decimal_as_sent_in_chf() -> None:
    estimate = norm(result(rec(14, 72.5)))
    assert estimate.selected is not None
    assert estimate.selected.amount == Decimal("72.5") and isinstance(
        estimate.selected.amount, Decimal
    )
    assert estimate.currency == "CHF" and estimate.price_kind == "cached_estimate"


def test_amount_does_not_depend_on_passengers() -> None:
    """The function has no passenger input at all: nothing can multiply the amount."""
    import inspect

    params = inspect.signature(normalize_month_matrix).parameters
    assert not any("passeng" in name or "adult" in name for name in params)
    assert norm(result(rec(14, 59))).selected == DayEstimate(DAY, Decimal(59), 0, FOUND)


# --- Duplicates -----------------------------------------------------------------------


def test_one_record_per_date_is_accepted() -> None:
    estimate = norm(result(rec(14), rec(15)))
    assert estimate.counts.duplicate_date_records == 0 and estimate.counts.accepted_records == 2


def test_two_records_of_one_date_are_both_left_out() -> None:
    estimate = norm(result(rec(14, 50), rec(14, 70), rec(15)))
    assert estimate.selected is None  # neither 50 nor 70, nor an average
    assert [d.depart_date.day for d in estimate.other_dates] == [15]
    assert estimate.counts.duplicate_date_records == 2


def test_three_records_of_another_date_are_all_counted() -> None:
    estimate = norm(result(rec(14), rec(20, 1), rec(20, 2), rec(20, 3)))
    assert estimate.selected is not None and estimate.other_dates == ()
    assert estimate.counts.duplicate_date_records == 3


def test_duplicates_are_counted_after_the_route_check() -> None:
    estimate = norm(result(rec(14, 50), rec(14, 70, origin="GVA"), rec(14, 80, destination="ORY")))
    assert estimate.selected is not None and estimate.selected.amount == Decimal(50)
    assert estimate.counts.duplicate_date_records == 0
    assert estimate.counts.route_mismatch_records == 2


def test_another_route_creates_no_false_duplicate() -> None:
    # MLH is not an approved code of BSL: another route, so no duplicate.
    res = result(
        rec(14, origin="MLH", destination="VIE"),
        rec(14, origin="BSL", destination="VIE"),
        origin="BSL",
        destination="VIE",
    )
    estimate = norm(res)
    assert estimate.selected is not None
    assert estimate.counts.duplicate_date_records == 0
    assert estimate.counts.route_mismatch_records == 1


def test_duplicates_after_the_route_check_still_count_on_the_route() -> None:
    estimate = norm(result(rec(14, 50), rec(14, 70), rec(14, 80, origin="GVA")))
    assert estimate.selected is None
    assert estimate.counts.duplicate_date_records == 2
    assert estimate.counts.route_mismatch_records == 1


# --- Requested month ------------------------------------------------------------------


def other_month(day: str, value: Any = 60, **changes: Any) -> dict[str, Any]:
    return {**rec(1, value, **changes), "depart_date": day}


def test_a_record_of_the_previous_month_is_left_out() -> None:
    estimate = norm(result(rec(14), other_month("2026-12-31")))
    assert estimate.other_dates == ()
    assert estimate.counts.out_of_month_records == 1 and estimate.counts.accepted_records == 1


def test_a_record_of_the_next_month_is_left_out() -> None:
    estimate = norm(result(rec(14), other_month("2027-02-01")))
    assert estimate.other_dates == ()
    assert estimate.counts.out_of_month_records == 1


def test_the_same_day_of_another_year_is_out_of_month() -> None:
    estimate = norm(result(other_month("2028-01-14", 10)))
    assert estimate.selected is None and estimate.counts.out_of_month_records == 1


def test_out_of_month_records_never_reach_other_dates() -> None:
    estimate = norm(result(other_month("2026-12-20"), rec(20), other_month("2027-02-20")))
    assert [d.depart_date for d in estimate.other_dates] == [date(2027, 1, 20)]


def test_out_of_month_records_make_no_false_duplicate() -> None:
    # Two records of 14 February and one of 14 January: no date of the month is ambiguous.
    estimate = norm(result(rec(14, 59), other_month("2027-02-14"), other_month("2027-02-14")))
    assert estimate.selected == DayEstimate(DAY, Decimal(59), 0, FOUND)
    assert estimate.counts.duplicate_date_records == 0
    assert estimate.counts.out_of_month_records == 2


def test_the_month_comes_from_the_request() -> None:
    # Every record agrees on February, but January was requested: all left out.
    estimate = norm(result(other_month("2027-02-03"), other_month("2027-02-04")))
    assert estimate.selected is None and estimate.other_dates == ()
    assert estimate.counts.out_of_month_records == 2 and estimate.counts.accepted_records == 0


def test_the_route_is_checked_before_the_month() -> None:
    estimate = norm(result(other_month("2027-02-03", origin="GVA")))
    assert estimate.counts.route_mismatch_records == 1
    assert estimate.counts.out_of_month_records == 0


@pytest.mark.parametrize("extra", [0, 1, 3])
def test_out_of_month_count_is_exact(extra: int) -> None:
    records = [rec(14)] + [other_month(f"2027-02-{n + 1:02d}") for n in range(extra)]
    counts = norm(result(*records)).counts
    assert counts.out_of_month_records == extra and balanced(counts)


def test_counts_balance_with_every_reason_at_once() -> None:
    res = result(
        rec(14, 59),  # accepted (chosen day)
        rec(16),  # accepted
        rec(15),  # duplicate
        rec(15),  # duplicate
        rec(17, value="bad"),  # rejected
        "x",  # rejected
        rec(18, origin="EAP"),  # route mismatch
        other_month("2027-02-02"),  # out of month
        other_month("2026-12-30"),  # out of month
        other_month("2027-02-15", origin="EAP"),  # route mismatch (checked first)
    )
    estimate = norm(res)
    assert estimate.counts == EstimateCounts(
        received_records=10,
        rejected_records=2,
        missing_gate_records=0,
        route_mismatch_records=2,
        alias_route_records=0,
        out_of_month_records=2,
        unsupported_trip_class_records=0,
        outside_date_window_records=0,
        duplicate_date_records=2,
        accepted_records=2,
    )
    assert balanced(estimate.counts)
    assert estimate.selected == DayEstimate(DAY, Decimal(59), 0, FOUND)
    assert [d.depart_date.day for d in estimate.other_dates] == [16]


def test_the_chosen_day_must_still_be_in_the_requested_month() -> None:
    with pytest.raises(ValueError, match="outside the requested month"):
        norm(result(other_month("2027-02-14")), day=date(2027, 2, 14))


# --- Cabin of the record (trip_class) -------------------------------


def test_trip_class_0_is_accepted() -> None:
    estimate = norm(result(rec(14, trip_class=0)))
    assert estimate.selected is not None
    assert estimate.counts.unsupported_trip_class_records == 0


@pytest.mark.parametrize("trip_class", [1, 2])
def test_business_and_first_records_are_left_out(trip_class: int) -> None:
    estimate = norm(result(rec(14, trip_class=trip_class), rec(15)))
    assert estimate.selected is None
    assert [d.depart_date.day for d in estimate.other_dates] == [15]
    assert estimate.counts.unsupported_trip_class_records == 1


@pytest.mark.parametrize("trip_class", [3, -1, 99])
def test_undocumented_trip_class_values_are_left_out(trip_class: int) -> None:
    estimate = norm(result(rec(14, trip_class=trip_class)))
    assert estimate.selected is None and estimate.counts.unsupported_trip_class_records == 1


def test_a_missing_trip_class_is_left_out() -> None:
    sent = {key: value for key, value in rec(14).items() if key != "trip_class"}
    estimate = norm(result(sent))
    assert estimate.selected is None
    assert estimate.counts.unsupported_trip_class_records == 1


def test_a_null_trip_class_is_left_out() -> None:
    estimate = norm(result(rec(14, trip_class=None)))
    assert estimate.selected is None
    assert estimate.counts.unsupported_trip_class_records == 1


@pytest.mark.parametrize("trip_class", ["0", 0.0, False, [0]])
def test_a_trip_class_of_the_wrong_type_never_reaches_an_estimate(trip_class: object) -> None:
    """Such a record is unreadable already: counted as rejected, not as an
    unsupported cabin, and never accepted."""
    estimate = norm(result(rec(14, trip_class=trip_class), rec(15)))
    assert estimate.selected is None
    assert estimate.counts.rejected_records == 1
    assert estimate.counts.unsupported_trip_class_records == 0
    assert balanced(estimate.counts)


def test_a_business_record_makes_no_false_duplicate() -> None:
    estimate = norm(result(rec(14, 59), rec(14, 300, trip_class=1), rec(14, 900, trip_class=2)))
    assert estimate.selected == DayEstimate(DAY, Decimal(59), 0, FOUND)
    assert estimate.counts.duplicate_date_records == 0
    assert estimate.counts.unsupported_trip_class_records == 2


def test_two_economy_records_of_a_date_are_still_duplicates() -> None:
    estimate = norm(result(rec(14, 50), rec(14, 70), rec(14, 300, trip_class=1)))
    assert estimate.selected is None
    assert estimate.counts.duplicate_date_records == 2
    assert estimate.counts.unsupported_trip_class_records == 1


def test_route_and_month_are_checked_before_the_cabin() -> None:
    estimate = norm(
        result(rec(14, trip_class=1, origin="GVA"), other_month("2027-02-03", trip_class=1))
    )
    assert estimate.counts.route_mismatch_records == 1
    assert estimate.counts.out_of_month_records == 1
    assert estimate.counts.unsupported_trip_class_records == 0


@pytest.mark.parametrize("bad", [0, 1, 4])
def test_unsupported_trip_class_count_is_exact(bad: int) -> None:
    records = [rec(14)] + [rec(n + 1, trip_class=1 + n % 2) for n in range(bad) if n + 1 != 14]
    counts = norm(result(*records)).counts
    assert counts.unsupported_trip_class_records == len(records) - 1
    assert balanced(counts)


def test_counts_balance_with_the_cabin_among_every_reason() -> None:
    res = result(
        rec(14, 59),  # accepted (chosen day)
        rec(16),  # accepted
        rec(15),  # duplicate
        rec(15),  # duplicate
        rec(15, trip_class=1),  # unsupported cabin (no third duplicate)
        rec(20, trip_class=2),  # unsupported cabin
        rec(21, trip_class=None),  # unsupported cabin
        rec(17, value="bad"),  # rejected
        rec(18, origin="EAP", trip_class=1),  # route mismatch (checked first)
        other_month("2027-02-02", trip_class=2),  # out of month (checked first)
    )
    estimate = norm(res)
    assert estimate.counts == EstimateCounts(
        received_records=10,
        rejected_records=1,
        missing_gate_records=0,
        route_mismatch_records=1,
        alias_route_records=0,
        out_of_month_records=1,
        unsupported_trip_class_records=3,
        outside_date_window_records=0,
        duplicate_date_records=2,
        accepted_records=2,
    )
    assert balanced(estimate.counts)
    assert estimate.selected == DayEstimate(DAY, Decimal(59), 0, FOUND)
    assert [d.depart_date.day for d in estimate.other_dates] == [16]


@pytest.mark.parametrize("value", [0, -5, 10000.01, 10**9])
def test_an_out_of_range_value_never_becomes_an_estimate(value: object) -> None:
    estimate = norm(result(rec(14, value), rec(15, value), rec(16, 61)))
    assert estimate.selected is None
    assert [(d.depart_date.day, d.amount) for d in estimate.other_dates] == [(16, Decimal(61))]
    assert estimate.counts.rejected_records == 2 and estimate.counts.accepted_records == 1
    assert balanced(estimate.counts)


def test_the_bounds_of_the_value_reach_the_estimate() -> None:
    estimate = norm(result(rec(14, 10000), rec(15, 0.01), rec(16, 10000.01)))
    assert estimate.selected == DayEstimate(DAY, Decimal(10000), 0, FOUND)
    assert [d.amount for d in estimate.other_dates] == [Decimal("0.01")]
    assert estimate.counts.rejected_records == 1


def test_counts_balance_with_out_of_range_values_among_every_reason() -> None:
    res = result(
        rec(14, 59),  # accepted (chosen day)
        rec(16, 9999.99),  # accepted
        rec(14, 0),  # rejected: no false duplicate of the chosen day
        rec(15, -1),  # rejected
        rec(15, 10000.01),  # rejected
        rec(17, "bad"),  # rejected (type)
        rec(18, 20000, origin="EAP"),  # rejected: the value is checked first
        rec(19, trip_class=1),  # unsupported cabin
        rec(20, origin="EAP"),  # route mismatch
        rec(21),  # duplicate
        rec(21),  # duplicate
        other_month("2027-02-02"),  # out of month
    )
    estimate = norm(res)
    assert estimate.counts == EstimateCounts(
        received_records=12,
        rejected_records=5,
        missing_gate_records=0,
        route_mismatch_records=1,
        alias_route_records=0,
        out_of_month_records=1,
        unsupported_trip_class_records=1,
        outside_date_window_records=0,
        duplicate_date_records=2,
        accepted_records=2,
    )
    assert balanced(estimate.counts)
    assert estimate.selected == DayEstimate(DAY, Decimal(59), 0, FOUND)
    assert [d.amount for d in estimate.other_dates] == [Decimal("9999.99")]


def test_trip_class_stays_out_of_the_normalized_result() -> None:
    estimate = norm(result(rec(14), rec(15, trip_class=1)))
    for cls in (FlightEstimate, DayEstimate):
        assert "trip_class" not in {f.name for f in dataclasses.fields(cls)}
    days = repr((estimate.selected, estimate.other_dates))
    assert "trip_class" not in days


def test_service_shows_no_estimate_from_a_business_record() -> None:
    payload = {"success": True, "data": [rec(14, 999, trip_class=1)], "currency": "chf"}
    estimate = estimate_with(recorder(payload)[0])
    assert estimate.selected is None and estimate.other_dates == ()
    assert estimate.counts.unsupported_trip_class_records == 1


# --- Gate ---------------------------------------


def no_gate(day: int, value: Any = 60, **changes: Any) -> dict[str, Any]:
    """A record without the ``gate`` field at all."""
    record = rec(day, value, **changes)
    del record["gate"]
    return record


BLANK_GATES = ["", " ", "   ", "\t", "\n", " \t\r\n ", "\u00a0", "\u3000"]


def test_a_record_without_the_gate_field_is_left_out() -> None:
    estimate = norm(result(no_gate(14, 59)))
    assert estimate.selected is None and estimate.other_dates == ()
    assert estimate.counts.missing_gate_records == 1 and estimate.counts.accepted_records == 0


def test_a_null_gate_is_left_out() -> None:
    estimate = norm(result(rec(14, 59, gate=None)))
    assert estimate.selected is None and estimate.other_dates == ()
    assert estimate.counts.missing_gate_records == 1


@pytest.mark.parametrize("gate", BLANK_GATES)
def test_an_empty_or_blank_gate_is_left_out(gate: str) -> None:
    estimate = norm(result(rec(14, 59, gate=gate), rec(15, 40, gate=gate)))
    assert estimate.selected is None and estimate.other_dates == ()
    assert estimate.counts.missing_gate_records == 2 and estimate.counts.accepted_records == 0


NON_EMPTY_GATES = [
    "Example Agency",
    "x",
    " Padded Agency ",
    "0",
    "-",
    "null",
    "None",
    "\ufeffExample Agency",  # visible text after a BOM
    "Agency\u200b",  # visible text before a zero width space
    "\u200bx\u200b",
]


@pytest.mark.parametrize("gate", NON_EMPTY_GATES)
def test_a_non_empty_gate_passes_the_gate_check(gate: str) -> None:
    estimate = norm(result(rec(14, 59, gate=gate)))
    assert estimate.selected == DayEstimate(DAY, Decimal(59), 0, FOUND)
    assert estimate.counts.missing_gate_records == 0


# Invisible format characters (normalize.INVISIBLE_FORMAT_CHARS), alone or
# mixed with whitespace, leave nothing visible.
INVISIBLE_GATES = [
    "\u200b",
    "\ufeff",
    "\u200c",
    "\u200d",
    "\u2060",
    "\u200b\ufeff",
    " \u200b ",
    "\t\ufeff\n",
    "\u00a0\u200b\u3000",
    " \u200c\u200d\u2060 \r\n",
]


@pytest.mark.parametrize("gate", INVISIBLE_GATES)
def test_a_gate_of_only_invisible_or_blank_characters_is_left_out(gate: str) -> None:
    estimate = norm(result(rec(14, 59, gate=gate), rec(15, 40, gate=gate), rec(16, 70)))
    assert estimate.selected is None
    assert [d.depart_date.day for d in estimate.other_dates] == [16]
    assert estimate.counts.missing_gate_records == 2 and balanced(estimate.counts)


def test_the_invisible_characters_are_an_explicit_closed_list() -> None:
    assert frozenset("\u200b\u200c\u200d\u2060\ufeff") == normalize_module.INVISIBLE_FORMAT_CHARS


@pytest.mark.parametrize("gate", NON_EMPTY_GATES + INVISIBLE_GATES)
def test_the_gate_check_never_changes_the_value(gate: str) -> None:
    res = result(rec(14, gate=gate))
    before = copy.deepcopy(res)
    norm(res)
    assert res == before and res.answer.records[0].gate == gate


def test_has_gate_checks_presence_only() -> None:
    records = result(
        rec(14, gate="Example Agency"), rec(15, gate=" "), rec(16, gate=None), no_gate(17)
    ).answer.records
    assert [normalize_module.has_gate(r) for r in records] == [True, False, False, False]


def test_a_gate_of_another_type_is_unreadable_not_a_missing_gate() -> None:
    estimate = norm(result(rec(14, gate=5), rec(15)))  # the parser's rule
    assert estimate.counts.rejected_records == 1 and estimate.counts.missing_gate_records == 0


def test_a_record_without_gate_never_sets_the_chosen_day_estimate() -> None:
    # A cheaper record without a gate on the chosen day: not taken, and no false duplicate.
    estimate = norm(result(rec(14, 10, gate=""), no_gate(14, 5), rec(14, 59)))
    assert estimate.selected == DayEstimate(DAY, Decimal(59), 0, FOUND)
    assert estimate.counts.duplicate_date_records == 0
    assert estimate.counts.missing_gate_records == 2


def test_records_without_gate_never_reach_other_dates() -> None:
    estimate = norm(
        result(rec(14, 59), rec(15, 1, gate=""), no_gate(16, 2), rec(17, 3, gate=None), rec(18))
    )
    assert [d.depart_date.day for d in estimate.other_dates] == [18]
    assert all(d.amount != Decimal(1) for d in estimate.other_dates)
    assert estimate.counts.missing_gate_records == 3


def test_a_record_without_gate_makes_no_false_duplicate_on_another_day() -> None:
    estimate = norm(result(rec(14), rec(15, 40), rec(15, 30, gate="")))
    assert estimate.other_dates == (DayEstimate(date(2027, 1, 15), Decimal(40), 0, FOUND),)
    assert estimate.counts.duplicate_date_records == 0


def test_when_every_record_lacks_a_gate_there_is_no_estimate_and_no_error() -> None:
    estimate = norm(result(rec(14, gate=""), no_gate(15), rec(16, gate=None), rec(17, gate=" ")))
    assert estimate.selected is None and estimate.other_dates == ()
    assert estimate.unsupported_reason is None and estimate.price_kind == "cached_estimate"
    assert estimate.counts.missing_gate_records == 4 and balanced(estimate.counts)


def test_the_gate_is_checked_before_route_month_cabin_window_and_duplicates() -> None:
    res = result(
        rec(14, gate="", origin="EAP"),  # missing gate (would be route mismatch)
        no_gate(15, trip_class=1),  # missing gate (would be another cabin)
        other_month("2027-02-02", gate=""),  # missing gate (would be out of month)
        rec(14, 59),  # accepted (chosen day)
        rec(16, gate="\t"),  # missing gate
    )
    estimate = norm(res)
    assert estimate.counts == EstimateCounts(
        received_records=5,
        rejected_records=0,
        missing_gate_records=4,
        route_mismatch_records=0,
        alias_route_records=0,
        out_of_month_records=0,
        unsupported_trip_class_records=0,
        outside_date_window_records=0,
        duplicate_date_records=0,
        accepted_records=1,
    )
    assert balanced(estimate.counts)


def test_counts_balance_with_missing_gates_among_every_reason() -> None:
    res = result(
        rec(14, 59),  # accepted
        rec(15),  # duplicate
        rec(15),  # duplicate
        rec(15, gate=""),  # missing gate (does not add a third duplicate)
        rec(16, value="bad"),  # rejected
        rec(17, origin="EAP"),  # route mismatch
        rec(18, trip_class=1),  # another cabin
        no_gate(19),  # missing gate
    )
    counts = norm(res).counts
    assert counts.missing_gate_records == 2 and counts.duplicate_date_records == 2
    assert counts.accepted_records == 1 and balanced(counts)


def test_unsupported_modes_still_examine_no_record_and_count_no_missing_gate() -> None:
    estimate = norm(result(rec(14, gate=""), no_gate(15)), cabin="business")
    assert estimate.counts == EstimateCounts(0, 0, 0, 0, 0, 0, 0, 0, 0, 0)


# --- DTO content and counts -----------------------------------------------------------


def _names(cls: type) -> set[str]:
    return {f.name for f in dataclasses.fields(cls)}


def test_the_normalized_dto_holds_no_provider_details() -> None:
    forbidden = {"gate", "found_at", "actual", "trip_class", "token", "url", "market", "records"}
    for cls in (FlightEstimate, EstimateCounts):
        assert not _names(cls) & forbidden
    # A day carries found_at (for the freshness check) and nothing else of
    # the provider's record.
    assert _names(DayEstimate) == {
        "depart_date",
        "amount",
        "number_of_changes",
        "found_at",
        "freshness",
    }
    estimate = norm(result(rec(14, gate="Very Special Gate", actual=False), rec(15)))
    text = repr(estimate)
    assert "Very Special Gate" not in text and "Example Agency" not in text
    days = repr((estimate.selected, estimate.other_dates))
    assert "actual" not in days and "trip_class" not in days


def test_rejected_and_route_mismatch_are_separate() -> None:
    estimate = norm(result(rec(14), rec(15, value="bad"), rec(16, origin="GVA")))
    assert estimate.counts.rejected_records == 1
    assert estimate.counts.route_mismatch_records == 1
    assert estimate.counts.accepted_records == 1


def test_counts_are_consistent() -> None:
    res = result(
        rec(14), rec(15), rec(15), rec(16, value="bad"), "x", rec(17, origin="EAP"), rec(18)
    )
    counts = norm(res).counts
    assert counts == EstimateCounts(
        received_records=7,
        rejected_records=2,
        missing_gate_records=0,
        route_mismatch_records=1,
        alias_route_records=0,
        out_of_month_records=0,
        unsupported_trip_class_records=0,
        outside_date_window_records=0,
        duplicate_date_records=2,
        accepted_records=2,
    )
    assert balanced(counts)


def test_input_dtos_are_not_changed() -> None:
    res = result(rec(14), rec(14), rec(15, origin="EAP"), rec(16))
    before = copy.deepcopy(res)
    norm(res)
    norm(res, cabin="business")
    assert res == before


def test_normalization_is_pure() -> None:
    """No HTTP, settings, environment, logging or client module (static imports)."""
    tree = ast.parse(Path(normalize_module.__file__).read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    for name in ("httpx", "logging", "os", "app.core.config", "app.modules.flights.client"):
        assert name not in imported


def test_the_result_type_is_still_importable_from_the_client() -> None:
    assert ClientResult is MonthMatrixResult


# --- FlightsService.estimate ----------------------------------------------------------


def service_with(handler: Any, policy: str = FLIGHT_AMOUNTS_T1T2_V1) -> FlightsService:
    # Amounts kept ("t1t2-v1") unless a test asks for another FLIGHT_AMOUNTS_POLICY.
    settings = load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_api_token=TOKEN,
        travelpayouts_market="ch",
        flight_amounts_policy=policy,
    )
    service = FlightsService.from_settings(
        settings, transport=httpx.MockTransport(handler), budget=FakeFlightsBudget()
    )
    assert service is not None
    return service


def estimate_with(handler: Any, policy: str = FLIGHT_AMOUNTS_T1T2_V1, **kw: Any) -> FlightEstimate:
    args: dict[str, Any] = {
        "origin": "ZRH",
        "destination": "PAR",
        "selected_date": DAY,
        "cabin": "economy",
        "one_way": True,
        "today": TODAY,
        "now": SERVICE_NOW,
        **kw,
    }

    async def main() -> FlightEstimate:
        async with service_with(handler, policy) as service:
            return await service.estimate(**args)

    return asyncio.run(main())


def recorder(payload: object) -> tuple[Any, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=payload)

    return handler, seen


def test_service_sends_one_request_for_the_month_and_normalizes() -> None:
    handler, seen = recorder({"success": True, "data": [rec(14, 59), rec(15)], "currency": "chf"})
    estimate = estimate_with(handler)
    assert len(seen) == 1
    params = seen[0].url.params
    assert params["origin"] == "ZRH" and params["destination"] == "PAR"
    assert params["month"] == "2027-01-01" and params["one_way"] == "true"
    assert params["currency"] == "chf" and params["market"] == "ch" and params["limit"] == "31"
    assert "trip_duration" not in params
    assert estimate.selected == DayEstimate(DAY, Decimal(59), 0, FOUND, "t1")
    assert [d.depart_date.day for d in estimate.other_dates] == [15]


@pytest.mark.parametrize(
    ("kw", "reason"),
    [({"cabin": "business"}, "unsupported_cabin"), ({"one_way": False}, "unsupported_trip_type")],
)
def test_service_answers_unsupported_modes_without_a_request(
    kw: dict[str, Any], reason: str
) -> None:
    handler, seen = recorder({"success": True, "data": [rec(14)], "currency": "chf"})
    estimate = estimate_with(handler, **kw)
    assert seen == []
    assert estimate.unsupported_reason == reason
    assert estimate.selected is None and estimate.other_dates == ()


def test_service_refuses_invalid_codes_before_any_request() -> None:
    handler, seen = recorder({"success": True, "data": [], "currency": "chf"})
    with pytest.raises(MonthMatrixQueryError):
        estimate_with(handler, origin="zrh")
    assert seen == []


def test_service_route_check_uses_the_request_codes() -> None:
    handler, _ = recorder(
        {"success": True, "data": [rec(14, origin="MLH", destination="VIE")], "currency": "chf"}
    )
    estimate = estimate_with(handler, origin="BSL", destination="VIE")
    assert estimate.selected is None and estimate.counts.route_mismatch_records == 1


def test_service_sends_bsl_and_accepts_an_eap_answer() -> None:
    handler, requests = recorder(
        {"success": True, "data": [rec(14, origin="EAP", destination="VIE")], "currency": "chf"}
    )
    estimate = estimate_with(handler, origin="BSL", destination="VIE")
    assert estimate.selected is not None and estimate.counts.alias_route_records == 1
    (request,) = requests
    assert request.url.params["origin"] == "BSL"  # the request keeps the chosen code
    assert "EAP" not in str(request.url)


def test_service_keeps_provider_errors() -> None:
    with pytest.raises(ProviderUnavailable):
        estimate_with(lambda request: httpx.Response(503))
    bad = {"success": True, "data": [rec(14, value="bad")], "currency": "chf"}
    with pytest.raises(ProviderBadResponse) as caught:
        estimate_with(recorder(bad)[0])
    assert caught.value.reason == "all_records_rejected"


def test_service_empty_answer_is_no_estimate_not_an_error() -> None:
    estimate = estimate_with(recorder({"success": True, "data": [], "currency": "chf"})[0])
    assert estimate.selected is None and estimate.other_dates == ()
    assert estimate.unsupported_reason is None
    assert estimate.counts == EstimateCounts(0, 0, 0, 0, 0, 0, 0, 0, 0, 0)


GATE_MIX: list[dict[str, Any]] = [
    rec(14, 10, gate=""),
    rec(14, 59),
    no_gate(15, 1),
    rec(16, 2, gate=None),
    rec(17, 3, gate="  "),
    rec(18, 70),
]


def test_service_applies_the_gate_rule_like_the_pure_function() -> None:
    # The one way to an estimate (router, and any future consumer) is FlightsService.estimate;
    # it gives exactly the normalization of the same answer.
    handler, seen = recorder({"success": True, "data": GATE_MIX, "currency": "chf"})
    estimate = estimate_with(handler)
    assert len(seen) == 1
    expected = norm(result(*GATE_MIX))  # every record of GATE_MIX is T1 at SERVICE_NOW
    assert estimate == dataclasses.replace(
        expected,
        selected=dataclasses.replace(expected.selected, freshness="t1"),
        other_dates=tuple(dataclasses.replace(d, freshness="t1") for d in expected.other_dates),
    )
    assert estimate.selected == DayEstimate(DAY, Decimal(59), 0, FOUND, "t1")
    assert [d.depart_date.day for d in estimate.other_dates] == [18]
    assert estimate.counts.missing_gate_records == 4


def test_hidden_amounts_keep_the_gate_rule() -> None:
    # FLIGHT_AMOUNTS_POLICY changes only the amounts: the same records are
    # left out, the same days kept, the same counts.
    handler, seen = recorder({"success": True, "data": GATE_MIX, "currency": "chf"})
    estimate = estimate_with(handler, FLIGHT_AMOUNTS_HIDDEN)
    expected = norm(result(*GATE_MIX))
    assert len(seen) == 1
    assert estimate.selected == DayEstimate(DAY, None, 0)
    assert [(d.depart_date, d.number_of_changes) for d in estimate.other_dates] == [
        (d.depart_date, d.number_of_changes) for d in expected.other_dates
    ]
    assert all(d.amount is None for d in estimate.other_dates)
    assert estimate.counts == expected.counts
    assert estimate.counts.missing_gate_records == 4


def test_service_answer_with_only_records_without_gate_is_no_estimate_not_an_error() -> None:
    data = [rec(14, gate=""), no_gate(15), rec(16, gate=None)]
    estimate = estimate_with(recorder({"success": True, "data": data, "currency": "chf"})[0])
    assert estimate.selected is None and estimate.other_dates == ()
    assert estimate.unsupported_reason is None
    assert estimate.counts.missing_gate_records == 3


# --- An answer read from a file ---------------------------------------

# An invented record in the provider's format (fixtures/travelpayouts/README.md).
EXAMPLE_ANSWER = Path(__file__).parent / "fixtures" / "travelpayouts" / "month_matrix_example.json"


def test_a_file_record_passes_the_route_check_and_is_the_chosen_day() -> None:
    body = json.loads(EXAMPLE_ANSWER.read_text(encoding="utf-8"))
    answer = parse_month_matrix(body, currency="CHF")
    assert answer.rejected_records == 0 and len(answer.records) == 1
    record = answer.records[0]
    # The codes come from the record itself and equal the request's (exact comparison).
    assert (record.origin, record.destination) == ("GVA", "PAR")
    query = MonthMatrixQuery(
        origin="GVA",
        destination="PAR",
        month=date(2027, 1, 1),
        currency="CHF",
        one_way=True,
        limit=31,
    )
    res = MonthMatrixResult(query=query, market="ch", answer=answer, received_at=NOW)

    estimate = normalize_month_matrix(res, date(2027, 1, 6), "economy", True, today=TODAY)

    assert estimate.unsupported_reason is None
    assert estimate.selected == DayEstimate(date(2027, 1, 6), Decimal(101), 1, EXAMPLE_FOUND)
    assert estimate.selected.amount == Decimal("101")
    assert estimate.selected.number_of_changes == 1
    assert estimate.other_dates == ()
    assert estimate.counts == EstimateCounts(
        received_records=1,
        rejected_records=0,
        missing_gate_records=0,
        route_mismatch_records=0,
        alias_route_records=0,
        out_of_month_records=0,
        unsupported_trip_class_records=0,
        outside_date_window_records=0,
        duplicate_date_records=0,
        accepted_records=1,
    )


# --- Date window of the other days -------------------------------------

WINDOW_TODAY = date(2026, 12, 13)


def month_result(month: date, *records: object) -> MonthMatrixResult:
    query = MonthMatrixQuery(
        origin="ZRH",
        destination="PAR",
        month=month,
        currency="CHF",
        one_way=True,
        limit=31,
    )
    body = {"success": True, "data": list(records), "currency": "chf"}
    answer = parse_month_matrix(body, currency="CHF")
    return MonthMatrixResult(query=query, market="ch", answer=answer, received_at=NOW)


def on(day: date, value: Any = 60, **changes: Any) -> dict[str, Any]:
    return rec(1, value, depart_date=day.isoformat(), **changes)


def window_norm(selected: date, *days: date, today: date = WINDOW_TODAY) -> FlightEstimate:
    res = month_result(selected.replace(day=1), *(on(day) for day in days))
    return normalize_month_matrix(res, selected, "economy", True, today=today)


def other_days(estimate: FlightEstimate) -> list[date]:
    return [day.depart_date for day in estimate.other_dates]


@pytest.mark.parametrize(
    ("day", "kept"),
    [
        (WINDOW_TODAY - timedelta(days=1), False),  # yesterday
        (WINDOW_TODAY, True),  # today
        (WINDOW_TODAY + timedelta(days=1), True),  # tomorrow
    ],
)
def test_other_day_near_today(day: date, kept: bool) -> None:
    estimate = window_norm(date(2026, 12, 20), day)
    assert other_days(estimate) == ([day] if kept else [])
    assert estimate.counts.outside_date_window_records == (0 if kept else 1)
    assert balanced(estimate.counts)


@pytest.mark.parametrize(
    ("day", "kept"),
    [
        (WINDOW_TODAY + timedelta(days=365), True),  # 2027-12-13, the last day
        (WINDOW_TODAY + timedelta(days=366), False),  # 2027-12-14
    ],
)
def test_other_day_at_the_horizon(day: date, kept: bool) -> None:
    estimate = window_norm(date(2027, 12, 10), day)
    assert other_days(estimate) == ([day] if kept else [])
    assert estimate.counts.outside_date_window_records == (0 if kept else 1)
    assert balanced(estimate.counts)


def test_past_chosen_and_future_days_of_one_answer() -> None:
    # today 2026-12-13, chosen 2026-12-20: the 5th is past, the 13th (today) and the 25th
    # stay; the chosen day is the selected estimate, not an other day.
    estimate = window_norm(
        date(2026, 12, 20),
        date(2026, 12, 25),
        date(2026, 12, 5),
        date(2026, 12, 20),
        date(2026, 12, 13),
    )
    assert estimate.selected == DayEstimate(date(2026, 12, 20), Decimal(60), 0, FOUND)
    assert other_days(estimate) == [date(2026, 12, 13), date(2026, 12, 25)]
    assert date(2026, 12, 5) not in other_days(estimate)
    assert estimate.counts == EstimateCounts(
        received_records=4,
        rejected_records=0,
        missing_gate_records=0,
        route_mismatch_records=0,
        alias_route_records=0,
        out_of_month_records=0,
        unsupported_trip_class_records=0,
        outside_date_window_records=1,
        duplicate_date_records=0,
        accepted_records=3,
    )
    assert balanced(estimate.counts)


def test_days_beyond_the_horizon_in_the_last_month_are_left_out() -> None:
    # The horizon ends on 2027-12-13: the other days after it in that month are dropped,
    # the ones before it stay, in date order.
    estimate = window_norm(
        date(2027, 12, 10),
        date(2027, 12, 31),
        date(2027, 12, 14),
        date(2027, 12, 10),
        date(2027, 12, 13),
        date(2027, 12, 1),
        date(2027, 12, 20),
    )
    assert estimate.selected is not None
    assert estimate.selected.depart_date == date(2027, 12, 10)
    assert other_days(estimate) == [date(2027, 12, 1), date(2027, 12, 13)]
    assert estimate.counts.outside_date_window_records == 3
    assert estimate.counts.accepted_records == 3
    assert balanced(estimate.counts)


def test_mixed_answer_keeps_valid_days_sorted_and_counts_each_record_once() -> None:
    res = month_result(
        date(2026, 12, 1),
        on(date(2026, 12, 28)),
        on(date(2026, 12, 1)),  # past
        on(date(2026, 12, 14)),
        on(date(2026, 12, 2), origin="GVA"),  # another route: route_mismatch, not window
        on(date(2026, 12, 3), trip_class=1),  # business: trip_class, not window
        on(date(2026, 12, 4)),  # past
        on(date(2026, 12, 4)),  # past, same day: window, never a duplicate
        on(date(2026, 12, 16)),
        on(date(2026, 12, 16)),  # duplicate date inside the window
        on(date(2027, 1, 5)),  # another month
    )
    estimate = normalize_month_matrix(res, date(2026, 12, 20), "economy", True, today=WINDOW_TODAY)
    assert estimate.selected is None
    assert other_days(estimate) == [date(2026, 12, 14), date(2026, 12, 28)]
    assert estimate.counts == EstimateCounts(
        received_records=10,
        rejected_records=0,
        missing_gate_records=0,
        route_mismatch_records=1,
        alias_route_records=0,
        out_of_month_records=1,
        unsupported_trip_class_records=1,
        outside_date_window_records=3,
        duplicate_date_records=2,
        accepted_records=2,
    )
    assert balanced(estimate.counts)


def test_the_chosen_day_is_never_filtered_by_the_window() -> None:
    # The window of selected_date is the router's check (422); here it stays selected.
    estimate = window_norm(date(2026, 12, 10), date(2026, 12, 10), date(2026, 12, 11))
    assert estimate.selected is not None
    assert estimate.selected.depart_date == date(2026, 12, 10)
    assert other_days(estimate) == []
    assert estimate.counts.outside_date_window_records == 1


def test_today_must_be_a_date() -> None:
    res = month_result(date(2026, 12, 1), on(date(2026, 12, 20)))
    with pytest.raises(ValueError, match="today must be a date"):
        normalize_month_matrix(
            res,
            date(2026, 12, 20),
            "economy",
            True,
            today=datetime(2026, 12, 13, tzinfo=UTC),  # type: ignore[arg-type]
        )


def test_service_passes_today_to_the_window() -> None:
    payload = {
        "success": True,
        "data": [rec(1, depart_date="2026-12-05"), rec(1, depart_date="2026-12-25")],
        "currency": "chf",
    }
    estimate = estimate_with(
        recorder(payload)[0], selected_date=date(2026, 12, 20), today=WINDOW_TODAY
    )
    assert other_days(estimate) == [date(2026, 12, 25)]
    assert estimate.counts.outside_date_window_records == 1
