"""What the user gets for each kind of GraphQL answer.

Through the endpoint, on made-up answers: an empty list is a normal "no data"; a broken
answer is an error, never "no data"; nothing is retried on its own; no internal field leaves
the backend.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.modules.flights.graphql_schemas import GraphqlFormatError, parse_answer
from tests.test_flights_graphql import (
    BACK_DIRECT,
    FORBIDDEN,
    OUT_DIRECT,
    Provider,
    body,
    keys,
    leg,
    post,
    price,
)
from tests.test_flights_graphql import client as client
from tests.test_flights_graphql import db as db
from tests.test_flights_graphql import provider as provider
from tests.test_flights_graphql import users as users
from tests.test_users import FakeDatabase

BAD_TIME = price(departure_at="23.01.2027 07:05")
NO_LEGS = price(segments=[[{"flight_legs": []}]])
JFK = {"destination": "JFK", "return_date": "2027-01-30"}


# --- B: nothing found -----------------------------------------------------------------------


def test_an_empty_list_is_a_normal_answer_asked_for_once(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    provider.payload = {"data": {"prices": []}}
    for _ in range(3):
        response = post(client, db, **JFK)
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "no_data" and data["observations"] == []
        assert data["trip_type"] == "round_trip"
    assert len(provider.requests) == 1  # no retry; the empty answer is reused as any other


# --- C: a broken answer is an error, never "no data" ----------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"data": None},
        {"data": {}},
        {"data": {"prices": None}},
        {"data": {"prices": {}}},
        {"data": {"prices": "none"}},
        {"errors": [{"message": "secret-text"}], "data": {"prices": []}},
        {"errors": [{"message": "secret-text"}], "data": None},
        {"data": {"prices": [None, None]}},
        {"data": {"prices": ["x", 1, []]}},
        body(BAD_TIME, BAD_TIME),
        body(NO_LEGS),
        body(price(segments={"flight_legs": []})),
        body(BAD_TIME, NO_LEGS, price(value=None)),
    ],
)
def test_a_broken_answer_is_a_502_and_is_not_kept(
    client: TestClient, db: FakeDatabase, provider: Provider, payload: object
) -> None:
    provider.handler = lambda _: httpx.Response(200, json=payload)
    response = post(client, db)
    assert response.status_code == 502
    assert "status" not in response.json() and "secret-text" not in response.text
    assert len(provider.requests) == 1  # one user search, one request
    provider.handler = lambda _: httpx.Response(200, json=body(price()))
    assert post(client, db).json()["status"] == "found"  # the error was not cached


def test_one_readable_record_is_enough_for_an_answer(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    provider.payload = body(BAD_TIME, None, price())
    data = post(client, db).json()
    assert data["status"] == "found" and len(data["observations"]) == 1


def test_a_wholly_unreadable_answer_says_why_by_field_names_only(
    client: TestClient, db: FakeDatabase, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    with pytest.raises(GraphqlFormatError) as caught:
        parse_answer(body(BAD_TIME, BAD_TIME, NO_LEGS))
    assert caught.value.reason == "all_records_rejected"
    assert caught.value.rejected_by == (("departure_at", 2), ("segments", 1))
    provider.payload = body(BAD_TIME, BAD_TIME, NO_LEGS)
    with caplog.at_level(logging.DEBUG):
        post(client, db)
    assert "3 record(s) could not be read (of 3): departure_at=2, segments=1" in caplog.text
    assert "all_records_rejected" in caplog.text and "23.01.2027" not in caplog.text


def _raise(error: type[httpx.TransportError]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error("secret-host.example", request=request)

    return handler


@pytest.mark.parametrize(
    ("handler", "status"),
    [
        (_raise(httpx.ReadTimeout), 504),
        (_raise(httpx.ConnectTimeout), 504),
        (_raise(httpx.ConnectError), 503),
        (_raise(httpx.RemoteProtocolError), 503),
        (lambda _: httpx.Response(200, content=b""), 502),
        (lambda _: httpx.Response(200, content=b"<html>secret-text</html>"), 502),
        (lambda _: httpx.Response(400, json=body()), 502),
    ],
)
def test_transport_failures_are_errors_sent_once(
    client: TestClient,
    db: FakeDatabase,
    provider: Provider,
    handler: Callable[[httpx.Request], httpx.Response],
    status: int,
) -> None:
    provider.handler = handler
    response = post(client, db)
    assert response.status_code == status and len(provider.requests) == 1
    assert "secret" not in response.text and "status" not in response.json()


# --- nothing internal leaves the backend ----------------------------------------------------


def test_no_internal_value_is_sent_or_logged(
    client: TestClient, db: FakeDatabase, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    marked: dict[str, Any] = {
        "ticket_link": "/marker-link",
        "search_id": "marker-search",
        "gate": "marker-gate",
        "main_airline": "marker-airline",
        "trip_duration": 987654,
        "visa_required": True,
    }
    provider.payload = body(
        price(OUT_DIRECT, BACK_DIRECT, **marked),
        price(OUT_DIRECT, BACK_DIRECT, value=11.11, provider="PREDICTED"),
        price(OUT_DIRECT, BACK_DIRECT, value=22.22, provider="marker-provider"),
    )
    with caplog.at_level(logging.DEBUG):
        response = post(client, db, return_date="2027-01-24")
    data = response.json()
    assert data["status"] == "found" and len(data["observations"]) == 1
    assert not keys(data) & FORBIDDEN
    for hidden in ("marker", "987654", "11.11", "22.22", "ORGANIC", "EXTERNAL", "PREDICTED"):
        assert hidden not in response.text
    assert "marker" not in caplog.text and "987654" not in caplog.text


def test_changes_come_from_the_legs(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    legs = [
        leg("ZRH", "CDG", "2027-01-23T07:00:00+01:00", "2027-01-23T08:20:00+01:00"),
        leg("ORY", "LHR", "2027-01-23T11:00:00+01:00", "2027-01-23T11:15:00Z"),
    ]
    provider.payload = body(price(legs, number_of_changes=0))
    (item,) = post(client, db).json()["observations"]
    assert item["outbound"]["connections"] == [
        {
            "arrival_airport": "CDG",
            "departure_airport": "ORY",
            "minutes": 160,
            "airport_change": True,
        }
    ]
