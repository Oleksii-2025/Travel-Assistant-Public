"""Travelpayouts GraphQL observations (``POST /api/v1/flights/observations``).

The query document and the reading of an answer (``graphql_schemas``), the normalization
(``graphql_normalize``), the client on ``httpx.MockTransport`` (``graphql_client``), the
service with its cache and single flight (``graphql_service``) and the endpoint over the
whole application. All answers are made up. No network (the root conftest blocks it), no
PostgreSQL (a fake GraphQL budget).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import PUBLIC_API_V1_ROUTES
from app.core.config import FLIGHT_AMOUNTS_T1T2_V1, Settings, load_settings
from app.core.errors import (
    ProviderAuthError,
    ProviderBadResponse,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.main import create_app
from app.modules.auth import SessionTokenService
from app.modules.flights.budget import PostgresTravelpayoutsBudget
from app.modules.flights.freshness import classify_freshness
from app.modules.flights.graphql_budget import PostgresGraphqlBudget
from app.modules.flights.graphql_client import TravelpayoutsGraphqlClient
from app.modules.flights.graphql_normalize import normalize_observations, observation_freshness
from app.modules.flights.graphql_schemas import (
    FOUND_AT_MIN,
    GRAPHQL_URL,
    INT32_MAX,
    PAGE_LIMIT,
    GqlAnswer,
    GraphqlFormatError,
    ObservationsQuery,
    ObservationsQueryError,
    parse_answer,
    parse_found_at,
    parse_instant,
    query_document,
)
from app.modules.flights.graphql_service import FlightObservationsService
from app.modules.users import UsersService
from tests.fakes import FAKE_MARKER, FAKE_SECRETS, FakeFlightsBudget
from tests.test_users import Clock, FakeDatabase

URL = "/api/v1/flights/observations"
NOW = int(datetime(2026, 12, 21, 12, 0, tzinfo=UTC).timestamp())
NOW_DT = datetime.fromtimestamp(NOW, UTC)
# found_at is Int! (Unix seconds).
FOUND_AT = int(datetime(2026, 12, 21, 9, 18, 27, tzinfo=UTC).timestamp())  # 2 h 41 min: t1
T2_FOUND_AT = int(datetime(2026, 12, 19, 9, 18, 27, tzinfo=UTC).timestamp())  # ~50 h: t2
OLD_FOUND_AT = int(datetime(2026, 12, 10, 9, 18, 27, tzinfo=UTC).timestamp())  # > 72 h
MIDNIGHT_FOUND_AT = int(datetime(2026, 12, 21, 0, 0, tzinfo=UTC).timestamp())  # 12 h: t1
TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
MARKET = "ch"  # any accepted value: tests do not choose the product's market
USER = 3001
TTL = 43_200
DEPART = "2027-01-23"
RETURN = "2027-01-24"
ONE_WAY = ObservationsQuery("ZRH", "AIRPORT", "LHR", "AIRPORT", date(2027, 1, 23))
ROUND_TRIP = ObservationsQuery(
    "ZRH", "AIRPORT", "LHR", "AIRPORT", date(2027, 1, 23), date(2027, 1, 24)
)
# As the places catalog links them (``PlacesService.airport_city``).
CITIES = {"LHR": "LON", "LGW": "LON", "CDG": "PAR", "ORY": "PAR", "LIN": "MIL", "BGY": "MIL"}
FORBIDDEN = {
    "ticket_link",
    "search_id",
    "gate",
    "provider",
    "main_airline",
    "visa_required",
    "trip_duration",
    "duration",
    "number_of_changes",
    "found_at",
    "market",
    "value",
    "counts",
}

tokens = SessionTokenService(FAKE_SECRETS["session_signing_key"], TTL)


# --- made-up records ----------------------------------------------------------------------


def leg(
    origin: str,
    destination: str,
    departure: str,
    arrival: str,
    carrier: object = "LX",
    number: object = "318",
) -> dict[str, Any]:
    return {
        "origin": origin,
        "destination": destination,
        "departure_at": departure,
        "arrival_at": arrival,
        "flight_number": number,
        "operating_carrier": carrier,
        "aircraft_code": "320",
    }


OUT_DIRECT = [leg("ZRH", "LHR", "2027-01-23T07:05:00+01:00", "2027-01-23T07:50:00+00:00")]
OUT_VIA_FRA = [
    leg("ZRH", "FRA", "2027-01-23T06:30:00+01:00", "2027-01-23T07:25:00+01:00", "LH", "1185"),
    leg("FRA", "LHR", "2027-01-23T08:45:00+01:00", "2027-01-23T09:30:00+00:00", "LH", "900"),
]
BACK_DIRECT = [
    leg("LHR", "ZRH", "2027-01-24T18:00:00+00:00", "2027-01-24T20:40:00+01:00", "LX", "325")
]


def segment(legs: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "departure_at": legs[0]["departure_at"],
        "arrival_at": legs[-1]["arrival_at"],
        "flight_legs": [legs],
        "transfers": [[]],
    }


def price(*directions: list[dict[str, Any]], value: Any = 182, **changes: Any) -> dict[str, Any]:
    directions = directions or (OUT_DIRECT,)
    record: dict[str, Any] = {
        "departure_at": directions[0][0]["departure_at"],
        "return_at": directions[1][0]["departure_at"] if len(directions) > 1 else None,
        "origin_airport_iata": "ZRH",
        "origin_city_iata": "ZRH",
        "origin_country_iata": "CH",
        "destination_airport_iata": "LHR",
        "destination_city_iata": "LON",
        "destination_country_iata": "GB",
        "value": value,
        "currency": "CHF",
        "duration": 105,
        "trip_duration": 1,
        "number_of_changes": 0,
        "gate": "Example Agency",
        "search_id": "fake-search-id",
        "main_airline": "LX",
        "found_at": FOUND_AT,
        "provider": "ORGANIC",
        "baggage_code": "",
        "with_baggage": False,
        "trip_class": "Y",
        "ticket_link": "/fake-ticket-link",
        "segments": [[segment(legs) for legs in directions]],
    }
    record.update(changes)
    return record


def body(*records: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"data": {"prices": list(records)}, **extra}


def answer(*records: dict[str, Any]) -> GqlAnswer:
    return parse_answer(body(*records))


class Provider:
    """Mock GraphQL endpoint: records requests; answers ``payload`` or ``handler``."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.payload: object = body(price())
        self.handler: Callable[[httpx.Request], httpx.Response] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.handler is not None:
            return self.handler(request)
        return httpx.Response(200, json=self.payload)


