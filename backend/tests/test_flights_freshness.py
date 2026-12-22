"""Freshness of cached observations (T1/T2) by ``found_at``.

Part 1 — the pure ``classify_freshness`` (fixed ``now``, exact bounds, any time zone,
never raises). Part 2 — ``FlightsService.estimate`` under ``t1t2-v1`` and ``hidden`` on
``httpx.MockTransport``: only ``t1``/``t2`` observations keep an amount; ``actual`` and
the estimates cache never make one fresher. No network, no PostgreSQL.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.core.config import FLIGHT_AMOUNTS_T1T2_V1, load_settings
from app.modules.flights.freshness import T1, T2, age_hours, classify_freshness
from app.modules.flights.normalize import FlightEstimate
from app.modules.flights.schemas import parse_month_matrix
from app.modules.flights.service import FlightsService
from tests.fakes import FAKE_SECRETS, FakeFlightsBudget

UTC_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
ZURICH = ZoneInfo("Europe/Zurich")
TICK = timedelta(microseconds=1)
HOUR = timedelta(hours=1)


# --- Part 1: classify_freshness -------------------------------------------------------


def test_the_thresholds_are_24_and_72_hours() -> None:
    assert T1 == timedelta(hours=24) and T2 == timedelta(hours=72)


def test_midnight_utc_written_with_another_offset_is_unknown() -> None:
    # 01:00+01:00 is 00:00 UTC; the midnight rule applies to the instant.
    found = datetime(2026, 12, 19, 1, 0, tzinfo=timezone(timedelta(hours=1)))
    now = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)  # 10 h later: t1 if it were usable
    assert classify_freshness(found, now) == "unknown"
    assert classify_freshness(found + timedelta(microseconds=1), now) == "t1"
    parsed = parse_month_matrix(
        {
            "success": True,
            "currency": "chf",
            "data": [
                {
                    "depart_date": "2027-01-14",
                    "value": 60,
                    "found_at": "2026-12-19T01:00:00+01:00",
                    "gate": "Example Agency",
                    "trip_class": 0,
                }
            ],
        },
        currency="CHF",
    )
    assert classify_freshness(parsed.records[0].found_at, now) == "unknown"


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (timedelta(0), "t1"),  # observed exactly now
        (TICK, "t1"),
        (3 * HOUR, "t1"),
        (24 * HOUR - TICK, "t1"),
        (24 * HOUR, "t1"),  # exactly 24 h: still T1 (bound included)
        (24 * HOUR + TICK, "t2"),  # just above 24 h
        (48 * HOUR, "t2"),
        (72 * HOUR, "t2"),  # exactly 72 h: still T2 (bound included)
        (72 * HOUR + TICK, "expired"),  # just above 72 h
        (30 * 24 * HOUR, "expired"),
        (-TICK, "future"),  # one microsecond ahead of now
        (-HOUR, "future"),
    ],
)
def test_exact_bounds(age: timedelta, expected: str) -> None:
    # 12:00 UTC: neither instant is midnight UTC (that value is unknown, tested below).
    assert classify_freshness(UTC_NOW - age, UTC_NOW) == expected


@pytest.mark.parametrize("seconds", [1, 59, 3599])
def test_the_age_is_never_rounded_before_classifying(seconds: int) -> None:
    just_over = UTC_NOW - (24 * HOUR + timedelta(seconds=seconds))
    assert classify_freshness(just_over, UTC_NOW) == "t2"
    assert age_hours(just_over, UTC_NOW) == 24  # the display rounds down, the class does not


@pytest.mark.parametrize(
    "found_at",
    [
        None,  # missing
        "",  # empty
        "2026-12-12T10:00:00Z",  # text: never parsed here
        "not a time",
        1_797_000_000,  # a number is not an instant
        1_797_000_000.0,
        True,
        date(2026, 12, 12),  # a day is not an instant
        datetime(2026, 12, 12, 10, 0),  # naive: cannot be placed
        object(),
        [],
        {},
    ],
)
def test_no_usable_found_at_is_unknown(found_at: object) -> None:
    assert classify_freshness(found_at, UTC_NOW) == "unknown"


@pytest.mark.parametrize(
    "now",
    [None, "", "2026-12-12T12:00:00Z", 1_797_000_000, datetime(2026, 12, 12, 12, 0), object()],
)
def test_no_usable_now_is_unknown(now: object) -> None:
    assert classify_freshness(UTC_NOW - HOUR, now) == "unknown"


def test_a_missing_found_at_is_never_t1() -> None:
    for now in (UTC_NOW, UTC_NOW + timedelta(days=400), UTC_NOW - timedelta(days=400)):
        assert classify_freshness(None, now) == "unknown"


@pytest.mark.parametrize(
    "found_at",
    [
        datetime(2026, 12, 12, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 12, 1, 0, tzinfo=timezone(timedelta(hours=1))),  # 00:00 UTC
        datetime(2026, 12, 11, 0, 0, tzinfo=UTC),
    ],
)
def test_midnight_utc_is_unknown(found_at: datetime) -> None:
    """``…T00:00:00Z`` is not explained: not taken as the time of a search."""
    assert classify_freshness(found_at, UTC_NOW) == "unknown"


def test_one_second_after_midnight_utc_is_classified() -> None:
    assert classify_freshness(datetime(2026, 12, 12, 0, 0, 1, tzinfo=UTC), UTC_NOW) == "t1"


def test_the_same_instant_in_different_time_zones_is_one_class() -> None:
    found_utc = UTC_NOW - 24 * HOUR  # exactly on the T1 bound
    found_zurich = found_utc.astimezone(ZURICH)
    found_tokyo = found_utc.astimezone(timezone(timedelta(hours=9)))
    found_minus = found_utc.astimezone(timezone(timedelta(hours=-5, minutes=-30)))
    now_zurich = UTC_NOW.astimezone(ZURICH)
    for found in (found_utc, found_zurich, found_tokyo, found_minus):
        for now in (UTC_NOW, now_zurich):
            assert classify_freshness(found, now) == "t1"
            assert classify_freshness(found - TICK, now) == "t2"


def test_crossing_midnight_counts_hours_not_calendar_days() -> None:
    # 23:30 → 00:30 in Zurich: another calendar day, one hour of age.
    found = datetime(2026, 12, 11, 23, 30, tzinfo=ZURICH)
    now = datetime(2026, 12, 12, 0, 30, tzinfo=ZURICH)
    assert classify_freshness(found, now) == "t1"
    assert age_hours(found, now) == 1
    # Three calendar days apart in Zurich, but 49 hours: T2, not expired.
    found = datetime(2026, 12, 9, 23, 30, tzinfo=ZURICH)
    now = datetime(2026, 12, 12, 0, 30, tzinfo=ZURICH)
    assert classify_freshness(found, now) == "t2"


def test_crossing_the_end_of_a_month_and_a_year() -> None:
    found = datetime(2026, 1, 31, 22, 0, tzinfo=UTC)
    assert classify_freshness(found, datetime(2026, 2, 3, 22, 0, tzinfo=UTC)) == "t2"  # 72 h
    assert classify_freshness(found, datetime(2026, 2, 3, 22, 0, 1, tzinfo=UTC)) == "expired"
    found = datetime(2026, 12, 31, 23, 0, tzinfo=UTC)
    assert classify_freshness(found, datetime(2027, 1, 1, 22, 59, tzinfo=UTC)) == "t1"
    assert classify_freshness(found, datetime(2027, 1, 1, 23, 0, 1, tzinfo=UTC)) == "t2"


def test_a_daylight_saving_change_does_not_shift_the_age() -> None:
    # Zurich, 2026-10-25: clocks go back at 03:00 CEST → 02:00 CET (a 25-hour day).
    found = datetime(2026, 10, 25, 0, 30, tzinfo=ZURICH)  # 22:30 UTC on the 24th
    now = datetime(2026, 10, 26, 0, 30, tzinfo=ZURICH)  # 23:30 UTC on the 25th: 25 h later
    # Both share one tzinfo: Python's own subtraction would say 24 h here (wall clock).
    assert now - found == timedelta(hours=24)
    assert classify_freshness(found, now) == "t2"
    assert age_hours(found, now) == 25
    # Spring: 2026-03-29 02:00 CET → 03:00 CEST (a 23-hour day).
    found = datetime(2026, 3, 28, 12, 0, tzinfo=ZURICH)
    now = datetime(2026, 3, 29, 12, 30, tzinfo=ZURICH)  # 23 h 30 min later
    assert classify_freshness(found, now) == "t1"
    assert age_hours(found, now) == 23


@pytest.mark.parametrize(
    ("t1", "t2"),
    [
        (timedelta(hours=72), timedelta(hours=24)),  # T1 above T2
        (timedelta(hours=-1), timedelta(hours=72)),
        (24, 72),  # not timedeltas
        (None, None),
    ],
)
def test_broken_thresholds_never_show_an_amount(t1: Any, t2: Any) -> None:
    assert classify_freshness(UTC_NOW - HOUR, UTC_NOW, t1=t1, t2=t2) == "unknown"


def test_custom_thresholds_are_used_when_given() -> None:
    found = UTC_NOW - 2 * HOUR
    assert classify_freshness(found, UTC_NOW, t1=HOUR, t2=3 * HOUR) == "t2"
    assert classify_freshness(found, UTC_NOW, t1=HOUR, t2=HOUR) == "expired"


def test_age_hours_rounds_down() -> None:
    assert age_hours(UTC_NOW, UTC_NOW) == 0
    assert age_hours(UTC_NOW - (HOUR - TICK), UTC_NOW) == 0
    assert age_hours(UTC_NOW - HOUR, UTC_NOW) == 1
    assert age_hours(UTC_NOW - 72 * HOUR, UTC_NOW) == 72


# --- Part 2: FlightsService.estimate --------------------------------------------------

TODAY = date(2026, 12, 12)  # UTC_NOW in Europe/Zurich
DAY = date(2027, 1, 14)


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def rec(day: int, value: Any = 60, **changes: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "depart_date": f"2027-01-{day:02d}",
        "return_date": "",
        "value": value,
        "number_of_changes": 0,
        "found_at": iso(UTC_NOW - 3 * HOUR),
        "actual": True,
        "trip_class": 0,
        "gate": "Example Agency",
        "origin": "ZRH",
        "destination": "PAR",
    }
    record.update(changes)
    return record


class Provider:
    def __init__(self, *records: object) -> None:
        self.records: list[object] = list(records)
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return httpx.Response(200, json={"success": True, "currency": "chf", "data": self.records})


def service(provider: Provider, policy: object = FLIGHT_AMOUNTS_T1T2_V1) -> FlightsService:
    """``policy=None``: FLIGHT_AMOUNTS_POLICY not set at all (the default, ``hidden``)."""
    values: dict[str, Any] = {
        "_env_file": None,
        "app_env": "test",
        "travelpayouts_api_token": FAKE_SECRETS["travelpayouts_api_token"],
        "travelpayouts_market": "ch",
    }
    if policy is not None:
        values["flight_amounts_policy"] = policy
    settings = load_settings(**values)
    built = FlightsService.from_settings(
        settings, transport=httpx.MockTransport(provider), budget=FakeFlightsBudget()
    )
    assert built is not None
    return built


def run(svc: FlightsService, *nows: datetime | None) -> list[FlightEstimate]:
    """``estimate`` once per ``now``, on one service (so later calls hit its cache)."""

    async def main() -> list[FlightEstimate]:
        async with svc:
            return [
                await svc.estimate(
                    origin="ZRH",
                    destination="PAR",
                    selected_date=DAY,
                    cabin="economy",
                    one_way=True,
                    today=TODAY,
                    now=now,
                )
                for now in nows
            ]

    return asyncio.run(main())


def one(provider: Provider, now: datetime | None = UTC_NOW, **kw: Any) -> FlightEstimate:
    return run(service(provider, **kw), now)[0]


def by_day(estimate: FlightEstimate) -> dict[int, tuple[Any, Any, Any]]:
    days = ([estimate.selected] if estimate.selected is not None else []) + list(
        estimate.other_dates
    )
    return {d.depart_date.day: (d.amount, d.freshness, d.found_at) for d in days}


def test_a_t1_observation_keeps_its_amount_class_and_time() -> None:
    found = UTC_NOW - 3 * HOUR
    estimate = one(Provider(rec(14, 125, found_at=iso(found))))
    assert estimate.selected is not None
    assert estimate.selected.amount == Decimal(125)
    assert estimate.selected.freshness == "t1"
    assert estimate.selected.found_at == found  # exactly the instant of the answer


def test_a_t2_observation_keeps_its_amount_with_its_class() -> None:
    found = UTC_NOW - 50 * HOUR
    estimate = one(Provider(rec(14, 125, found_at=iso(found))))
    assert estimate.selected is not None
    assert (estimate.selected.amount, estimate.selected.freshness) == (Decimal(125), "t2")
    assert estimate.selected.found_at == found


@pytest.mark.parametrize(
    "found_at",
    [
        iso(UTC_NOW - 72 * HOUR - timedelta(seconds=1)),  # expired
        iso(UTC_NOW - timedelta(days=30)),  # expired
        iso(UTC_NOW + timedelta(seconds=1)),  # future
        "2026-12-12T00:00:00Z",  # midnight UTC: unknown
        None,  # missing: unknown
    ],
)
def test_an_observation_that_is_not_t1_or_t2_loses_its_amount(found_at: str | None) -> None:
    estimate = one(Provider(rec(14, 125, found_at=found_at)))
    assert estimate.selected is not None  # the day itself stays (date, changes)
    assert estimate.selected.depart_date == DAY
    assert estimate.selected.number_of_changes == 0
    assert (estimate.selected.amount, estimate.selected.freshness) == (None, None)
    assert estimate.selected.found_at is None  # nor the time of a hidden amount


def test_a_record_without_found_at_key_is_unknown_not_t1() -> None:
    record = rec(14, 125)
    del record["found_at"]
    estimate = one(Provider(record))
    assert estimate.selected is not None and estimate.selected.amount is None


def test_actual_true_never_makes_an_old_observation_fresh() -> None:
    old = iso(UTC_NOW - 100 * HOUR)
    estimate = one(Provider(rec(14, 125, found_at=old, actual=True)))
    assert estimate.selected is not None and estimate.selected.amount is None


@pytest.mark.parametrize("actual", [False, None])
def test_actual_false_or_missing_never_hides_a_fresh_observation(actual: bool | None) -> None:
    estimate = one(Provider(rec(14, 125, actual=actual)))
    assert estimate.selected is not None
    assert (estimate.selected.amount, estimate.selected.freshness) == (Decimal(125), "t1")


def test_records_of_mixed_freshness_are_judged_one_by_one() -> None:
    provider = Provider(
        rec(14, 101, found_at=iso(UTC_NOW - HOUR)),  # t1
        rec(15, 102, found_at=iso(UTC_NOW - 24 * HOUR)),  # t1 (bound)
        rec(16, 103, found_at=iso(UTC_NOW - 25 * HOUR)),  # t2
        rec(17, 104, found_at=iso(UTC_NOW - 72 * HOUR)),  # t2 (bound)
        rec(18, 105, found_at=iso(UTC_NOW - 73 * HOUR)),  # expired
        rec(19, 106, found_at=iso(UTC_NOW + HOUR)),  # future
        rec(20, 107, found_at=None),  # unknown
        rec(21, 108, found_at="2026-12-11T00:00:00Z"),  # unknown (midnight UTC)
        rec(22, 109, found_at="yesterday"),  # unreadable: the record is left out
    )
    estimate = one(provider)
    days = by_day(estimate)
    assert days[14][:2] == (Decimal(101), "t1")
    assert days[15][:2] == (Decimal(102), "t1")
    assert days[16][:2] == (Decimal(103), "t2")
    assert days[17][:2] == (Decimal(104), "t2")
    for hidden in (18, 19, 20, 21):
        assert days[hidden] == (None, None, None)
    assert 22 not in days  # malformed found_at: rejected, the others are unaffected
    assert estimate.counts.rejected_records == 1
    assert estimate.counts.accepted_records == 8


@pytest.mark.parametrize("found_at", ["2026-12-12 10:00", "2026-12-12T10:00:00", "", "12/12/2026"])
def test_a_malformed_found_at_never_breaks_the_search(found_at: str) -> None:
    """Text that is not an ISO instant with a zone
    leaves out that record only; the search and the other records go on."""
    estimate = one(Provider(rec(14, 125, found_at=found_at), rec(15, 90)))
    assert estimate.selected is None
    assert [(d.depart_date.day, d.amount, d.freshness) for d in estimate.other_dates] == [
        (15, Decimal(90), "t1")
    ]
    assert estimate.counts.rejected_records == 1


def test_all_observations_too_old_means_no_amount_at_all() -> None:
    old = iso(UTC_NOW - 5 * 24 * HOUR)
    estimate = one(Provider(rec(14, 125, found_at=old), rec(15, 90, found_at=old)))
    assert [d.depart_date.day for d in [estimate.selected, *estimate.other_dates]] == [14, 15]
    assert all(
        d.amount is None and d.freshness is None for d in [estimate.selected, *estimate.other_dates]
    )


def test_the_cache_never_makes_an_observation_younger() -> None:
    """The same cached answer, asked again 5 minutes later: the record crossed 72 h in
    between and loses its amount, although no new request was made."""
    found = UTC_NOW - (72 * HOUR - 2 * timedelta(minutes=1))  # 71 h 58 min old
    provider = Provider(rec(14, 125, found_at=iso(found)))
    first, later = run(service(provider), UTC_NOW, UTC_NOW + timedelta(minutes=5))
    assert len(provider.seen) == 1  # the second answer came from the estimates cache
    assert first.selected is not None and first.selected.freshness == "t2"
    assert later.selected is not None and later.selected.amount is None


def test_without_now_no_amount_is_kept() -> None:
    estimate = one(Provider(rec(14, 125)), now=None)
    assert estimate.selected is not None and estimate.selected.amount is None


@pytest.mark.parametrize("policy", [None, "hidden", "t1t2", "T1T2-V1", "shown", "true", 1])
def test_hidden_or_unknown_policy_hides_even_fresh_observations(policy: object) -> None:
    estimate = one(Provider(rec(14, 125), rec(15, 90, found_at=iso(UTC_NOW))), policy=policy)
    for day in [estimate.selected, *estimate.other_dates]:
        assert day is not None
        assert (day.amount, day.freshness, day.found_at) == (None, None, None)
