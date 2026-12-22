"""``POST /api/v1/flights/estimates``.

The whole stack runs: session middleware and per-user limit, the flights router,
``FlightsService`` (built by ``FlightsService.from_settings``, the only factory of the
client) with its ``TravelpayoutsClient`` on ``httpx.MockTransport``, and the pure
normalization. Users come from ``UsersService`` over the in-memory database of
``tests/test_users.py``. No network (the root conftest also blocks real requests), no
PostgreSQL.
"""

from __future__ import annotations

import ast
import asyncio
import logging
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import PUBLIC_API_V1_ROUTES
from app.core.config import FLIGHT_AMOUNTS_T1T2_V1, Settings, load_settings
from app.core.errors import PROVIDER_ERROR_RESPONSES, UNLISTED_PROVIDER_ERROR_RESPONSE
from app.main import create_app
from app.modules.auth import SessionTokenService
from app.modules.flights import service as flights_service_module
from app.modules.flights.normalize import EstimateCounts
from app.modules.flights.router import empty_reason
from app.modules.flights.service import FlightsService
from app.modules.trains import router as trains_router_module
from app.modules.users import UsersService
from tests.fakes import FAKE_MARKER, FAKE_SECRETS, FakeFlightsBudget
from tests.test_users import Clock, FakeDatabase

URL = "/api/v1/flights/estimates"
ZURICH = ZoneInfo("Europe/Zurich")
# 2026-12-12 22:30 UTC = 2026-12-12 23:30 in Zurich (UTC+1): the date is the Zurich one.
NOW = int(datetime(2026, 12, 12, 22, 30, tzinfo=ZoneInfo("UTC")).timestamp())
NOW_DT = datetime.fromtimestamp(NOW, UTC)
TODAY = date(2026, 12, 12)
# found_at of rec(): 3 h 11 min 33 s before NOW, so a T1 observation.
FOUND_AT = "2026-12-12T19:18:27Z"
# An observation older than 72 h at NOW: its amount and time are never answered.
STALE_FOUND_AT = "2026-12-06T15:18:27Z"
TTL = 43_200
USER = 3001
TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
MARKET = "ch"  # any accepted value: tests do not choose the product's market
APP_DIR = Path(__file__).resolve().parents[1] / "app"
BODY: dict[str, Any] = {
    "origin": "ZRH",
    "destination": "PAR",
    "selected_date": "2027-01-14",
    "cabin": "economy",
    "one_way": True,
}
# Never in an answer: provider details, diagnostics, secrets.
FORBIDDEN = {
    "trip_class",
    "found_at",
    "actual",
    "gate",
    "market",
    "token",
    "value",
    "received_records",
    "rejected_records",
    "route_mismatch_records",
    "alias_route_records",
    "out_of_month_records",
    "unsupported_trip_class_records",
    "outside_date_window_records",
    "duplicate_date_records",
    "accepted_records",
    "counts",
    "records",
    "origin",
    "destination",
}

tokens = SessionTokenService(FAKE_SECRETS["session_signing_key"], TTL)


def shown(day: str, amount: str, changes: int | None = 1, hours: int = 3) -> dict[str, Any]:
    """A day of an answer with a T1 amount of rec() (found_at FOUND_AT)."""
    return {
        "depart_date": day,
        "amount": amount,
        "number_of_changes": changes,
        "freshness": "t1",
        "observed_at": FOUND_AT,
        "observed_hours_ago": hours,
    }


def without_amount(day: str, changes: int | None = 1) -> dict[str, Any]:
    """A day of an answer whose amount is hidden (policy, age, unknown or future time)."""
    return {
        "depart_date": day,
        "amount": None,
        "number_of_changes": changes,
        "freshness": None,
        "observed_at": None,
        "observed_hours_ago": None,
    }


def rec(day: str, value: Any = 59, **changes: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "depart_date": day,
        "return_date": "",
        "value": value,
        "number_of_changes": 1,
        "found_at": FOUND_AT,
        "actual": True,
        "trip_class": 0,
        "gate": "Example Agency",
        "origin": "ZRH",
        "destination": "PAR",
    }
    record.update(changes)
    return record