def client_for(
    provider: Provider, budget: FakeFlightsBudget | None = None
) -> TravelpayoutsGraphqlClient:
    return TravelpayoutsGraphqlClient(
        TOKEN_SECRET,
        market=MARKET,
        budget=budget or FakeFlightsBudget(),
        transport=httpx.MockTransport(provider),
    )


TOKEN_SECRET = load_settings(_env_file=None, travelpayouts_api_token=TOKEN).travelpayouts_api_token


# --- query document -----------------------------------------------------------------------


def test_document_has_one_page_and_no_forbidden_fields() -> None:
    for trip_type, operation in (
        ("one_way", "prices_one_way"),
        ("round_trip", "prices_round_trip"),
    ):
        document = query_document(trip_type, MARKET)  # type: ignore[arg-type]
        assert operation in document
        assert PAGE_LIMIT == 30 and "limit: 30, offset: 0" in document
        assert "grouping: NONE" in document and "sorting: VALUE_ASC" in document
        assert 'currency: "CHF"' in document and "brand: AS" in document
        assert "$params" in document
        for name in (
            "ticket_link",
            "search_id",
            "main_airline",
            "trip_duration",
            "visa_required",
            "transfers",
            "number_of_changes",
        ):
            assert name not in document, name
    assert "ParamsOneWay!" in query_document("one_way", MARKET)
    assert "ParamsRoundTrip!" in query_document("round_trip", MARKET)


def test_document_refuses_a_market_outside_the_accepted_list() -> None:
    with pytest.raises(ObservationsQueryError):
        query_document("one_way", 'x" }')


def test_variables_use_exact_days() -> None:
    params = ROUND_TRIP.variables()["params"]
    assert params == {
        "origin": "ZRH",
        "origin_type": "AIRPORT",
        "destination": "LHR",
        "destination_type": "AIRPORT",
        "trip_class": "Y",
        "depart_date_min": DEPART,
        "depart_date_max": DEPART,
        "return_date_min": RETURN,
        "return_date_max": RETURN,
    }
    assert "return_date_min" not in ONE_WAY.variables()["params"]


@pytest.mark.parametrize(
    "changes",
    [
        {"origin": "zrh"},
        {"destination": "ZRH"},
        {"origin_type": "COUNTRY"},
        {"return_date": date(2027, 1, 22)},
        {"depart_date": "2027-01-23"},
    ],
)
def test_invalid_queries_are_refused(changes: dict[str, Any]) -> None:
    values: dict[str, Any] = {
        "origin": "ZRH",
        "origin_type": "AIRPORT",
        "destination": "LHR",
        "destination_type": "AIRPORT",
        "depart_date": date(2027, 1, 23),
        **changes,
    }
    with pytest.raises(ObservationsQueryError):
        ObservationsQuery(**values)


# --- reading ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("decoded", "reason"),
    [
        ([], "not_an_object"),
        ({"errors": [{"message": "fake"}], "data": {"prices": [price()]}}, "graphql_errors"),
        ({"errors": [{"message": "fake"}]}, "graphql_errors"),
        ({"data": None}, "no_data"),
        ({"data": {"prices": None}}, "no_prices"),
        ({"data": {"prices": [price()] * 101}}, "too_many_records"),
    ],
)
def test_unusable_answers_are_refused_as_a_whole(decoded: object, reason: str) -> None:
    with pytest.raises(GraphqlFormatError) as caught:
        parse_answer(decoded)
    assert caught.value.reason == reason


def test_an_empty_errors_list_is_no_error() -> None:
    assert len(parse_answer({"errors": [], "data": {"prices": [price()]}}).prices) == 1


