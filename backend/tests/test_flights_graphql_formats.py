"""Offsets, days, freshness and flight numbers of GraphQL records. Every value is made up."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest

from app.modules.flights.graphql_normalize import ObservationResult, normalize_observations
from app.modules.flights.graphql_schemas import ObservationsQuery, parse_instant
from tests.test_flights_graphql import (
    NOW_DT,
    OUT_DIRECT,
    ROUND_TRIP,
    answer,
    leg,
    price,
)

BACK_Z = [leg("LHR", "ZRH", "2027-01-24T18:00:00Z", "2027-01-24T20:40:00+01:00", "LX", 325)]
JFK = ObservationsQuery("ZRH", "AIRPORT", "JFK", "AIRPORT", date(2027, 1, 23), date(2027, 1, 30))
OUT_JFK = [leg("ZRH", "JFK", "2027-01-23T13:00:00+01:00", "2027-01-23T16:00:00-05:00")]


def seen(*records: dict[str, Any], query: ObservationsQuery = ROUND_TRIP) -> ObservationResult:
    return normalize_observations(answer(*records), query, NOW_DT)


def found_at(age: timedelta) -> int:
    return int((NOW_DT - age).timestamp())


def test_a_mix_of_offsets_is_read_and_no_time_moves() -> None:
    record = price(OUT_DIRECT, BACK_Z, return_at="2027-01-24T19:00:00+01:00")
    (observation,) = seen(record).observations
    assert observation.inbound is not None
    (out,), (back,) = observation.outbound.legs, observation.inbound.legs
    # Exactly the wall clock and the offset that were sent, for each airport.
    assert out.departure_at.isoformat() == "2027-01-23T07:05:00+01:00"
    assert back.departure_at.isoformat() == "2027-01-24T18:00:00+00:00"
    assert back.arrival_at.isoformat() == "2027-01-24T20:40:00+01:00"
    assert observation.outbound.duration_minutes == 105  # 07:05+01:00 -> 07:50Z
    assert observation.inbound.duration_minutes == 100  # 18:00Z -> 20:40+01:00


def test_one_instant_in_two_offsets_is_one_instant() -> None:
    zulu, local = parse_instant("2027-01-24T18:00:00Z"), parse_instant("2027-01-24T19:00:00+01:00")
    assert zulu == local and zulu is not None and local is not None
    assert zulu.hour == 18 and local.hour == 19  # neither is converted


# --- the days -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("departs", "arrives", "return_at"),
    [
        # Leaves London 23:30 on the requested day; +01:00 already says the next day.
        ("2027-01-24T23:30:00Z", "2027-01-25T02:10:00+01:00", "2027-01-25T00:30:00+01:00"),
        ("2027-01-24T00:10:00Z", "2027-01-24T02:50:00+01:00", "2027-01-24T01:10:00+01:00"),
        ("2027-01-24T23:59:59Z", "2027-01-25T02:30:00+01:00", "2027-01-24T23:59:59Z"),
    ],
)
def test_the_day_of_the_leg_decides_around_midnight(
    departs: str, arrives: str, return_at: str
) -> None:
    result = seen(price(OUT_DIRECT, [leg("LHR", "ZRH", departs, arrives)], return_at=return_at))
    assert result.status == "found" and result.counts.date_mismatch_records == 0


def test_an_evening_return_from_new_york_is_not_a_date_mismatch() -> None:
    back = [leg("JFK", "ZRH", "2027-01-30T19:00:00-05:00", "2027-01-31T08:45:00+01:00")]
    record = price(
        OUT_JFK, back, return_at="2027-01-31T01:00:00+01:00", destination_airport_iata="JFK"
    )
    assert seen(record, query=JFK).status == "found"


@pytest.mark.parametrize(
    ("departs", "arrives", "return_at"),
    [
        # The leg leaves on another local day, whatever the record's own time says.
        ("2027-01-25T00:30:00Z", "2027-01-25T03:10:00+01:00", "2027-01-25T01:30:00+01:00"),
        ("2027-01-25T07:00:00Z", "2027-01-25T09:40:00+01:00", "2027-01-24T19:00:00+01:00"),
        ("2027-01-23T23:30:00Z", "2027-01-24T02:10:00+01:00", "2027-01-24T00:30:00+01:00"),
        # The leg is right, but the record says another day AND another moment.
        ("2027-01-24T18:00:00Z", "2027-01-24T20:40:00+01:00", "2027-01-25T19:00:00+01:00"),
        ("2027-01-24T23:30:00Z", "2027-01-25T02:10:00+01:00", "2027-01-25T00:31:00+01:00"),
    ],
)
def test_real_date_mismatches_are_still_left_out(
    departs: str, arrives: str, return_at: str
) -> None:
    result = seen(price(OUT_DIRECT, [leg("LHR", "ZRH", departs, arrives)], return_at=return_at))
    assert result.observations == () and result.counts.date_mismatch_records == 1


def test_the_departure_day_follows_the_same_rule() -> None:
    query = ObservationsQuery("ZRH", "AIRPORT", "LHR", "AIRPORT", date(2027, 1, 23))
    early = [leg("ZRH", "LHR", "2027-01-23T00:30:00+01:00", "2027-01-23T01:15:00Z")]
    assert seen(price(early, departure_at="2027-01-22T23:30:00Z"), query=query).status == "found"
    other = seen(price(early, departure_at="2027-01-22T23:00:00Z"), query=query)
    assert other.counts.date_mismatch_records == 1


# --- freshness ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("age", "status"),
    [
        (timedelta(hours=72), "found"),
        (timedelta(hours=72, seconds=1), "stale"),
        (timedelta(days=5), "stale"),
    ],
)
def test_the_72_hour_bound(age: timedelta, status: str) -> None:
    record = price(OUT_DIRECT, BACK_Z, return_at="2027-01-24T19:00:00+01:00")
    assert seen({**record, "found_at": found_at(age)}).status == status


def test_an_answer_of_old_records_is_stale() -> None:
    """One date mismatch and nine old records -> stale; one fresh record -> found."""
    good = price(OUT_DIRECT, BACK_Z, return_at="2027-01-24T19:00:00+01:00")
    old = [{**good, "found_at": found_at(timedelta(days=4, hours=n))} for n in range(9)]
    other_day = price(OUT_DIRECT, BACK_Z, return_at="2027-01-25T19:00:00+01:00")
    result = seen(other_day, *old)
    counts = {name: n for name, n in result.counts.as_dict().items() if n}
    assert result.status == "stale" and result.observations == ()
    assert counts == {"received_records": 10, "date_mismatch_records": 1, "expired_records": 9}
    assert len(seen(good, other_day, *old).observations) == 1


# --- flight numbers -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("number", "shown"),
    [
        ("318", "318"),
        ("1185", "1185"),
        (318, "318"),
        (1185, "1185"),
        ("318A", "318A"),
        ("LX318", None),
        ("LX 318", None),
        ("", None),
        (None, None),
        ("31866", None),
        (0, None),
        (-318, None),
        (3.18, None),
        (True, None),
        ("abc", None),
        ("٣١٨", None),
    ],
)
def test_flight_numbers(number: object, shown: str | None) -> None:
    """An unreadable number is "not specified": the observation itself stays."""
    legs = [{**OUT_DIRECT[0], "flight_number": number}]
    query = ObservationsQuery("ZRH", "AIRPORT", "LHR", "AIRPORT", date(2027, 1, 23))
    (observation,) = seen(price(legs), query=query).observations
    assert observation.outbound.legs[0].flight_number == shown