class Provider:
    """Mock Travelpayouts endpoint: records requests; answers ``payload`` or ``handler``."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.payload: object = {
            "success": True,
            "data": [rec("2027-01-14", 59), rec("2027-01-15", 64.5, number_of_changes=0)],
            "currency": "chf",
        }
        self.handler: Callable[[httpx.Request], httpx.Response] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.handler is not None:
            return self.handler(request)
        return httpx.Response(200, json=self.payload)


def settings_with(**changes: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "app_env": "test",
        "travelpayouts_marker": FAKE_MARKER,
        "travelpayouts_market": MARKET,
        "flights_enabled": True,
        # The tests of the amounts themselves run with the one value that keeps them;
        # flight_amounts_policy=None drops it: the default, "hidden".
        "flight_amounts_policy": FLIGHT_AMOUNTS_T1T2_V1,
        **FAKE_SECRETS,
    }
    values.update(changes)
    return load_settings(**{k: v for k, v in values.items() if v is not None})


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


def service_for(settings: Settings, provider: Provider) -> FlightsService:
    service = FlightsService.from_settings(
        settings, transport=httpx.MockTransport(provider), budget=FakeFlightsBudget()
    )
    assert service is not None
    return service


def build(settings: Settings, users: UsersService, **kwargs: Any) -> FastAPI:
    return create_app(settings, users=users, clock=lambda: NOW, **kwargs)


@pytest.fixture
def client(users: UsersService, provider: Provider) -> Iterator[TestClient]:
    settings = settings_with()
    app = build(settings, users, flights=service_for(settings, provider))
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def auth(db: FakeDatabase) -> dict[str, str]:
    token = tokens.issue(db.users[USER].id, USER, now=NOW).token
    return {"Authorization": f"Bearer {token}"}


def post(client: TestClient, db: FakeDatabase, **changes: Any) -> httpx.Response:
    body = {k: v for k, v in (BODY | changes).items() if v is not None}
    return client.post(URL, json=body, headers=auth(db))


def keys(value: object) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {name for item in value.values() for name in keys(item)}
    if isinstance(value, list):
        return {name for item in value for name in keys(item)}
    return set()


def error(response: httpx.Response) -> dict[str, Any]:
    return response.json()["error"]  # type: ignore[no-any-return]


# --- registration and protection --------------------------------------------------------


def test_the_endpoint_is_registered(client: TestClient, db: FakeDatabase) -> None:
    assert post(client, db).status_code == 200
    assert client.get(URL, headers=auth(db)).status_code == 405


def test_the_endpoint_is_private() -> None:
    assert ("POST", URL) not in PUBLIC_API_V1_ROUTES


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer fake-not-a-token"}])
def test_without_a_valid_session_nothing_is_asked(
    client: TestClient, provider: Provider, headers: dict[str, str]
) -> None:
    response = client.post(URL, json=BODY, headers=headers)
    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"
    assert provider.requests == []


# --- FLIGHTS_ENABLED --------------------------------------------------------------------


def test_switched_off_by_default() -> None:
    assert load_settings(_env_file=None).flights_enabled is False


def test_switched_off_answers_503_and_builds_no_client(
    users: UsersService, db: FakeDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("no flights service may be built while switched off")

    monkeypatch.setattr(flights_service_module.TravelpayoutsClient, "__init__", refuse)
    monkeypatch.setattr(FlightsService, "from_settings", classmethod(refuse))
    app = build(settings_with(flights_enabled=False), users)
    assert app.state.flights is None
    with TestClient(app, raise_server_exceptions=False) as client:
        for body in (BODY, {"cabin": "first"}):  # the same answer for any body
            response = client.post(URL, json=body, headers=auth(db))
            assert response.status_code == 503
            assert error(response) == {
                "code": "service_unavailable",
                "message_key": "errors.service_unavailable",
                "retryable": False,
            }
            assert response.headers["cache-control"] == "no-store"


def test_switched_off_ignores_an_injected_service(
    users: UsersService, db: FakeDatabase, provider: Provider
) -> None:
    settings = settings_with()
    app = build(
        settings_with(flights_enabled=False), users, flights=service_for(settings, provider)
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post(URL, json=BODY, headers=auth(db)).status_code == 503
    assert provider.requests == []


@pytest.mark.parametrize(
    "changes",
    [
        {"travelpayouts_market": None},
        {"travelpayouts_market": "fr"},  # not the project's market: no fallback
        {"travelpayouts_api_token": None},
    ],
)
def test_switched_on_without_a_usable_configuration_answers_503(
    users: UsersService, db: FakeDatabase, changes: dict[str, Any]
) -> None:
    app = build(settings_with(**changes), users)
    assert app.state.flights is None
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(URL, json=BODY, headers=auth(db))
    assert response.status_code == 503
    assert error(response)["code"] == "service_unavailable"
    assert error(response)["retryable"] is False
    assert response.headers["cache-control"] == "no-store"


def test_a_service_built_by_the_app_is_closed_on_shutdown(users: UsersService) -> None:
    app = build(settings_with(), users)
    service: FlightsService = app.state.flights
    assert service is not None
    with TestClient(app):
        assert not service._client.is_closed
    assert service._client.is_closed


def test_switched_on_the_app_builds_no_connection_by_itself(users: UsersService) -> None:
    """Building and closing the app sends nothing (any request would hit the root
    conftest's network guard)."""
    with TestClient(build(settings_with(), users)):
        pass


# --- successful answers -----------------------------------------------------------------


def test_an_estimate_for_the_chosen_day(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    response = post(client, db)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "price_kind": "cached_estimate",
        "currency": "CHF",
        "selected_date": "2027-01-14",
        "unsupported_reason": None,
        "amounts_shown": True,
        "selected": shown("2027-01-14", "59"),
        "other_dates": [shown("2027-01-15", "64.5", changes=0)],
    }
    assert len(provider.requests) == 1
    params = provider.requests[0].url.params
    assert params["month"] == "2027-01-01" and params["one_way"] == "true"
    assert params["market"] == MARKET and "trip_duration" not in params


def test_no_estimate_for_the_chosen_day_but_other_days(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    provider.payload = {"success": True, "data": [rec("2027-01-13", 61)], "currency": "chf"}
    answer = post(client, db).json()
    assert answer["selected"] is None
    assert answer["other_dates"] == [shown("2027-01-13", "61")]


def test_an_empty_answer_is_200_without_estimates(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    provider.payload = {"success": True, "data": [], "currency": "chf"}
    response = post(client, db)
    assert response.status_code == 200
    answer = response.json()
    assert answer["selected"] is None and answer["other_dates"] == []
    assert answer["unsupported_reason"] is None


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"cabin": "business"}, "unsupported_cabin"),
        ({"one_way": False}, "unsupported_trip_type"),
        ({"cabin": "business", "one_way": False}, "unsupported_cabin"),
    ],
)
def test_unsupported_modes_are_200_without_a_provider_call(
    client: TestClient, db: FakeDatabase, provider: Provider, changes: dict[str, Any], reason: str
) -> None:
    response = post(client, db, **changes)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    answer = response.json()
    assert answer["unsupported_reason"] == reason
    assert answer["selected"] is None and answer["other_dates"] == []
    assert provider.requests == []


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (59, "59"),
        (72.5, "72.5"),
        (0.1, "0.1"),
        (1e-05, "0.00001"),
        (9999.99, "9999.99"),
        (10000, "10000"),
        (10000.0, "10000.0"),
    ],
)
def test_amount_is_an_exact_decimal_string(
    client: TestClient, db: FakeDatabase, provider: Provider, value: Any, text: str
) -> None:
    provider.payload = {"success": True, "data": [rec("2027-01-14", value)], "currency": "chf"}
    amount = post(client, db).json()["selected"]["amount"]
    assert amount == text and isinstance(amount, str)


@pytest.mark.parametrize("value", [0, -5, 10000.01, 1e300])
def test_an_out_of_range_value_is_never_answered(
    client: TestClient, db: FakeDatabase, provider: Provider, value: Any
) -> None:
    provider.payload = {
        "success": True,
        "data": [rec("2027-01-14", value), rec("2027-01-15", 61)],
        "currency": "chf",
    }
    response = post(client, db)
    assert response.status_code == 200
    answer = response.json()
    assert answer["selected"] is None
    assert answer["other_dates"] == [shown("2027-01-15", "61")]
    assert not keys(answer) & FORBIDDEN