@pytest.mark.parametrize(
    ("text", "offset"),
    [
        ("2027-01-23T07:05:00+01:00", timedelta(hours=1)),
        ("2027-01-23T07:05:00Z", timedelta(0)),
        ("2027-01-23T07:05+05:30", timedelta(hours=5, minutes=30)),
        ("2027-01-23T07:05:00.123-03:00", timedelta(hours=-3)),
    ],
)
def test_instants_keep_their_own_offset(text: str, offset: timedelta) -> None:
    moment = parse_instant(text)
    assert moment is not None and moment.utcoffset() == offset


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "2027-01-23T07:05:00",
        "2027-01-23",
        1_766_000_000,
        1_766_000_000_000,
        "yesterday",
        True,
    ],
)
def test_other_time_forms_are_not_read(value: object) -> None:
    assert parse_instant(value) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"value": "182"},
        {"value": True},
        {"value": 0},
        {"value": float("nan")},
        {"currency": None},
        {"departure_at": "2027-01-23"},
        {"return_at": 1_766_000_000},
        {"segments": []},
        {"segments": "x"},
        {"segments": [[{"flight_legs": []}]]},
        {"segments": [[{"flight_legs": [[{"origin": "ZRH"}]]}]]},
    ],
)
def test_unreadable_records_are_left_out_and_counted(changes: dict[str, Any]) -> None:
    result = answer(price(**changes), price(value=200))
    assert result.received_records == 2 and result.rejected_records == 1
    assert [item.value for item in result.prices] == [Decimal(200)]


def test_flat_and_nested_lists_are_read_in_order() -> None:
    flat = price(segments=[segment(OUT_VIA_FRA)])
    flat["segments"][0]["flight_legs"] = OUT_VIA_FRA
    for record in (flat, price(OUT_VIA_FRA)):
        (read,) = answer(record).prices
        assert [(item.origin, item.destination) for item in read.directions[0]] == [
            ("ZRH", "FRA"),
            ("FRA", "LHR"),
        ]


def test_leg_carrier_and_number_are_kept_only_in_a_known_form() -> None:
    record = price(
        [
            leg(
                "ZRH",
                "LHR",
                OUT_DIRECT[0]["departure_at"],
                OUT_DIRECT[0]["arrival_at"],
                "lx1",
                "LX318",
            )
        ]
    )
    (read,) = answer(record).prices
    assert read.directions[0][0].carrier is None and read.directions[0][0].flight_number is None
    (read,) = answer(
        price(
            [
                leg(
                    "ZRH",
                    "LHR",
                    OUT_DIRECT[0]["departure_at"],
                    OUT_DIRECT[0]["arrival_at"],
                    "LX",
                    318,
                )
            ]
        )
    ).prices
    assert read.directions[0][0].flight_number == "318"


# --- normalization ------------------------------------------------------------------------


def test_one_way_observation() -> None:
    result = normalize_observations(answer(price()), ONE_WAY, NOW_DT)
    assert result.status == "found"
    (item,) = result.observations
    assert item.amount == Decimal(182) and item.freshness == "t1"
    assert item.found_at == datetime(2026, 12, 21, 9, 18, 27, tzinfo=UTC)
    assert item.inbound is None
    assert item.outbound.duration_minutes == 105  # 07:05+01 → 07:50Z
    assert item.outbound.connections == ()
    assert item.baggage == "unknown"  # empty baggage_code: not "no baggage"


def test_round_trip_value_is_the_whole_trip_and_never_split() -> None:
    result = normalize_observations(
        answer(price(OUT_VIA_FRA, BACK_DIRECT, value=431.5)), ROUND_TRIP, NOW_DT
    )
    (item,) = result.observations
    assert item.amount == Decimal("431.5")
    assert item.inbound is not None
    assert len(item.outbound.legs) == 2 and len(item.inbound.legs) == 1  # change one way only
    (connection,) = item.outbound.connections
    assert connection.arrival_airport == "FRA" and connection.minutes == 80
    assert connection.airport_change is False
    assert item.inbound.connections == ()


def test_an_airport_change_is_flagged_from_the_legs() -> None:
    legs = [
        leg("ZRH", "LIN", "2027-01-23T06:30:00+01:00", "2027-01-23T07:25:00+01:00", "LX", "1630"),
        leg("BGY", "LHR", "2027-01-23T11:45:00+01:00", "2027-01-23T13:00:00+00:00", "FR", "1234"),
    ]
    result = normalize_observations(answer(price(legs)), ONE_WAY, NOW_DT, CITIES.get)
    (item,) = result.observations
    (connection,) = item.outbound.connections
    assert (connection.arrival_airport, connection.departure_airport) == ("LIN", "BGY")
    assert connection.airport_change is True


def test_baggage_is_included_only_with_a_code_and_the_flag() -> None:
    def baggage(**changes: Any) -> str:
        (item,) = normalize_observations(answer(price(**changes)), ONE_WAY, NOW_DT).observations
        return item.baggage

    assert baggage(with_baggage=True, baggage_code="1PC") == "included"
    assert baggage(with_baggage=True, baggage_code="") == "unknown"
    assert baggage(with_baggage=False, baggage_code="") == "unknown"
    assert baggage(with_baggage=None, baggage_code="1PC") == "unknown"


