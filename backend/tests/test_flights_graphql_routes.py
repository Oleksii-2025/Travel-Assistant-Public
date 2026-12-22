"""The route of an observation, leg by leg, and the page of 30.

The return route is sent only in its legs: it must start where the outbound ended and end
where the outbound started. Every record here is made up.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.modules.flights.graphql_normalize import (
    MAX_SHOWN,
    ObservationResult,
    no_city,
    normalize_observations,
)
from app.modules.flights.graphql_schemas import ObservationsQuery
from app.modules.places.service import PlacesService
from tests.fakes import FakeFlightsBudget
from tests.test_flights_graphql import (
    BACK_DIRECT,
    CITIES,
    NOW_DT,
    OLD_FOUND_AT,
    OUT_DIRECT,
    ROUND_TRIP,
    Provider,
    answer,
    body,
    leg,
    post,
    price,
)
from tests.test_flights_graphql import client as client
from tests.test_flights_graphql import db as db
from tests.test_flights_graphql import provider as provider
from tests.test_flights_graphql import users as users
from tests.test_users import FakeDatabase

OUT_DAY, BACK_DAY = date(2027, 1, 23), date(2027, 1, 24)
TO_LONDON = ObservationsQuery("ZRH", "AIRPORT", "LON", "CITY", OUT_DAY, BACK_DAY)
FROM_LONDON = ObservationsQuery("LON", "CITY", "ZRH", "AIRPORT", OUT_DAY, BACK_DAY)


def path(day: date, *airports: str, change: dict[int, str] | None = None) -> list[dict[str, Any]]:
    """Legs through ``airports`` from 06:00Z, two hours each, two hours between them;
    ``change``: leg index -> the airport it leaves from instead."""
    start = datetime.fromisoformat(f"{day}T06:00:00+00:00")
    legs = []
    for index, (origin, destination) in enumerate(zip(airports, airports[1:], strict=False)):
        leaves = start + timedelta(hours=4 * index)
        origin = (change or {}).get(index, origin)
        legs.append(
            leg(origin, destination, leaves.isoformat(), (leaves + timedelta(hours=2)).isoformat())
        )
    return legs


def seen(
    record: dict[str, Any], query: ObservationsQuery = ROUND_TRIP, *, catalog: bool = True
) -> ObservationResult:
    city_of = CITIES.get if catalog else no_city
    return normalize_observations(answer(record), query, NOW_DT, city_of)


def back(*airports: str, change: dict[int, str] | None = None) -> dict[str, Any]:
    return price(OUT_DIRECT, path(BACK_DAY, *airports, change=change))


@pytest.mark.parametrize(
    "airports", [("LHR", "ZRH"), ("LHR", "FRA", "ZRH"), ("LHR", "AMS", "FRA", "ZRH")]
)
def test_a_return_to_the_first_airport_is_kept(airports: tuple[str, ...]) -> None:
    (item,) = seen(back(*airports)).observations
    assert item.inbound is not None
    assert (item.inbound.legs[0].origin, item.inbound.legs[-1].destination) == ("LHR", "ZRH")


@pytest.mark.parametrize(
    "airports",
    [
        ("LHR", "GVA"),
        ("LHR", "FRA", "GVA"),
        ("LHR", "JFK"),
        ("CDG", "ZRH"),
        ("LGW", "ZRH"),  # LHR was asked for as an airport, not London
        ("ZRH", "LHR"),  # the outbound direction once more
        ("LHR", "ZRH", "GVA"),
        ("XXX", "ZRH"),
        ("LHR", "XXX"),
    ],
)
def test_another_return_route_is_left_out(airports: tuple[str, ...]) -> None:
    result = seen(back(*airports))
    assert result.observations == () and result.status == "no_data"
    assert result.counts.return_route_records == 1


def test_a_missing_airport_is_never_filled_in() -> None:
    legs = path(BACK_DAY, "LHR", "FRA", "ZRH")
    for index in range(2):
        for name in ("origin", "destination"):
            broken = [dict(item) for item in legs]
            broken[index][name] = None
            result = normalize_observations(
                answer(price(OUT_DIRECT, broken), price(OUT_DIRECT, BACK_DIRECT)),
                ROUND_TRIP,
                NOW_DT,
                CITIES.get,
            )
            assert result.counts.unreadable_records == 1 and len(result.observations) == 1


# --- the chain of legs ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("via", "leaves", "kept"),
    [
        ("FRA", "FRA", True),
        ("CDG", "ORY", True),  # one city in the catalog: a change of airport
        ("MAD", "FRA", False),
        ("CDG", "LHR", False),
        ("JFK", "EWR", False),  # the catalog links neither to a city: not confirmed
        ("EAP", "BSL", True),  # one physical airport
    ],
)
def test_no_gap_between_two_legs(via: str, leaves: str, kept: bool) -> None:
    result = seen(back("LHR", via, "ZRH", change={1: leaves}))
    assert bool(result.observations) is kept
    assert result.counts.shape_records == (0 if kept else 1)
    if kept:
        inbound = result.observations[0].inbound
        assert inbound is not None
        # BSL and EAP are the same place: nothing to change there.
        assert inbound.connections[0].airport_change is (via == "CDG")


def test_a_gap_on_the_outbound_is_left_out_too() -> None:
    out = path(OUT_DAY, "ZRH", "MAD", "LHR", change={1: "FRA"})
    assert seen(price(out, BACK_DIRECT)).counts.shape_records == 1


def test_a_change_of_airport_needs_the_catalog() -> None:
    record = back("LHR", "CDG", "ZRH", change={1: "ORY"})
    assert seen(record, catalog=False).counts.shape_records == 1


# --- cities and BSL / EAP -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("airport", "kept"), [("LHR", True), ("LGW", True), ("CDG", False), ("XXX", False)]
)
def test_a_city_accepts_only_its_confirmed_airports(airport: str, kept: bool) -> None:
    assert bool(seen(back(airport, "ZRH"), TO_LONDON).observations) is kept
    home = price(
        path(OUT_DAY, "LHR", "ZRH"),
        path(BACK_DAY, "ZRH", airport),
        origin_airport_iata="LHR",
        origin_city_iata="LON",
        destination_airport_iata="ZRH",
        destination_city_iata="ZRH",
    )
    assert bool(seen(home, FROM_LONDON).observations) is kept


def test_an_airport_the_catalog_does_not_link_is_not_the_city() -> None:
    record = price(
        path(OUT_DAY, "ZRH", "XXX"), path(BACK_DAY, "XXX", "ZRH"), destination_airport_iata="XXX"
    )
    assert seen(record, TO_LONDON).counts.route_mismatch_records == 1  # city LON as sent
    assert seen(price(OUT_DIRECT, BACK_DIRECT), TO_LONDON, catalog=False).observations == ()


@pytest.mark.parametrize("stated", ["BSL", "EAP"])
@pytest.mark.parametrize("leaves", ["BSL", "EAP"])
@pytest.mark.parametrize(
    ("returns", "kept"), [("BSL", True), ("EAP", True), ("ZRH", False), ("MLH", False)]
)
def test_basel_has_two_codes(stated: str, leaves: str, returns: str, kept: bool) -> None:
    query = ObservationsQuery("BSL", "AIRPORT", "LHR", "AIRPORT", OUT_DAY, BACK_DAY)
    record = price(
        path(OUT_DAY, leaves, "LHR"),
        path(BACK_DAY, "LHR", returns),
        origin_airport_iata=stated,
        origin_city_iata=stated,
    )
    assert bool(seen(record, query).observations) is kept


def test_the_catalog_links_airports_to_cities() -> None:
    places = PlacesService.from_file()
    assert {code: places.airport_city(code) for code in CITIES} == CITIES
    for code in ("ZRH", "JFK", "LON", "XXX", ""):
        assert places.airport_city(code) is None


# --- the page of 30, at most 10 shown -------------------------------------------------------


def flights(count: int, **changes: Any) -> list[dict[str, Any]]:
    """``count`` different one-way flights, each dearer than the one before."""
    return [
        price(
            [{**OUT_DIRECT[0], "flight_number": str(100 + number)}],
            value=100 + number,
            **changes,
        )
        for number in range(count)
    ]


def test_fresh_records_after_ten_old_ones_are_found(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    records = flights(30)
    for record in records[:10]:
        record["found_at"] = OLD_FOUND_AT
    provider.payload = body(*records)
    data = post(client, db).json()
    assert data["status"] == "found"
    assert [item["amount"] for item in data["observations"]] == [str(n) for n in range(110, 120)]
    (request,) = provider.requests  # one page, one request
    assert "limit: 30, offset: 0" in json.loads(request.content)["query"]


@pytest.mark.parametrize(("sent", "shown"), [(0, 0), (9, 9), (10, 10), (11, 10), (30, 10)])
def test_at_most_ten_are_shown(sent: int, shown: int) -> None:
    query = ObservationsQuery("ZRH", "AIRPORT", "LHR", "AIRPORT", OUT_DAY)
    result = normalize_observations(answer(*flights(sent)), query, NOW_DT)
    counts = result.counts
    assert MAX_SHOWN == 10 and len(result.observations) == shown == counts.accepted_records
    assert counts.not_shown_records == sent - shown


def test_a_page_of_30_takes_one_slot() -> None:
    import asyncio

    from tests.test_flights_graphql import client_for

    budget, provider = FakeFlightsBudget(), Provider()
    provider.handler = lambda _: httpx.Response(200, json=body(*flights(30)))
    query = ObservationsQuery("ZRH", "AIRPORT", "LHR", "AIRPORT", OUT_DAY)

    async def go() -> int:
        async with client_for(provider, budget) as graphql:
            return len((await graphql.prices(query)).prices)

    assert asyncio.run(go()) == 30
    assert len(provider.requests) == 1 and budget.acquired == 1


def test_a_wrong_return_never_reaches_the_user(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    provider.payload = body(back("LHR", "GVA"), back("LHR", "MAD", "ZRH", change={1: "FRA"}))
    data = post(client, db, return_date="2027-01-24").json()
    assert data["status"] == "no_data" and data["observations"] == []
    provider.payload = body(price(OUT_DIRECT, path(BACK_DAY, "LGW", "ZRH")))
    data = post(client, db, destination="LON", return_date="2027-01-24").json()
    assert data["status"] == "found"  # the real catalog: LGW is London