def test_only_out_of_range_values_are_a_provider_error(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    provider.payload = {"success": True, "data": [rec("2027-01-14", 0)], "currency": "chf"}
    response = post(client, db)
    assert response.status_code == 502 and error(response)["code"] == "provider_error"


def test_no_provider_detail_or_diagnostic_reaches_the_answer(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    provider.payload = {
        "success": True,
        "data": [
            rec("2027-01-14", gate="Very Special Gate"),
            rec("2027-01-15", trip_class=1),
            rec("2027-01-16", origin="EAP"),
            rec("2027-02-01"),
            rec("2027-01-17", value="bad"),
            rec("2027-01-18", 4321.5, found_at=STALE_FOUND_AT),  # expired: no amount, no time
        ],
        "currency": "chf",
    }
    response = post(client, db)
    assert not keys(response.json()) & FORBIDDEN
    text = response.text
    for fragment in ("Very Special Gate", "Example Agency", "2026-12-06", "4321.5", TOKEN, "EAP"):
        assert fragment not in text
    # "ch" is part of ordinary words ("cached"): the market never appears as a JSON value.
    assert f'"{MARKET}"' not in text and "market" not in text


def test_an_eap_record_answers_bsl_without_showing_the_code(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    # For a requested BSL an EAP record is used; the code never leaves.
    provider.payload = {
        "success": True,
        "data": [
            rec("2027-01-14", 61, origin="EAP", destination="VIE"),
            rec("2027-01-15", 62, origin="MLH", destination="VIE"),  # not approved
        ],
        "currency": "chf",
    }
    response = post(client, db, origin="BSL", destination="VIE")
    assert response.status_code == 200
    answer = response.json()
    assert answer["selected"] == shown("2027-01-14", "61")
    assert answer["other_dates"] == []  # MLH: another route
    assert not keys(answer) & FORBIDDEN
    assert "EAP" not in response.text and "MLH" not in response.text
    (request,) = provider.requests
    assert request.url.params["origin"] == "BSL"


@pytest.mark.parametrize(
    "found_at", ["9999-12-31T23:59:59-01:00", "0001-01-01T00:30:00+01:00"], ids=["minus", "plus"]
)
def test_an_edge_found_at_is_not_an_internal_error(
    client: TestClient, db: FakeDatabase, provider: Provider, found_at: str
) -> None:
    # One record whose found_at has no UTC instant is left out; the rest is
    # answered. Only such records: 502 provider_error, never 500 internal_error.
    provider.payload = {
        "success": True,
        "data": [rec("2027-01-14", 61, found_at=found_at), rec("2027-01-15", 62)],
        "currency": "chf",
    }
    response = post(client, db)
    assert response.status_code == 200
    answer = response.json()
    assert answer["selected"] is None  # the edge record: no estimate for the chosen day
    assert answer["other_dates"] == [shown("2027-01-15", "62")]
    assert found_at not in response.text
    provider.payload = {
        "success": True,
        "data": [rec("2027-01-14", found_at=found_at), rec("2027-01-15", found_at=found_at)],
        "currency": "chf",
    }
    response = post(client, db, selected_date="2027-02-14")  # another month: not cached
    assert response.status_code == 502 and error(response)["code"] == "provider_error"
    assert len(provider.requests) == 2


# --- gate -----------------------------------------------------------------


def test_records_without_gate_never_reach_the_answer(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    no_gate = rec("2027-01-16", 3)
    del no_gate["gate"]
    provider.payload = {
        "success": True,
        "data": [
            rec("2027-01-14", 10, gate=""),  # cheaper, chosen day, no gate
            rec("2027-01-14", 59),
            rec("2027-01-15", 2, gate=None),
            no_gate,
            rec("2027-01-17", 4, gate="   "),
            rec("2027-01-18", 70),
        ],
        "currency": "chf",
    }
    response = post(client, db)
    assert response.status_code == 200
    body = response.json()
    assert body["selected"] == shown("2027-01-14", "59")
    assert [d["depart_date"] for d in body["other_dates"]] == ["2027-01-18"]
    assert {d["amount"] for d in body["other_dates"]} == {"70"}


def test_an_answer_of_only_records_without_gate_is_an_empty_200(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    provider.payload = {
        "success": True,
        "data": [rec("2027-01-14", gate=""), rec("2027-01-15", gate=None)],
        "currency": "chf",
    }
    response = post(client, db)
    assert response.status_code == 200
    body = response.json()
    assert body["selected"] is None and body["other_dates"] == []
    assert body["price_kind"] == "cached_estimate" and body["unsupported_reason"] is None


# --- dates (Europe/Zurich) --------------------------------------------------------------


def test_today_in_zurich_is_accepted(client: TestClient, db: FakeDatabase) -> None:
    # At NOW it is already 2026-12-12 in Zurich while UTC is also 2026-12-12; both edges
    # are covered by the window tests below.
    assert post(client, db, selected_date=TODAY.isoformat()).status_code == 200


def test_today_plus_365_days_is_accepted(client: TestClient, db: FakeDatabase) -> None:
    last = TODAY + timedelta(days=365)
    assert post(client, db, selected_date=last.isoformat()).status_code == 200


@pytest.mark.parametrize("day", [TODAY - timedelta(days=1), TODAY + timedelta(days=366)])
def test_dates_outside_the_window_are_refused(
    client: TestClient, db: FakeDatabase, provider: Provider, day: date
) -> None:
    response = post(client, db, selected_date=day.isoformat())
    assert response.status_code == 422
    assert error(response)["code"] == "validation_error"
    assert error(response)["fields"] == ["body.selected_date"]
    assert day.isoformat() not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert provider.requests == []


def test_today_is_the_zurich_date_not_the_utc_one(
    users: UsersService, db: FakeDatabase, provider: Provider
) -> None:
    # 2026-12-12 23:30 UTC is already 2026-12-13 in Zurich: the 12th is in the past there.
    late = int(datetime(2026, 12, 12, 23, 30, tzinfo=ZoneInfo("UTC")).timestamp())
    settings = settings_with()
    app = create_app(
        settings, users=users, clock=lambda: late, flights=service_for(settings, provider)
    )
    token = tokens.issue(db.users[USER].id, USER, now=late).token
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app, raise_server_exceptions=False) as client:
        refused = client.post(URL, json=BODY | {"selected_date": "2026-12-12"}, headers=headers)
        accepted = client.post(URL, json=BODY | {"selected_date": "2026-12-13"}, headers=headers)
    assert refused.status_code == 422 and accepted.status_code == 200


def test_other_dates_use_the_zurich_day_of_the_request(
    users: UsersService, db: FakeDatabase, provider: Provider
) -> None:
    # 2026-12-12 23:30 UTC is already 2026-12-13 in Zurich: the 12th is past there and
    # left out of the other days, the 13th (today) stays; the chosen 20th is "selected".
    late = int(datetime(2026, 12, 12, 23, 30, tzinfo=ZoneInfo("UTC")).timestamp())
    provider.payload = {
        "success": True,
        "data": [
            rec("2026-12-25", 70),
            rec("2026-12-12", 40),
            rec("2026-12-05", 30),
            rec("2026-12-20", 59),
            rec("2026-12-13", 64.5),
        ],
        "currency": "chf",
    }
    settings = settings_with()
    app = create_app(
        settings, users=users, clock=lambda: late, flights=service_for(settings, provider)
    )
    token = tokens.issue(db.users[USER].id, USER, now=late).token
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(URL, json=BODY | {"selected_date": "2026-12-20"}, headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["selected"] == shown("2026-12-20", "59", hours=4)  # 23:30 − 19:18:27
    assert [day["depart_date"] for day in body["other_dates"]] == ["2026-12-13", "2026-12-25"]
    assert "outside_date_window" not in response.text


# --- input validation -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"origin": "zrh"}, "body.origin"),
        ({"origin": "ZR"}, "body.origin"),
        ({"destination": "PARX"}, "body.destination"),
        ({"destination": 123}, "body.destination"),
        ({"selected_date": "14.01.2027"}, "body.selected_date"),
        ({"selected_date": "2027-02-30"}, "body.selected_date"),
        ({"selected_date": 1800000000}, "body.selected_date"),
        ({"selected_date": "2027-01-14T00:00:00"}, "body.selected_date"),
        ({"cabin": "first"}, "body.cabin"),
        ({"one_way": "true"}, "body.one_way"),
        ({"one_way": 1}, "body.one_way"),
        ({"passengers": 2}, "body.passengers"),
        ({"market": "fr"}, "body.market"),
        ({"market": "ch"}, "body.market"),  # the Mini App can never set the market
    ],
)
def test_invalid_input_is_refused_without_echo(
    client: TestClient, db: FakeDatabase, provider: Provider, changes: dict[str, Any], field: str
) -> None:
    response = post(client, db, **changes)
    assert response.status_code == 422
    assert error(response)["code"] == "validation_error"
    assert field in error(response)["fields"]
    assert response.headers["cache-control"] == "no-store"
    assert provider.requests == []


@pytest.mark.parametrize("missing", sorted(BODY))
def test_every_field_is_required(
    client: TestClient, db: FakeDatabase, provider: Provider, missing: str
) -> None:
    body = {k: v for k, v in BODY.items() if k != missing}
    response = client.post(URL, json=body, headers=auth(db))
    assert response.status_code == 422 and provider.requests == []


def test_same_origin_and_destination_are_refused(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    response = post(client, db, destination="ZRH")
    assert response.status_code == 422
    assert error(response)["fields"] == ["body.destination"]
    assert provider.requests == []


# --- provider failures ------------------------------------------------------------------


def _raise(exc: Exception) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


@pytest.mark.parametrize(
    ("handler", "status", "code", "retryable"),
    [
        (_raise(httpx.ReadTimeout("t")), 504, "provider_timeout", True),
        (lambda r: httpx.Response(429), 503, "provider_busy", True),
        (lambda r: httpx.Response(503), 503, "provider_unavailable", True),
        (_raise(httpx.ConnectError("c")), 503, "provider_unavailable", True),
        (lambda r: httpx.Response(401), 502, "provider_error", False),
        (lambda r: httpx.Response(403), 502, "provider_error", False),
        (lambda r: httpx.Response(200, content=b"{not json"), 502, "provider_error", False),
        (
            lambda r: httpx.Response(
                200, json={"success": True, "data": [rec("2027-01-14", "x")], "currency": "chf"}
            ),
            502,
            "provider_error",
            False,
        ),
    ],
)
def test_provider_failures_use_the_shared_convention(
    client: TestClient,
    db: FakeDatabase,
    provider: Provider,
    handler: Callable[[httpx.Request], httpx.Response],
    status: int,
    code: str,
    retryable: bool,
) -> None:
    provider.handler = handler
    response = post(client, db)
    assert response.status_code == status
    assert error(response) == {
        "code": code,
        "message_key": f"errors.{code}",
        "retryable": retryable,
    }
    assert response.headers["cache-control"] == "no-store"
    assert len(provider.requests) == 1  # no retry
    assert TOKEN not in response.text


def test_provider_429_passes_retry_after(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    provider.handler = lambda r: httpx.Response(429, headers={"Retry-After": "30"})
    response = post(client, db)
    assert response.status_code == 503 and response.headers["retry-after"] == "30"


def test_a_repeated_search_is_answered_from_the_estimates_cache(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    """The same search again (and another day of the month) sends nothing."""
    first = post(client, db)
    second = post(client, db)
    other_day = post(client, db, selected_date="2027-01-15")
    assert first.status_code == second.status_code == other_day.status_code == 200
    assert first.json() == second.json()
    assert other_day.json()["selected"]["depart_date"] == "2027-01-15"
    assert len(provider.requests) == 1


def test_a_provider_failure_is_not_cached_by_the_endpoint(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    provider.handler = lambda r: httpx.Response(500)
    assert post(client, db).status_code == 503
    provider.handler = None
    response = post(client, db)
    assert response.status_code == 200 and response.json()["selected"] is not None
    assert len(provider.requests) == 2


def test_the_shared_table_matches_the_trains_convention() -> None:
    """The flights router uses app.core.errors; trains keeps its own table (unchanged):
    both must give every provider error the same answer."""
    assert tuple(PROVIDER_ERROR_RESPONSES) == tuple(trains_router_module._PROVIDER_ERRORS)
    assert UNLISTED_PROVIDER_ERROR_RESPONSE == trains_router_module._UNLISTED_PROVIDER_ERROR


def test_server_errors_are_no_store_as_well(
    client: TestClient, db: FakeDatabase, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(FlightsService, "estimate", broken)
    response = post(client, db)
    assert response.status_code == 500
    assert response.headers["cache-control"] == "no-store"
    assert "boom" not in response.text


def test_other_paths_keep_their_cache_policy(client: TestClient) -> None:
    assert client.get("/health").headers.get("cache-control") != "no-store"


# --- architecture: the router reaches only FlightsService.estimate ---------------------


def _attribute_uses(path: Path, name: str) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node.lineno
        for node in ast.walk(tree)
        if (isinstance(node, ast.Attribute) and node.attr == name)
        or (isinstance(node, ast.Name) and node.id == name)
        or (isinstance(node, ast.Constant) and node.value == name)
    ]


@pytest.mark.parametrize("name", ["month_matrix", "_month_matrix"])
def test_only_the_service_and_client_use_month_matrix(name: str) -> None:
    """The raw ``month_matrix`` result (with value, gate, found_at, actual, ...) is used
    only by the flights service and client; every other module of ``app/`` — the router
    included — goes through ``FlightsService.estimate``. The service's own method is
    private (``_month_matrix``) and is checked by name too."""
    allowed = {
        APP_DIR / "modules" / "flights" / "service.py",
        APP_DIR / "modules" / "flights" / "client.py",
    }
    found = {
        str(path.relative_to(APP_DIR)): lines
        for path in APP_DIR.rglob("*.py")
        if path not in allowed and (lines := _attribute_uses(path, name))
    }
    assert found == {}, "use FlightsService.estimate, never month_matrix, outside the service"


def test_the_service_offers_no_raw_answer_publicly() -> None:
    """The public surface of FlightsService is exactly this; a raw
    month-matrix answer (with amounts) is reachable only through a private name."""
    public = {name for name in vars(FlightsService) if not name.startswith("_")}
    assert public == {"from_settings", "amounts_shown", "market", "aclose", "estimate"}
    assert not hasattr(FlightsService, "month_matrix")
    assert callable(FlightsService._month_matrix)


def test_the_router_imports_no_low_level_flights_module() -> None:
    tree = ast.parse((APP_DIR / "modules" / "flights" / "router.py").read_text("utf-8"))
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    for module in ("app.modules.flights.client", "httpx"):
        assert module not in imported
    assert "estimate" in {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}


def test_the_checker_finds_a_bypass(tmp_path: Path) -> None:
    sample = tmp_path / "router.py"
    sample.write_text("async def f(s, q):\n    return await s.month_matrix(q)\n", "utf-8")
    assert _attribute_uses(sample, "month_matrix") == [2]
    sample.write_text("async def f(s):\n    return await s.estimate()\n", "utf-8")
    assert _attribute_uses(sample, "month_matrix") == []


# --- FLIGHT_AMOUNTS_POLICY ------------------------------------------------
# Separate from FLIGHTS_ENABLED: the search keeps working, only the amounts are hidden.
# Distinct amounts, so that a leak would show up in the text of an answer.
HIDDEN_DATA = [rec("2027-01-14", 4321.5), rec("2027-01-20", 987, number_of_changes=0)]
HIDDEN_AMOUNT_TEXTS = ("4321.5", "987")


def _policy_settings(**changes: Any) -> Settings:
    return settings_with(**({"flight_amounts_policy": None} | changes))  # None: the default


def _walk(value: object) -> Iterator[object]:
    """Every value inside a result of the service (dataclasses, tuples)."""
    yield value
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk(item)
    elif hasattr(value, "__dataclass_fields__"):
        for name in value.__dataclass_fields__:  # type: ignore[union-attr]
            yield from _walk(getattr(value, name))


def _estimate(service: FlightsService, **changes: Any) -> Any:
    args: dict[str, Any] = {
        "origin": "ZRH",
        "destination": "PAR",
        "selected_date": date(2027, 1, 14),
        "cabin": "economy",
        "one_way": True,
        "today": TODAY,
        "now": NOW_DT,
        **changes,
    }

    async def main() -> Any:
        async with service:
            return await service.estimate(**args)

    return asyncio.run(main())


def test_the_amounts_policy_is_hidden_by_default() -> None:
    assert load_settings(_env_file=None).flight_amounts_policy == "hidden"
    assert _policy_settings().flight_amounts_policy == "hidden"


@pytest.mark.parametrize(
    "value",
    ["", "hidden", "true", "True", "1", "yes", "on", "shown", "T1T2-V1", " t1t2-v1",
     "t1t2-v1 ", "t1t2_v1", "t1t2-v2", "t1t2", "t1t2-v1\n"],
)  # fmt: skip
def test_any_other_value_of_the_policy_means_hidden(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("FLIGHT_AMOUNTS_POLICY", value)
    assert load_settings(_env_file=None).flight_amounts_policy == "hidden"
    assert _policy_settings(flight_amounts_policy=value).flight_amounts_policy == "hidden"


@pytest.mark.parametrize("value", [True, 1, None, ["t1t2-v1"]])
def test_a_value_of_another_type_means_hidden(value: object) -> None:
    built = load_settings(_env_file=None, flight_amounts_policy=value)
    assert built.flight_amounts_policy == "hidden"


def test_only_the_exact_value_keeps_the_amounts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLIGHT_AMOUNTS_POLICY", "t1t2-v1")
    assert load_settings(_env_file=None).flight_amounts_policy == "t1t2-v1"


def test_the_env_example_keeps_the_policy_hidden() -> None:
    example = (APP_DIR.parents[1] / ".env.example").read_text(encoding="utf-8")
    assert "# FLIGHT_AMOUNTS_POLICY=hidden\n" in example
    assert "\nFLIGHT_AMOUNTS_POLICY=" not in example  # never set in the template


def test_the_service_hides_every_amount_when_called_directly(provider: Provider) -> None:
    """No router: a direct call of FlightsService.estimate (any future consumer)."""
    provider.payload = {"success": True, "currency": "chf", "data": HIDDEN_DATA}
    estimate = _estimate(service_for(_policy_settings(), provider))
    assert len(provider.requests) == 1  # the search itself still runs
    assert estimate.selected is not None
    assert estimate.selected.depart_date == date(2027, 1, 14)
    assert estimate.selected.amount is None
    assert [(d.depart_date, d.amount, d.number_of_changes) for d in estimate.other_dates] == [
        (date(2027, 1, 20), None, 0)
    ]
    assert not any(isinstance(item, (Decimal, float)) for item in _walk(estimate))
    assert estimate.counts.accepted_records == 2
    assert estimate.price_kind == "cached_estimate" and estimate.currency == "CHF"


def test_the_service_keeps_the_amounts_only_with_the_exact_value(provider: Provider) -> None:
    provider.payload = {"success": True, "currency": "chf", "data": HIDDEN_DATA}
    hidden = _estimate(service_for(_policy_settings(), provider))
    shown = _estimate(service_for(settings_with(), provider))  # t1t2-v1
    assert shown.selected.amount == Decimal("4321.5")
    assert [d.amount for d in shown.other_dates] == [Decimal(987)]
    # Everything but the amounts is the same.
    assert hidden.counts == shown.counts
    assert hidden.selected_date == shown.selected_date
    assert [d.depart_date for d in hidden.other_dates] == [d.depart_date for d in shown.other_dates]


def test_a_service_built_without_a_policy_hides_the_amounts(provider: Provider) -> None:
    provider.payload = {"success": True, "currency": "chf", "data": HIDDEN_DATA}
    built = service_for(settings_with(), provider)
    bare = FlightsService(built._client)  # no amounts_policy given
    assert bare.amounts_shown is False
    estimate = _estimate(bare)
    assert estimate.selected.amount is None
    assert all(d.amount is None for d in estimate.other_dates)


@pytest.mark.parametrize("shown", [1, "true", "t1t2-v1", None])
def test_apply_amounts_policy_keeps_amounts_only_for_true(provider: Provider, shown: Any) -> None:
    provider.payload = {"success": True, "currency": "chf", "data": HIDDEN_DATA}
    estimate = _estimate(service_for(settings_with(), provider))
    hidden = flights_service_module.apply_amounts_policy(estimate, shown=shown, now=NOW_DT)
    assert hidden.selected.amount is None
    assert all(d.amount is None and d.found_at is None for d in hidden.other_dates)
    kept = flights_service_module.apply_amounts_policy(estimate, shown=True, now=NOW_DT)
    assert kept == estimate and kept.selected.amount == Decimal("4321.5")
    # True without the backend's time keeps nothing either.
    assert flights_service_module.apply_amounts_policy(estimate, shown=True).selected.amount is None


@pytest.mark.parametrize("changes", [{"cabin": "business"}, {"one_way": False}])
def test_unsupported_modes_are_unchanged_with_hidden_amounts(
    provider: Provider, changes: dict[str, Any]
) -> None:
    estimate = _estimate(service_for(_policy_settings(), provider), **changes)
    assert estimate.unsupported_reason is not None
    assert estimate.selected is None and estimate.other_dates == ()
    assert provider.requests == []


def _hidden_client(users: UsersService, provider: Provider) -> TestClient:
    settings = _policy_settings()
    app = build(settings, users, flights=service_for(settings, provider))
    return TestClient(app, raise_server_exceptions=False)


def test_the_api_answers_null_amounts_by_default(
    users: UsersService, db: FakeDatabase, provider: Provider
) -> None:
    provider.payload = {"success": True, "currency": "chf", "data": HIDDEN_DATA}
    with _hidden_client(users, provider) as client:
        response = post(client, db)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "price_kind": "cached_estimate",
        "currency": "CHF",
        "selected_date": "2027-01-14",
        "unsupported_reason": None,
        "amounts_shown": False,
        "selected": without_amount("2027-01-14"),
        "other_dates": [without_amount("2027-01-20", changes=0)],
    }
    # JSON null, never removed, "", 0 or another stand-in; no amount in the text at all.
    assert '"amount":null' in response.text.replace(" ", "")
    for text in HIDDEN_AMOUNT_TEXTS:
        assert text not in response.text
    assert keys(response.json()) & FORBIDDEN == set()


def test_the_api_keeps_the_answer_shape_without_estimates(
    users: UsersService, db: FakeDatabase, provider: Provider
) -> None:
    provider.payload = {"success": True, "currency": "chf", "data": []}
    with _hidden_client(users, provider) as client:
        empty = post(client, db)
        unsupported = post(client, db, cabin="business")
    assert empty.status_code == 200
    assert empty.json()["selected"] is None and empty.json()["other_dates"] == []
    assert unsupported.status_code == 200
    assert unsupported.json()["unsupported_reason"] == "unsupported_cabin"
    assert unsupported.json()["selected"] is None and unsupported.json()["other_dates"] == []


def test_the_policy_does_not_switch_the_search_on(users: UsersService, db: FakeDatabase) -> None:
    """FLIGHTS_ENABLED still decides alone whether there is a search at all."""
    for policy in (FLIGHT_AMOUNTS_T1T2_V1, None):
        settings = settings_with(flights_enabled=False, flight_amounts_policy=policy)
        app = build(settings, users)
        assert app.state.flights is None
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.post(URL, json=BODY, headers=auth(db))
        assert response.status_code == 503
        assert error(response)["code"] == "service_unavailable"


def test_the_app_builds_the_service_with_the_configured_policy(users: UsersService) -> None:
    assert build(_policy_settings(), users).state.flights.amounts_shown is False
    assert build(settings_with(), users).state.flights.amounts_shown is True


def test_every_return_of_estimate_goes_through_the_policy() -> None:
    """The one control point: each ``return`` of ``FlightsService.estimate`` is
    ``self._with_policy(...)``, and only the service runs the normalization in ``app/``."""
    tree = ast.parse((APP_DIR / "modules" / "flights" / "service.py").read_text("utf-8"))
    service = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "FlightsService"
    )
    estimate = next(
        node
        for node in service.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "estimate"
    )
    returns = [node for node in ast.walk(estimate) if isinstance(node, ast.Return)]
    assert returns
    for node in returns:
        call = node.value
        assert isinstance(call, ast.Call)
        assert isinstance(call.func, ast.Attribute) and call.func.attr == "_with_policy"
    allowed = {
        APP_DIR / "modules" / "flights" / "service.py",
        APP_DIR / "modules" / "flights" / "normalize.py",
    }
    found = {
        str(path.relative_to(APP_DIR)): lines
        for path in APP_DIR.rglob("*.py")
        if path not in allowed and (lines := _attribute_uses(path, "normalize_month_matrix"))
    }
    assert found == {}


# --- Freshness T1/T2 -------------------------------------------------------
# NOW is 2026-12-12 22:30 UTC (the app's clock). Distinct amounts, so a leak would show.


def _at(hours: float) -> str:
    moment = NOW_DT - timedelta(hours=hours)
    return moment.isoformat().replace("+00:00", "Z")


def test_the_api_answers_only_t1_and_t2_amounts_with_their_time(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    provider.payload = {
        "success": True,
        "currency": "chf",
        "data": [
            rec("2027-01-14", 125, found_at=_at(24)),  # t1 (bound)
            rec("2027-01-15", 236, found_at=_at(24 + 1 / 3600)),  # t2, just above 24 h
            rec("2027-01-16", 347, found_at=_at(72)),  # t2 (bound)
            rec("2027-01-17", 458, found_at=_at(72 + 1 / 3600)),  # expired
            rec("2027-01-18", 569, found_at=_at(-1)),  # future
            rec("2027-01-19", 671, found_at=None),  # unknown
            rec("2027-01-20", 782, found_at="2026-12-12T00:00:00Z"),  # unknown (midnight)
        ],
    }
    response = post(client, db)
    assert response.status_code == 200
    body = response.json()
    assert body["amounts_shown"] is True
    assert body["selected"] == {
        "depart_date": "2027-01-14",
        "amount": "125",
        "number_of_changes": 1,
        "freshness": "t1",
        "observed_at": "2026-12-11T22:30:00Z",
        "observed_hours_ago": 24,
    }
    others = {d["depart_date"]: d for d in body["other_dates"]}
    assert others["2027-01-15"] == {
        "depart_date": "2027-01-15",
        "amount": "236",
        "number_of_changes": 1,
        "freshness": "t2",
        "observed_at": "2026-12-11T22:29:59Z",
        "observed_hours_ago": 24,  # display rounds down; the class did not
    }
    assert others["2027-01-16"]["freshness"] == "t2"
    assert others["2027-01-16"]["observed_hours_ago"] == 72
    for day in ("2027-01-17", "2027-01-18", "2027-01-19", "2027-01-20"):
        assert others[day] == without_amount(day)
    for leaked in ("458", "569", "671", "782", "2026-12-09T22:29", "2026-12-12T23:30"):
        assert leaked not in response.text
    assert "found_at" not in response.text and "actual" not in response.text


def test_all_amounts_too_old_is_a_200_without_amounts(
    client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    provider.payload = {
        "success": True,
        "currency": "chf",
        "data": [
            rec("2027-01-14", 125, found_at=_at(100)),
            rec("2027-01-15", 90, found_at=_at(80)),
        ],
    }
    response = post(client, db)
    assert response.status_code == 200
    body = response.json()
    assert body["amounts_shown"] is True  # the policy shows amounts; none is recent enough
    assert body["selected"] == without_amount("2027-01-14")
    assert body["other_dates"] == [without_amount("2027-01-15")]
    assert "125" not in response.text and '"90"' not in response.text


@pytest.mark.parametrize("actual", [True, False, None])
def test_actual_never_decides_what_the_api_shows(
    client: TestClient, db: FakeDatabase, provider: Provider, actual: bool | None
) -> None:
    provider.payload = {
        "success": True,
        "currency": "chf",
        "data": [
            rec("2027-01-14", 125, actual=actual),  # fresh
            rec("2027-01-15", 90, actual=actual, found_at=_at(200)),  # old
        ],
    }
    body = post(client, db).json()
    assert body["selected"]["amount"] == "125" and body["selected"]["freshness"] == "t1"
    assert body["other_dates"] == [without_amount("2027-01-15")]


def test_the_age_comes_from_the_backend_clock(
    users: UsersService, db: FakeDatabase, provider: Provider
) -> None:
    """The same answer, the app's clock 50 h later: T1 becomes T2; 70 h later still, the
    amount is gone. Nothing of the request (no device time) is used."""
    settings = settings_with()
    results = []
    for shift in (0, 50 * 3600, 120 * 3600):
        later = NOW + shift
        app = create_app(
            settings, users=users, clock=lambda later=later: later,
            flights=service_for(settings, provider),
        )  # fmt: skip
        token = tokens.issue(db.users[USER].id, USER, now=later).token
        with TestClient(app, raise_server_exceptions=False) as test_client:
            response = test_client.post(
                URL, json=BODY, headers={"Authorization": f"Bearer {token}"}
            )
        results.append(response.json()["selected"])
    assert [r["freshness"] for r in results] == ["t1", "t2", None]
    assert [r["amount"] for r in results] == ["59", "59", None]
    assert [r["observed_hours_ago"] for r in results] == [3, 53, None]


@pytest.mark.parametrize(
    "extra",
    [
        {"amounts_policy": "t1t2-v1"},
        {"flight_amounts_policy": "t1t2-v1"},
        {"now": "2026-12-06T16:00:00Z"},
        {"show_amounts": True},
    ],
)
def test_the_client_cannot_switch_amounts_on_or_set_the_time(
    users: UsersService, db: FakeDatabase, provider: Provider, extra: dict[str, Any]
) -> None:
    provider.payload = {"success": True, "currency": "chf", "data": HIDDEN_DATA}
    with _hidden_client(users, provider) as client:
        refused = client.post(URL, json=BODY | extra, headers=auth(db))
        plain = post(client, db)
    assert refused.status_code == 422
    assert provider.requests and len(provider.requests) == 1  # only the plain request
    assert plain.json()["amounts_shown"] is False
    for text in HIDDEN_AMOUNT_TEXTS:
        assert text not in refused.text and text not in plain.text


# --- diagnostic counts in the log -------------------------------------------

COUNTS_LOGGER = "app.modules.flights.router"


def counts_logged(caplog: pytest.LogCaptureFixture) -> list[dict[str, str]]:
    """The fields of every counts line of the router, as ``name=value`` pairs."""
    lines = [
        r.getMessage()
        for r in caplog.records
        if r.name == COUNTS_LOGGER and r.getMessage().startswith("Flight estimates counts:")
    ]
    return [
        dict(pair.split("=", 1) for pair in line.removeprefix("Flight estimates counts:").split())
        for line in lines
    ]


def expected_counts(**changes: int | str) -> dict[str, str]:
    values: dict[str, int | str] = {
        "received": 0,
        "unreadable": 0,
        "missing_gate": 0,
        "route_mismatch": 0,
        "alias_route": 0,
        "out_of_month": 0,
        "unsupported_trip_class": 0,
        "outside_date_window": 0,
        "duplicate_date": 0,
        "accepted": 0,
        "selected_day": "no",
        "other_dates": 0,
        "empty_reason": "-",
    }
    values.update(changes)
    return {name: str(value) for name, value in values.items()}


LEFT_OUT_FIELDS = (
    "unreadable",
    "missing_gate",
    "route_mismatch",
    "out_of_month",
    "unsupported_trip_class",
    "outside_date_window",
    "duplicate_date",
)


@pytest.mark.parametrize(
    ("data", "counts"),
    [
        pytest.param(
            [rec("2027-01-14", 59), rec("2027-01-15", 64.5)],
            expected_counts(received=2, accepted=2, selected_day="yes", other_dates=1),
            id="every-record-has-a-gate",
        ),
        pytest.param(
            [rec("2027-01-14", gate=""), rec("2027-01-15", gate=None), rec("2027-01-16", gate=" ")],
            expected_counts(received=3, missing_gate=3, empty_reason="missing_gate"),
            id="no-record-has-a-gate",
        ),
        pytest.param(
            [rec("2027-01-14"), rec("2027-01-15", gate=""), rec("2027-01-16", gate=None)],
            expected_counts(received=3, missing_gate=2, accepted=1, selected_day="yes"),
            id="some-records-without-gate",
        ),
        pytest.param(
            [rec("2027-01-14", origin="GVA"), rec("2027-01-15", destination="CDG")],
            expected_counts(received=2, route_mismatch=2, empty_reason="route_mismatch"),
            id="another-route",
        ),
        pytest.param(
            [rec("2027-02-14"), rec("2026-12-31")],
            expected_counts(received=2, out_of_month=2, empty_reason="out_of_month"),
            id="another-month",
        ),
        pytest.param(
            [rec("2027-01-14", trip_class=1), rec("2027-01-15", trip_class=2)],
            expected_counts(
                received=2, unsupported_trip_class=2, empty_reason="unsupported_trip_class"
            ),
            id="unsupported-trip-class",
        ),
        pytest.param(
            [rec("2027-01-14", 59), rec("2027-01-14", 61)],
            expected_counts(received=2, duplicate_date=2, empty_reason="duplicate_date"),
            id="duplicates",
        ),
        pytest.param([], expected_counts(empty_reason="no_records"), id="empty-answer"),
        pytest.param(
            [
                rec("2027-01-14"),
                rec("2027-01-15", gate=""),
                rec("2027-01-16", origin="GVA"),
                rec("2027-02-01"),
                rec("2027-01-17", trip_class=1),
                rec("2027-01-20", 59),
                rec("2027-01-20", 61),
            ],
            expected_counts(
                received=7,
                missing_gate=1,
                route_mismatch=1,
                out_of_month=1,
                unsupported_trip_class=1,
                duplicate_date=2,
                accepted=1,
                selected_day="yes",
            ),
            id="several-reasons-and-one-accepted",
        ),
        pytest.param(
            [
                rec("2027-01-14", gate=""),
                rec("2027-01-15", origin="GVA"),
                rec("2027-01-16", trip_class=1),
                rec("2027-01-20", 59),
                rec("2027-01-20", 61),
            ],
            expected_counts(
                received=5,
                missing_gate=1,
                route_mismatch=1,
                unsupported_trip_class=1,
                duplicate_date=2,
                empty_reason="several_steps",
            ),
            id="several-reasons-none-accepted",
        ),
    ],
)
def test_the_counts_of_each_step_are_logged_once(
    client: TestClient,
    db: FakeDatabase,
    provider: Provider,
    caplog: pytest.LogCaptureFixture,
    data: list[dict[str, Any]],
    counts: dict[str, str],
) -> None:
    provider.payload = {"success": True, "data": data, "currency": "chf"}
    with caplog.at_level(logging.INFO, logger=COUNTS_LOGGER):
        response = post(client, db)
    assert response.status_code == 200
    assert counts_logged(caplog) == [counts]
    # No record is counted twice: the steps and the accepted records add up to the received.
    logged = counts_logged(caplog)[0]
    assert int(logged["received"]) == int(logged["accepted"]) + sum(
        int(logged[name]) for name in LEFT_OUT_FIELDS
    )
    assert int(logged["accepted"]) == (logged["selected_day"] == "yes") + int(logged["other_dates"])
    # The answer is unchanged: no count or diagnostic field reaches it.
    body = response.json()
    assert set(body) == {
        "price_kind",
        "currency",
        "selected_date",
        "unsupported_reason",
        "amounts_shown",
        "selected",
        "other_dates",
    }
    assert len(body["other_dates"]) == int(logged["other_dates"])
    assert (body["selected"] is not None) == (logged["selected_day"] == "yes")


def test_the_counts_line_has_no_route_date_amount_gate_or_user(
    client: TestClient, db: FakeDatabase, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    provider.payload = {
        "success": True,
        "data": [rec("2027-01-14", 123.45, gate="Unique Gate Name"), rec("2027-01-15", gate="")],
        "currency": "chf",
    }
    with caplog.at_level(logging.DEBUG):
        assert post(client, db).status_code == 200
    lines = [r.getMessage() for r in caplog.records if r.name == COUNTS_LOGGER]
    assert len(lines) == 1
    for text in ("ZRH", "PAR", "2027", "123.45", "Unique Gate Name", str(USER), TOKEN, "chf"):
        assert all(text not in line for line in lines), text


@pytest.mark.parametrize("changes", [{"cabin": "business"}, {"one_way": False}])
def test_an_unsupported_mode_logs_no_counts(
    client: TestClient,
    db: FakeDatabase,
    caplog: pytest.LogCaptureFixture,
    changes: dict[str, Any],
) -> None:
    with caplog.at_level(logging.INFO, logger=COUNTS_LOGGER):
        assert post(client, db, **changes).status_code == 200
    assert counts_logged(caplog) == []


def test_a_provider_failure_logs_no_counts(
    client: TestClient, db: FakeDatabase, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    provider.handler = lambda _request: httpx.Response(500)
    with caplog.at_level(logging.INFO, logger=COUNTS_LOGGER):
        assert post(client, db).status_code >= 500
    assert counts_logged(caplog) == []


def test_the_counts_are_logged_with_the_amounts_hidden(
    users: UsersService, db: FakeDatabase, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    settings = settings_with(flight_amounts_policy=None)  # the default: hidden
    app = build(settings, users, flights=service_for(settings, provider))
    with TestClient(app, raise_server_exceptions=False) as hidden_client:
        with caplog.at_level(logging.INFO, logger=COUNTS_LOGGER):
            body = post(hidden_client, db).json()
    assert body["amounts_shown"] is False
    assert counts_logged(caplog) == [
        expected_counts(received=2, accepted=2, selected_day="yes", other_dates=1)
    ]


@pytest.mark.parametrize(
    ("counts", "reason"),
    [
        (EstimateCounts(0, 0, 0, 0, 0, 0, 0, 0, 0, 0), "no_records"),
        (EstimateCounts(2, 2, 0, 0, 0, 0, 0, 0, 0, 0), "unreadable"),
        (EstimateCounts(4, 0, 4, 0, 0, 0, 0, 0, 0, 0), "missing_gate"),
        (EstimateCounts(1, 0, 0, 1, 0, 0, 0, 0, 0, 0), "route_mismatch"),
        (EstimateCounts(1, 0, 0, 0, 0, 1, 0, 0, 0, 0), "out_of_month"),
        (EstimateCounts(1, 0, 0, 0, 0, 0, 1, 0, 0, 0), "unsupported_trip_class"),
        (EstimateCounts(1, 0, 0, 0, 0, 0, 0, 1, 0, 0), "outside_date_window"),
        (EstimateCounts(2, 0, 0, 0, 0, 0, 0, 0, 2, 0), "duplicate_date"),
        (EstimateCounts(3, 1, 2, 0, 0, 0, 0, 0, 0, 0), "several_steps"),
        # An alternative code is a part of the route's records, never a reason.
        (EstimateCounts(1, 0, 0, 0, 1, 0, 0, 0, 0, 1), None),
        (EstimateCounts(5, 1, 3, 0, 0, 0, 0, 0, 0, 1), None),
    ],
)
def test_empty_reason(counts: EstimateCounts, reason: str | None) -> None:
    assert empty_reason(counts) == reason