@pytest.mark.parametrize(
    ("changes", "count"),
    [
        ({"provider": "PREDICTED"}, "predicted_records"),
        ({"provider": None}, "unknown_provider_records"),
        ({"provider": "OTHER"}, "unknown_provider_records"),
        ({"gate": ""}, "missing_gate_records"),
        ({"gate": "\u200b"}, "missing_gate_records"),
        ({"currency": "EUR"}, "currency_records"),
        ({"value": 10_001}, "value_out_of_range_records"),
        ({"trip_class": "C"}, "trip_class_records"),
        ({"trip_class": None}, "trip_class_records"),
        ({"origin_airport_iata": "GVA"}, "route_mismatch_records"),
        ({"destination_airport_iata": "LGW"}, "route_mismatch_records"),
        ({"departure_at": "2027-01-24T07:05:00+01:00"}, "date_mismatch_records"),
        ({"return_at": "2027-01-24T18:00:00+00:00"}, "date_mismatch_records"),
        ({"found_at": None}, "missing_found_at_records"),
        ({"found_at": 0}, "missing_found_at_records"),  # Int! with no time
        ({"found_at": -1}, "missing_found_at_records"),
        ({"found_at": True}, "missing_found_at_records"),
        ({"found_at": float(FOUND_AT)}, "missing_found_at_records"),
        ({"found_at": str(FOUND_AT)}, "missing_found_at_records"),
        ({"found_at": "2026-12-21T09:18:27Z"}, "missing_found_at_records"),  # not Int!
        ({"found_at": FOUND_AT * 1000}, "missing_found_at_records"),  # ms: not an Int
        ({"found_at": 946_684_799}, "missing_found_at_records"),  # before 2000
        ({"found_at": NOW + 1}, "future_found_at_records"),
        ({"found_at": NOW + 3600}, "future_found_at_records"),
        ({"found_at": OLD_FOUND_AT}, "expired_records"),
    ],
)
def test_left_out_records_are_counted(changes: dict[str, Any], count: str) -> None:
    result = normalize_observations(answer(price(**changes)), ONE_WAY, NOW_DT)
    assert result.observations == ()
    assert getattr(result.counts, count) == 1
    assert result.status == ("stale" if count == "expired_records" else "no_data")


def test_found_at_is_read_as_int_unix_seconds() -> None:
    """``found_at`` is ``Int!`` (32-bit), so Unix SECONDS only."""
    assert parse_found_at(FOUND_AT) == datetime(2026, 12, 21, 9, 18, 27, tzinfo=UTC)
    assert parse_found_at(FOUND_AT).tzinfo is UTC  # type: ignore[union-attr]
    assert parse_found_at(FOUND_AT_MIN) == datetime(2000, 1, 1, tzinfo=UTC)
    assert parse_found_at(INT32_MAX) == datetime(2038, 1, 19, 3, 14, 7, tzinfo=UTC)
    for value in (None, 0, -5, FOUND_AT_MIN - 1, INT32_MAX + 1, FOUND_AT * 1000, True, 1.5):
        assert parse_found_at(value) is None, value
    for value in (str(FOUND_AT), "2026-12-21T09:18:27Z", float(FOUND_AT), [FOUND_AT]):
        assert parse_found_at(value) is None, value


def test_a_midnight_utc_found_at_is_an_ordinary_time() -> None:
    """The midnight rule of the month-matrix estimates is not applied to a
    GraphQL Unix time; a valid 00:00:00 UTC timestamp is accepted and classified."""
    assert parse_found_at(MIDNIGHT_FOUND_AT) == datetime(2026, 12, 21, tzinfo=UTC)
    result = normalize_observations(answer(price(found_at=MIDNIGHT_FOUND_AT)), ONE_WAY, NOW_DT)
    (item,) = result.observations
    assert item.found_at == datetime(2026, 12, 21, tzinfo=UTC) and item.freshness == "t1"
    assert result.counts.missing_found_at_records == 0


def test_the_month_matrix_midnight_rule_is_unchanged() -> None:
    """The estimates keep their own rule: a midnight found_at there stays unknown."""
    assert classify_freshness(datetime(2026, 12, 21, tzinfo=UTC), NOW_DT) == "unknown"


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (timedelta(0), "t1"),
        (timedelta(hours=24), "t1"),
        (timedelta(hours=24, seconds=1), "t2"),
        (timedelta(hours=72), "t2"),
        (timedelta(hours=72, seconds=1), "expired"),
        (timedelta(seconds=-1), "future"),
    ],
)
def test_observation_freshness_bounds(age: timedelta, expected: str) -> None:
    assert observation_freshness(NOW_DT - age, NOW_DT) == expected
    # A midnight UTC moment is classified like any other.
    midnight = datetime(2026, 12, 21, tzinfo=UTC)
    assert observation_freshness(midnight, midnight + age) == expected


def test_observation_freshness_needs_two_aware_times() -> None:
    naive = datetime(2026, 12, 21, 9, 0)
    assert observation_freshness(None, NOW_DT) == "unknown"
    assert observation_freshness(naive, NOW_DT) == "unknown"
    assert observation_freshness(NOW_DT, naive) == "unknown"
    assert observation_freshness(FOUND_AT, NOW_DT) == "unknown"  # not parsed: no guess


def test_unreadable_records_are_counted_by_field_name_only() -> None:
    result = answer(
        price(departure_at="2027-01-23T07:05:00"),
        price(departure_at=1_769_000_000),
        price(segments="x"),
        price(value="182"),
        price(),
    )
    assert result.rejected_records == 4
    assert result.rejected_by == (("departure_at", 2), ("segments", 1), ("value", 1))


def test_t2_observations_are_kept_with_their_class() -> None:
    (item,) = normalize_observations(
        answer(price(found_at=T2_FOUND_AT)), ONE_WAY, NOW_DT
    ).observations
    assert item.freshness == "t2"


def test_alias_and_city_codes_match_the_route() -> None:
    bsl = ObservationsQuery("BSL", "AIRPORT", "LHR", "AIRPORT", date(2027, 1, 23))
    legs = [leg("EAP", "LHR", "2027-01-23T07:05:00+01:00", "2027-01-23T07:50:00+00:00")]
    record = price(legs, origin_airport_iata="EAP", origin_city_iata="EAP")
    assert normalize_observations(answer(record), bsl, NOW_DT).status == "found"
    city = ObservationsQuery("ZRH", "AIRPORT", "LON", "CITY", date(2027, 1, 23))
    assert normalize_observations(answer(price()), city, NOW_DT, CITIES.get).status == "found"
    other = answer(price(destination_city_iata="PAR"))
    assert normalize_observations(other, city, NOW_DT, CITIES.get).status == "no_data"


@pytest.mark.parametrize(
    "directions",
    [
        # arrival before departure
        ([leg("ZRH", "LHR", "2027-01-23T07:05:00+01:00", "2027-01-23T05:50:00+00:00")],),
        # second leg leaves before the first one lands
        (
            [
                OUT_VIA_FRA[0],
                leg("FRA", "LHR", "2027-01-23T07:00:00+01:00", "2027-01-23T08:00:00+00:00"),
            ],
        ),
        # outbound does not start at the record's origin airport
        ([leg("GVA", "LHR", "2027-01-23T07:05:00+01:00", "2027-01-23T07:50:00+00:00")],),
        # two directions for a one-way search
        (OUT_DIRECT, BACK_DIRECT),
    ],
)
def test_broken_itineraries_are_left_out(directions: tuple[list[dict[str, Any]], ...]) -> None:
    result = normalize_observations(answer(price(*directions, return_at=None)), ONE_WAY, NOW_DT)
    assert result.observations == () and result.counts.shape_records == 1


def test_a_round_trip_needs_two_directions_in_order() -> None:
    one = price(OUT_DIRECT, return_at="2027-01-24T18:00:00+00:00")
    assert normalize_observations(answer(one), ROUND_TRIP, NOW_DT).counts.shape_records == 1
    swapped = price(BACK_DIRECT, OUT_DIRECT)
    assert normalize_observations(answer(swapped), ROUND_TRIP, NOW_DT).observations == ()


def test_duplicates_keep_the_cheapest_and_the_order_is_by_value() -> None:
    result = normalize_observations(
        answer(price(value=250), price(OUT_VIA_FRA, value=120), price(value=199)),
        ONE_WAY,
        NOW_DT,
    )
    assert [item.amount for item in result.observations] == [Decimal(120), Decimal(199)]
    assert result.counts.duplicate_records == 1


# --- client -------------------------------------------------------------------------------


def run[T](coroutine: Any) -> T:
    return asyncio.run(coroutine)  # type: ignore[no-any-return]


def test_client_posts_query_and_variables_with_the_token_only_in_its_header() -> None:
    provider = Provider()
    budget = FakeFlightsBudget()

    async def go() -> GqlAnswer:
        async with client_for(provider, budget) as graphql:
            return await graphql.prices(ROUND_TRIP)

    result = run(go())
    assert result.received_records == 1 and result.rejected_records == 0
    assert len(result.prices) == 1
    (request,) = provider.requests
    assert request.method == "POST" and str(request.url) == GRAPHQL_URL
    assert request.headers["x-access-token"] == TOKEN
    sent = json.loads(request.content)
    assert set(sent) == {"query", "variables"}
    assert "prices_round_trip" in sent["query"]
    assert sent["variables"] == ROUND_TRIP.variables()
    assert TOKEN not in str(request.url) and TOKEN not in request.content.decode()
    assert budget.acquired == 1


def test_a_refused_budget_sends_nothing() -> None:
    provider = Provider()
    budget = FakeFlightsBudget(error=ProviderRateLimited("travelpayouts", "budget", 5))

    async def go() -> None:
        async with client_for(provider, budget) as graphql:
            await graphql.prices(ONE_WAY)

    with pytest.raises(ProviderRateLimited):
        run(go())
    assert provider.requests == []


@pytest.mark.parametrize(
    ("response", "error", "reason"),
    [
        (lambda _: httpx.Response(401), ProviderAuthError, "http_401"),
        (lambda _: httpx.Response(403), ProviderAuthError, "http_403"),
        (lambda _: httpx.Response(500), ProviderUnavailable, "http_500"),
        (
            lambda _: httpx.Response(302, headers={"Location": "https://example.invalid"}),
            ProviderBadResponse,
            "http_302",
        ),
        (lambda _: httpx.Response(200, content=b"{not json"), ProviderBadResponse, "invalid_json"),
        (
            lambda _: httpx.Response(
                200, json={"errors": [{"message": "fake"}], "data": {"prices": []}}
            ),
            ProviderBadResponse,
            "graphql_errors",
        ),
        (lambda _: httpx.Response(200, json={"data": {}}), ProviderBadResponse, "no_prices"),
    ],
)
def test_provider_failures(
    response: Callable[[httpx.Request], httpx.Response], error: type[Exception], reason: str
) -> None:
    provider = Provider()
    provider.handler = response

    async def go() -> None:
        async with client_for(provider) as graphql:
            await graphql.prices(ONE_WAY)

    with pytest.raises(error) as caught:
        run(go())
    assert caught.value.reason == reason  # type: ignore[attr-defined]


def test_timeout() -> None:
    provider = Provider()

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("fake", request=request)

    provider.handler = slow

    async def go() -> None:
        async with client_for(provider) as graphql:
            await graphql.prices(ONE_WAY)

    with pytest.raises(ProviderTimeout):
        run(go())


def test_a_429_records_the_pause_and_is_not_retried(caplog: pytest.LogCaptureFixture) -> None:
    provider = Provider()
    provider.handler = lambda _: httpx.Response(429, headers={"Retry-After": "30"})
    budget = FakeFlightsBudget()

    async def go() -> None:
        async with client_for(provider, budget) as graphql:
            await graphql.prices(ONE_WAY)

    with caplog.at_level(logging.DEBUG), pytest.raises(ProviderRateLimited) as caught:
        run(go())
    assert len(provider.requests) == 1
    assert budget.hints == [(30, None)] and caught.value.retry_after == budget.pauses[0]
    assert TOKEN not in caplog.text


def test_a_429_without_a_recorded_pause_fails_closed() -> None:
    provider = Provider()
    provider.handler = lambda _: httpx.Response(429)
    budget = FakeFlightsBudget(pause_error=RuntimeError("fake"))

    async def go() -> None:
        async with client_for(provider, budget) as graphql:
            await graphql.prices(ONE_WAY)

    with pytest.raises(ProviderUnavailable) as caught:
        run(go())
    assert caught.value.reason == "pause_unavailable"


def test_the_client_needs_a_budget_and_an_accepted_market() -> None:
    from app.core.config import ConfigurationError

    with pytest.raises(ConfigurationError):
        TravelpayoutsGraphqlClient(TOKEN_SECRET, market=MARKET, budget=object())  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        TravelpayoutsGraphqlClient(TOKEN_SECRET, market="xx", budget=FakeFlightsBudget())
    assert TOKEN not in repr(client_for(Provider()))


# --- service ------------------------------------------------------------------------------


def settings_with(**changes: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "app_env": "test",
        "travelpayouts_marker": FAKE_MARKER,
        "travelpayouts_market": MARKET,
        "flight_observations_enabled": True,
        "flight_amounts_policy": FLIGHT_AMOUNTS_T1T2_V1,
        **FAKE_SECRETS,
    }
    values.update(changes)
    return load_settings(**{k: v for k, v in values.items() if v is not None})


def service_for(
    provider: Provider, settings: Settings | None = None, clock: Callable[[], float] | None = None
) -> FlightObservationsService:
    extra: dict[str, Any] = {"clock": clock} if clock is not None else {}
    service = FlightObservationsService.from_settings(
        settings or settings_with(),
        budget=FakeFlightsBudget(),
        transport=httpx.MockTransport(provider),
        **extra,
    )
    assert service is not None
    return service


def test_switched_off_by_default() -> None:
    assert load_settings(_env_file=None).flight_observations_enabled is False


def test_no_service_while_off_without_a_budget_or_a_market() -> None:
    assert (
        FlightObservationsService.from_settings(
            settings_with(flight_observations_enabled=None), budget=FakeFlightsBudget()
        )
        is None
    )
    assert FlightObservationsService.from_settings(settings_with()) is None  # no database
    assert (
        FlightObservationsService.from_settings(
            settings_with(travelpayouts_market=None), budget=FakeFlightsBudget()
        )
        is None
    )
    assert (
        FlightObservationsService.from_settings(
            settings_with(travelpayouts_api_token=None), budget=FakeFlightsBudget()
        )
        is None
    )


def test_the_cache_reuses_an_answer_and_recomputes_freshness() -> None:
    provider = Provider()
    service = service_for(provider)

    async def go() -> tuple[Any, Any]:
        first = await service.observations(ONE_WAY, now=NOW_DT)
        later = await service.observations(ONE_WAY, now=NOW_DT + timedelta(hours=72))
        await service.aclose()
        return first, later

    first, later = run(go())
    assert len(provider.requests) == 1
    assert first.status == "found" and later.status == "stale"  # never younger from the cache


def test_identical_concurrent_searches_share_one_request() -> None:
    provider = Provider()
    service = service_for(provider)

    async def go() -> list[Any]:
        results = await asyncio.gather(
            *(service.observations(ONE_WAY, now=NOW_DT) for _ in range(5))
        )
        await service.aclose()
        return list(results)

    assert len(run(go())) == 5
    assert len(provider.requests) == 1


def test_errors_are_not_cached() -> None:
    provider = Provider()
    provider.handler = lambda _: httpx.Response(500)
    service = service_for(provider)

    async def go() -> Any:
        with pytest.raises(ProviderUnavailable):
            await service.observations(ONE_WAY, now=NOW_DT)
        provider.handler = None
        result = await service.observations(ONE_WAY, now=NOW_DT)
        await service.aclose()
        return result

    assert run(go()).status == "found"
    assert len(provider.requests) == 2


def test_hidden_policy_keeps_no_amount() -> None:
    provider = Provider()
    service = service_for(provider, settings_with(flight_amounts_policy=None))
    assert service.amounts_shown is False

    async def go() -> Any:
        result = await service.observations(ONE_WAY, now=NOW_DT)
        await service.aclose()
        return result

    (item,) = run(go()).observations
    assert item.amount is None and item.found_at is None and item.freshness is None


# --- API ----------------------------------------------------------------------------------


@pytest.fixture
def db() -> FakeDatabase:
    database = FakeDatabase(Clock())
    with database.unit_of_work() as repo:
        repo.get_or_create(USER, "de")
    return database


@pytest.fixture
def users(db: FakeDatabase) -> UsersService:
    return UsersService(db.unit_of_work)


@pytest.fixture
def provider() -> Provider:
    return Provider()


def build(settings: Settings, users: UsersService, **kwargs: Any) -> FastAPI:
    return create_app(settings, users=users, clock=lambda: NOW, **kwargs)


@pytest.fixture
def client(users: UsersService, provider: Provider) -> Iterator[TestClient]:
    settings = settings_with()
    app = build(settings, users, flight_observations=service_for(provider, settings))
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def auth(db: FakeDatabase) -> dict[str, str]:
    token = tokens.issue(db.users[USER].id, USER, now=NOW).token
    return {"Authorization": f"Bearer {token}"}


BODY: dict[str, Any] = {
    "origin": "ZRH",
    "destination": "LHR",
    "depart_date": DEPART,
    "return_date": None,
}


def post(client: TestClient, db: FakeDatabase, **changes: Any) -> httpx.Response:
    return client.post(URL, json=BODY | changes, headers=auth(db))


def keys(value: object) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {name for item in value.values() for name in keys(item)}
    if isinstance(value, list):
        return {name for item in value for name in keys(item)}
    return set()


def test_the_endpoint_is_private_and_registered(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    assert ("POST", URL) not in PUBLIC_API_V1_ROUTES
    unauthorized = client.post(URL, json=BODY)
    assert unauthorized.status_code == 401
    assert unauthorized.headers["cache-control"] == "no-store"
    assert provider.requests == []
    assert client.get(URL, headers=auth(db)).status_code == 405


def test_one_way_answer(client: TestClient, db: FakeDatabase) -> None:
    response = post(client, db)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data == {
        "price_kind": "cached_observation",
        "currency": "CHF",
        "trip_type": "one_way",
        "depart_date": DEPART,
        "return_date": None,
        "status": "found",
        "amounts_shown": True,
        "observations": [
            {
                "amount": "182",
                "freshness": "t1",
                "observed_at": "2026-12-21T09:18:27Z",
                "observed_hours_ago": 2,
                "baggage": "unknown",
                "outbound": {
                    "departure": {"local": "2027-01-23T07:05", "utc_offset_minutes": 60},
                    "arrival": {"local": "2027-01-23T07:50", "utc_offset_minutes": 0},
                    "duration_minutes": 105,
                    "legs": [
                        {
                            "origin": "ZRH",
                            "destination": "LHR",
                            "departure": {"local": "2027-01-23T07:05", "utc_offset_minutes": 60},
                            "arrival": {"local": "2027-01-23T07:50", "utc_offset_minutes": 0},
                            "carrier": "LX",
                            "flight_number": "318",
                        }
                    ],
                    "connections": [],
                },
                "inbound": None,
            }
        ],
    }
    assert not keys(data) & FORBIDDEN


def test_round_trip_answer_keeps_one_total(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    provider.payload = body(price(OUT_VIA_FRA, BACK_DIRECT, value=431.5))
    data = post(client, db, return_date=RETURN).json()
    assert data["trip_type"] == "round_trip" and data["return_date"] == RETURN
    (item,) = data["observations"]
    assert item["amount"] == "431.5"
    assert len(item["outbound"]["legs"]) == 2 and len(item["inbound"]["legs"]) == 1
    assert item["outbound"]["connections"][0]["airport_change"] is False
    sent = json.loads(provider.requests[0].content)
    assert "prices_round_trip" in sent["query"]
    assert not keys(data) & FORBIDDEN


def test_city_destination_is_asked_as_a_city(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    assert post(client, db, destination="LON").status_code == 200
    params = json.loads(provider.requests[0].content)["variables"]["params"]
    assert params["destination"] == "LON" and params["destination_type"] == "CITY"
    assert params["origin_type"] == "AIRPORT"


@pytest.mark.parametrize(
    ("status", "payload"),
    [("no_data", body()), ("stale", body(price(found_at=OLD_FOUND_AT)))],
)
def test_empty_and_stale_answers(
    client: TestClient, db: FakeDatabase, provider: Provider, status: str, payload: object
) -> None:
    provider.payload = payload
    data = post(client, db).json()
    assert data["status"] == status and data["observations"] == []


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"origin": "zrh"}, "origin"),
        ({"destination": "ZRH"}, "destination"),
        ({"destination": "QQQ"}, "destination"),
        ({"depart_date": "2026-12-20"}, "depart_date"),
        ({"depart_date": "2027-12-22"}, "depart_date"),
        ({"return_date": "2027-01-22"}, "return_date"),
        ({"depart_date": "23.01.2027"}, "depart_date"),
        ({"cabin": "economy"}, "cabin"),
    ],
)
def test_invalid_requests_name_fields_only(
    client: TestClient, db: FakeDatabase, provider: Provider, changes: dict[str, Any], field: str
) -> None:
    response = post(client, db, **changes)
    assert response.status_code == 422
    assert any(field in name for name in response.json()["error"]["fields"])
    assert provider.requests == []
    assert "value" not in response.json()["error"]  # field names only, never the input


def test_return_date_must_be_given(client: TestClient, db: FakeDatabase) -> None:
    body_without = {k: v for k, v in BODY.items() if k != "return_date"}
    assert client.post(URL, json=body_without, headers=auth(db)).status_code == 422


@pytest.mark.parametrize(
    ("handler", "status"),
    [
        (lambda _: httpx.Response(500), 503),
        (lambda _: httpx.Response(401), 502),
        (lambda _: httpx.Response(200, json={"errors": [{"message": "fake"}]}), 502),
        (lambda _: httpx.Response(429, headers={"Retry-After": "30"}), 503),
    ],
)
def test_provider_errors_use_the_shared_convention(
    client: TestClient,
    db: FakeDatabase,
    provider: Provider,
    handler: Callable[[httpx.Request], httpx.Response],
    status: int,
) -> None:
    provider.handler = handler
    response = post(client, db)
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    assert "fake" not in response.text


def test_hidden_policy_sends_no_amount(
    users: UsersService, db: FakeDatabase, provider: Provider
) -> None:
    settings = settings_with(flight_amounts_policy=None)
    app = build(settings, users, flight_observations=service_for(provider, settings))
    with TestClient(app, raise_server_exceptions=False) as test_client:
        data = post(test_client, db).json()
    assert data["amounts_shown"] is False
    (item,) = data["observations"]
    assert item["amount"] is None and item["freshness"] is None
    assert item["observed_at"] is None and item["observed_hours_ago"] is None


def test_switched_off_answers_503_even_with_a_service(
    users: UsersService, db: FakeDatabase, provider: Provider
) -> None:
    on = settings_with()
    app = build(
        settings_with(flight_observations_enabled=None),
        users,
        flight_observations=service_for(provider, on),
    )
    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = post(test_client, db)
    assert response.status_code == 503 and response.json()["error"]["retryable"] is False
    assert provider.requests == []


def test_create_app_builds_no_service_without_a_database(
    users: UsersService, db: FakeDatabase
) -> None:
    app = build(settings_with(database_url=None), users)
    assert app.state.flight_observations is None
    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = post(test_client, db)
    assert response.status_code == 503 and response.json()["error"]["retryable"] is False


def test_create_app_builds_the_service_over_its_own_graphql_budget(
    users: UsersService,
) -> None:
    """With the switch on and a database, ``create_app`` builds the service
    whose client holds a ``PostgresGraphqlBudget`` (never the month-matrix budget). No
    request is made here, so no connection is opened."""
    app = build(settings_with(), users)  # FAKE_SECRETS carry a DATABASE_URL
    service = app.state.flight_observations
    assert isinstance(service, FlightObservationsService)
    budget = service._client._budget  # noqa: SLF001 - wiring check
    assert type(budget) is PostgresGraphqlBudget
    assert not isinstance(budget, PostgresTravelpayoutsBudget)
    assert budget._database is app.state.database  # noqa: SLF001
    off = build(settings_with(flight_observations_enabled=None), users)
    assert off.state.flight_observations is None


def test_the_estimates_endpoint_is_untouched_by_the_switch(
    users: UsersService, db: FakeDatabase
) -> None:
    app = build(settings_with(), users)  # FLIGHTS_ENABLED stays off
    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.post(
            "/api/v1/flights/estimates",
            json={
                "origin": "ZRH",
                "destination": "LHR",
                "selected_date": DEPART,
                "cabin": "economy",
                "one_way": True,
            },
            headers=auth(db),
        )
    assert response.status_code == 503
