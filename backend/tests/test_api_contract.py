"""The contract between the backend API and the Mini App.

One shared file, ``miniapp/src/test/contract/api-contract.json``, holds

* ``schemas`` — the JSON Schema of every response body the Mini App reads, taken from
  the backend's response models (``model_json_schema(mode="serialization")``), plus the
  error format of ``app/core/errors.py`` (no model there, so written out below);
* ``examples`` — real answers of the whole application (``create_app``: session
  middleware, rate limits, routers, services) for every endpoint the Mini App calls and
  for every error the Mini App tells apart, recorded from fakes only: the in-memory user
  database of ``tests/test_users.py``, the places catalog of the repository, the saved
  OJP 2.0 answers of ``tests/fixtures/ojp`` on ``httpx.MockTransport`` and ``FakeBudget``,
  and for flight estimates Travelpayouts ``month-matrix`` answers made up
  on ``httpx.MockTransport`` (``tests/test_flights_api.py``: ``Provider``, ``rec``).
  Two more examples (``stations.model_only``, ``connections.model_only``) are built from
  the response models themselves: forms the saved OJP answers do not contain (an
  unsupported leg, optional values both set and null), so that both states of every
  optional field and every leg kind reach the Mini App's tests. The partner link
   is recorded from ``tests/test_flights_partner_link_api.py``'s fakes: a
  ``PartnerLinks`` registry on ``httpx.MockTransport`` and, for the example with a link
  only, test-value host lists (``monkeypatch``; the code's own lists are empty). The
  flight observations are recorded from made-up Travelpayouts GraphQL
  answers on ``httpx.MockTransport`` (``tests/test_flights_graphql.py``: ``Provider``,
  ``price``, ``leg``) with ``FakeFlightsBudget``; ``found_at`` is ``Int!`` Unix seconds.

This module fails as soon as the backend's answers or models no longer match the file
(a renamed, removed, added or retyped field, another error code or status). The Mini App
side (``miniapp/src/api/contract.test.ts``) checks the same file against its API client
and its test backend (``src/test/fakeBackend.ts``). A deliberate change of the contract
is written to the file with ``UPDATE_API_CONTRACT=1`` (then both sides are run again)::

    $env:UPDATE_API_CONTRACT = '1'
    .\\.venv\\Scripts\\python.exe -m pytest tests/test_api_contract.py
    Remove-Item Env:UPDATE_API_CONTRACT

No network, no PostgreSQL, no real OJP: everything runs on the fakes above.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any, Final

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.api import API_V1_PREFIX
from app.core.config import Settings, load_settings
from app.core.errors import ProviderRateLimited
from app.core.ratelimit import RateLimits
from app.main import create_app
from app.modules.auth import SessionTokenService
from app.modules.auth.schemas import SessionResponse
from app.modules.flights import links_router, links_service
from app.modules.flights.graphql_router import ObservationsResponse
from app.modules.flights.graphql_service import FlightObservationsService
from app.modules.flights.links_router import PartnerLinkResponse
from app.modules.flights.router import EstimateResponse
from app.modules.flights.search_link_router import SearchLinkResponse
from app.modules.flights.service import FlightsService
from app.modules.outbound import signing, targets
from app.modules.places.router import PlacesResponse
from app.modules.trains.router import ConnectionsResponse, StationsResponse
from app.modules.users import UsersService
from app.modules.users.router import MeResponse
from tests.fakes import FAKE_MARKER, FAKE_SECRETS, FakeBudget, FakeFlightsBudget
from tests.test_auth_api import TELEGRAM_ID, USER, init_data
from tests.test_flights_api import Provider, rec
from tests.test_flights_graphql import BACK_DIRECT, OUT_DIRECT, OUT_VIA_FRA, leg, price
from tests.test_flights_graphql import Provider as GraphqlProvider
from tests.test_flights_graphql import body as graphql_body
from tests.test_flights_links_projects import MINIAPP, PARTNERS, SOURCES, registry
from tests.test_flights_links_projects import Provider as LinksProvider
from tests.test_flights_partner_link_api import settings_with as partner_settings
from tests.test_trains_api import SEARCH, MonotonicClock, Ojp, trains_service
from tests.test_users import Clock, FakeDatabase

REPO = Path(__file__).resolve().parents[2]
CONTRACT_PATH: Final = REPO / "miniapp" / "src" / "test" / "contract" / "api-contract.json"
UPDATE_ENV: Final = "UPDATE_API_CONTRACT"

NOW: Final = 1_800_000_000
TTL: Final = 43_200
UNREGISTERED_ID: Final = 777_000_999
# The session token of the example: a real token is checked, then this value is stored
# (the token is a signature, not contract data).
TOKEN_PLACEHOLDER: Final = "fake-session-token"
TOKEN_FORMAT: Final = re.compile(r"^[vg]1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
# The headers the Mini App reads (Retry-After) or that belong to the contract.
RECORDED_HEADERS: Final = ("cache-control", "retry-after", "www-authenticate")
# Mini App routes are all of /api/v1 except the service endpoints.
SERVICE_ROUTES: Final = {f"{API_V1_PREFIX}/health", f"{API_V1_PREFIX}/ready"}
# Backend routes the Mini App does not call yet, so not in the shared file (the Mini App's
# contract test requires a call for every route of the file). Empty since the
# API client calls flight estimates (the flight search screen).
# The flight observations (behind VITE_FLIGHT_OBSERVATIONS_ENABLED, off by
# default) are in the file and called by the API client, so the set is empty again.
NOT_YET_IN_MINI_APP: Final[set[tuple[str, str]]] = set()

RESPONSE_MODELS: Final[dict[str, type[BaseModel]]] = {
    "SessionResponse": SessionResponse,
    "PlacesResponse": PlacesResponse,
    "MeResponse": MeResponse,
    "StationsResponse": StationsResponse,
    "ConnectionsResponse": ConnectionsResponse,
    "EstimateResponse": EstimateResponse,
    "PartnerLinkResponse": PartnerLinkResponse,
    "SearchLinkResponse": SearchLinkResponse,
    "ObservationsResponse": ObservationsResponse,
}

# The error format of app/core/errors.py (``error_body``) and its two additions: the
# field names of a 422 ``validation_error`` and the suggestion of
# ``nonexistent_local_time``. Written out because errors have no response model.
ERROR_SCHEMA: Final[dict[str, Any]] = {
    "title": "ErrorResponse",
    "type": "object",
    "properties": {"error": {"$ref": "#/$defs/ErrorDetail"}},
    "required": ["error"],
    "$defs": {
        "ErrorDetail": {
            "title": "ErrorDetail",
            "type": "object",
            "properties": {
                "code": {"type": "string", "pattern": "^[a-z][a-z_]*$"},
                "message_key": {"type": "string", "pattern": "^errors\\.[a-z][a-z_]*$"},
                "retryable": {"type": "boolean"},
                "fields": {"type": "array", "items": {"type": "string"}},
                "suggested_local_time": {
                    "type": "string",
                    "pattern": "^([01]\\d|2[0-3]):[0-5]\\d$",
                },
            },
            "required": ["code", "message_key", "retryable"],
        }
    },
}


def schemas() -> dict[str, Any]:
    found = {
        name: model.model_json_schema(mode="serialization")
        for name, model in RESPONSE_MODELS.items()
    }
    return found | {"ErrorResponse": ERROR_SCHEMA}


# --- recording the examples -----------------------------------------------------------------


def _settings(**changes: Any) -> Settings:
    return load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_marker=FAKE_MARKER,
        # MINIAPP_URL lets connections carry signed /out links to SBB.
        miniapp_url="https://app.example.test/",
        **(FAKE_SECRETS | {"trains_enabled": True, "web_guest_enabled": True} | changes),
    )


class _Recorder:
    def __init__(self) -> None:
        self.examples: list[dict[str, Any]] = []

    def add(
        self,
        name: str,
        schema: str,
        response: httpx.Response,
        *,
        method: str,
        route: str,
        request: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {
            name: response.headers[name] for name in RECORDED_HEADERS if name in response.headers
        }
        example: dict[str, Any] = {
            "name": name,
            "origin": "api",
            "method": method,
            "route": route,
            "request": request or {},
            "status": response.status_code,
            "headers": headers,
            "schema": schema,
            "body": response.json(),
        }
        self.examples.append(example)
        return example


@contextmanager
def _client(settings: Settings, db: FakeDatabase, **kwargs: Any) -> Iterator[TestClient]:
    app = create_app(settings, users=UsersService(db.unit_of_work), clock=lambda: NOW, **kwargs)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def _database() -> FakeDatabase:
    database = FakeDatabase(Clock())
    with database.unit_of_work() as repo:
        repo.get_or_create(TELEGRAM_ID, "en")  # registered through /start
    return database


def _bearer(db: FakeDatabase) -> dict[str, str]:
    tokens = SessionTokenService(FAKE_SECRETS["session_signing_key"], TTL)
    token = tokens.issue(db.users[TELEGRAM_ID].id, TELEGRAM_ID, now=NOW).token
    return {"Authorization": f"Bearer {token}"}


def _model_only_connections() -> dict[str, Any]:
    """Forms the saved OJP answers lack: unsupported legs, real-time estimates, a changed
    platform, an intermediate stop that is not served, optional values both set and null,
    a walking time, the autumn hour that exists twice, a skipped result and problem codes.
    Built from ``ConnectionsResponse``: what the router would send for such a result."""
    stop = {
        "stop_point_ref": "ch:1:sloid:3000:1:7",
        "name": "Bern",
        "planned_quay": "7",
        "estimated_quay": "8",
        "arrival": {
            "timetabled": "2026-10-25T02:58:00+01:00",
            "estimated": "2026-10-25T03:01:00+01:00",
        },
        "departure": None,
        "not_serviced": False,
    }
    board = stop | {
        "stop_point_ref": "ch:1:sloid:218:1:4",
        "name": "Olten",
        "planned_quay": "4",
        "estimated_quay": None,
        "arrival": None,
        "departure": {
            "timetabled": "2026-10-25T02:12:00+01:00",
            "estimated": "2026-10-25T02:14:00+01:00",
        },
    }
    skipped_stop = stop | {
        "stop_point_ref": "ch:1:sloid:6:1:1",
        "name": "Herzogenbuchsee",
        "planned_quay": None,
        "estimated_quay": None,
        "arrival": {"timetabled": "2026-10-25T02:30:00+01:00", "estimated": None},
        "departure": {"timetabled": "2026-10-25T02:31:00+01:00", "estimated": None},
        "not_serviced": True,
    }
    body = {
        "source": "opentransportdata.swiss",
        "requested": {
            "local_date": "2026-10-25",
            "local_time": "02:00:00",
            "departure": "2026-10-25T02:00:00+02:00",
            "utc_offset": "+02:00",
            "ambiguous_time": True,
        },
        "connections": [
            {
                "trip_id": "fake-trip-model-1",
                "start_time": "2026-10-25T02:05:00+01:00",
                "end_time": "2026-10-25T03:01:00+01:00",
                "duration_seconds": 3360,
                "transfers": 0,
                "legs": [
                    {
                        "kind": "transfer",
                        "leg_id": "1",
                        "transfer_types": ["walk"],
                        "start": {
                            "stop_point_ref": "ch:1:sloid:218:1:1",
                            "stop_place_ref": "8500218",
                            "name": "Olten",
                        },
                        "end": {
                            "stop_point_ref": "ch:1:sloid:218:1:4",
                            "stop_place_ref": "8500218",
                            "name": "Olten",
                        },
                        "duration_seconds": 420,
                        "walk_duration_seconds": 300,
                    },
                    {
                        "kind": "timed",
                        "leg_id": "2",
                        "duration_seconds": 2820,
                        "board": board,
                        "intermediate": [skipped_stop],
                        "alight": stop,
                        "mode": "rail",
                        "submode": "regionalRail",
                        "service_name": "RE",
                        "train_number": "3412",
                        "line_ref": "fake-line-ref",
                        "journey_ref": "fake-journey-ref",
                        "operating_day": "2026-10-24",
                        "destination": "Bern",
                        "cancelled": False,
                        "unplanned": True,
                        "deviation": True,
                    },
                    {
                        "kind": "transfer",
                        "leg_id": "3",
                        "transfer_types": [],
                        "start": {"stop_point_ref": None, "stop_place_ref": None, "name": None},
                        "end": {"stop_point_ref": None, "stop_place_ref": "8507000", "name": None},
                        "duration_seconds": 0,
                        "walk_duration_seconds": None,
                    },
                    {
                        "kind": "timed",
                        "leg_id": "4",
                        "duration_seconds": None,
                        "board": stop | {"arrival": None, "departure": board["departure"]},
                        "intermediate": [],
                        "alight": stop,
                        "mode": None,
                        "submode": None,
                        "service_name": "",
                        "train_number": None,
                        "line_ref": None,
                        "journey_ref": "fake-journey-ref-2",
                        "operating_day": "2026-10-25",
                        "destination": None,
                        "cancelled": True,
                        "unplanned": False,
                        "deviation": False,
                    },
                    {
                        "kind": "unsupported",
                        "leg_id": "5",
                        "leg_type": "ContinuousLeg",
                        "duration_seconds": None,
                    },
                    {
                        "kind": "unsupported",
                        "leg_id": "6",
                        "leg_type": "ContinuousLeg",
                        "duration_seconds": 120,
                    },
                ],
                "cancelled": True,
                "infeasible": True,
                "delayed": True,
                "deviation": True,
                "unplanned": True,
                "has_unsupported_legs": True,
                # No SBB link (e.g. no OUTBOUND_SIGNING_KEY or MINIAPP_URL): the recorded
                # answers show the link, this one the null state.
                "sbb_url": None,
            }
        ],
        "skipped": 1,
        "problem_codes": ["fake-problem-code"],
    }
    return ConnectionsResponse.model_validate(body).model_dump(mode="json")


def _model_only_stations() -> dict[str, Any]:
    """A station without coordinates, display name or modes (the saved OJP answer has
    all of them), built from ``StationsResponse``."""
    body = {
        "source": "opentransportdata.swiss",
        "stations": [
            {
                "id": "8500218",
                "name": "Olten",
                "display_name": None,
                "latitude": None,
                "longitude": None,
                "modes": [],
            }
        ],
    }
    return StationsResponse.model_validate(body).model_dump(mode="json")


def _model_only(name: str, route: str, schema: str, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "origin": "model",
        "method": "GET",
        "route": route,
        "request": {},
        "status": 200,
        "headers": {"cache-control": "no-store"},
        "schema": schema,
        "body": body,
    }


def generate_contract() -> dict[str, Any]:
    """Run every request of the contract against the application and record the answers."""
    recorder = _Recorder()
    add = recorder.add
    db = _database()
    ojp, budget = Ojp(), FakeBudget()
    trains = trains_service(ojp, budget, MonotonicClock())
    auth_route = f"{API_V1_PREFIX}/auth/telegram"
    guest_route = f"{API_V1_PREFIX}/auth/guest"
    places_route = f"{API_V1_PREFIX}/places"
    swiss_route = f"{API_V1_PREFIX}/places/swiss-departures"
    me_route = f"{API_V1_PREFIX}/me"
    stations_route = f"{API_V1_PREFIX}/trains/stations"
    connections_route = f"{API_V1_PREFIX}/trains/connections"
    estimates_route = f"{API_V1_PREFIX}/flights/estimates"

    with _client(_settings(), db, trains=trains) as client:
        bearer = _bearer(db)

        # POST /auth/telegram: the session, and the three refusals the app tells apart.
        response = client.post(
            auth_route, json={"init_data": init_data(user=USER | {"language_code": "en"})}
        )
        token = response.json()["access_token"]
        assert TOKEN_FORMAT.fullmatch(token), "the session token format changed"
        example = add("auth.session", "SessionResponse", response, method="POST", route=auth_route)
        example["body"]["access_token"] = TOKEN_PLACEHOLDER
        example["request"] = {"init_data": "fake-init-data"}  # the signed value is not kept
        response = client.post(auth_route, json={"initData": "x"})
        add("auth.bad_request", "ErrorResponse", response, method="POST", route=auth_route)
        response = client.post(
            auth_route, json={"init_data": init_data(bot_token="fake-other-bot-token")}
        )
        add("auth.unauthorized", "ErrorResponse", response, method="POST", route=auth_route)
        stranger = USER | {"id": UNREGISTERED_ID}
        response = client.post(auth_route, json={"init_data": init_data(user=stranger)})
        add("auth.not_registered", "ErrorResponse", response, method="POST", route=auth_route)

        # POST /auth/guest: a website visitor without Telegram.
        response = client.post(guest_route, json={})
        guest_token = response.json()["access_token"]
        assert TOKEN_FORMAT.fullmatch(guest_token), "the session token format changed"
        example = add("guest.session", "SessionResponse", response, method="POST",
            route=guest_route)  # fmt: skip
        example["body"]["access_token"] = TOKEN_PLACEHOLDER
        guest = {"Authorization": f"Bearer {guest_token}", "Accept-Language": "fr"}
        response = client.get(me_route, headers=guest)
        add("guest.me", "MeResponse", response, method="GET", route=me_route)
        request = {"home_airport": "GVA"}
        response = client.patch(me_route, json=request, headers=guest)
        add("guest.not_allowed", "ErrorResponse", response, method="PATCH", route=me_route,
            request=request)  # fmt: skip
        with _client(_settings(web_guest_enabled=False), db) as without_guests:
            response = without_guests.post(guest_route, json={})
            add("guest.switched_off", "ErrorResponse", response, method="POST",
                route=guest_route)  # fmt: skip

        # Private routes without a session.
        response = client.get(me_route)
        add("session.missing", "ErrorResponse", response, method="GET", route=me_route)

        # Places.
        request = {"q": "Paris"}
        response = client.get(places_route, params=request, headers=bearer)
        add("places.search", "PlacesResponse", response, method="GET", route=places_route,
            request=request)  # fmt: skip
        request = {"q": "zz-no-such-place"}
        response = client.get(places_route, params=request, headers=bearer)
        add("places.empty", "PlacesResponse", response, method="GET", route=places_route,
            request=request)  # fmt: skip
        request = {"q": "Paris", "limit": "21"}
        response = client.get(places_route, params=request, headers=bearer)
        add("places.validation", "ErrorResponse", response, method="GET", route=places_route,
            request=request)  # fmt: skip
        response = client.get(swiss_route, headers=bearer)
        add("places.swiss_departures", "PlacesResponse", response, method="GET", route=swiss_route)

        # GET/PATCH /me.
        response = client.get(me_route, headers=bearer)
        add("me.get", "MeResponse", response, method="GET", route=me_route)
        request = {"home_airport": "GVA"}
        response = client.patch(me_route, json=request, headers=bearer)
        add("me.patch", "MeResponse", response, method="PATCH", route=me_route, request=request)
        request = {"home_airport": "PAR"}  # a city, not an airport
        response = client.patch(me_route, json=request, headers=bearer)
        add("me.patch_invalid", "ErrorResponse", response, method="PATCH", route=me_route,
            request=request)  # fmt: skip

        # Train search (TRAINS_ENABLED on in this app only; the saved OJP answers).
        request = {"q": "Bern"}
        response = client.get(stations_route, params=request, headers=bearer)
        add("stations.search", "StationsResponse", response, method="GET", route=stations_route,
            request=request)  # fmt: skip
        request = dict(SEARCH)
        response = client.get(connections_route, params=request, headers=bearer)
        add("connections.search", "ConnectionsResponse", response, method="GET",
            route=connections_route, request=request)  # fmt: skip
        for name, changes in (
            ("connections.nonexistent_local_time", {"date": "2026-03-29", "time": "02:30"}),
            ("connections.invalid_station", {"from_name": " "}),
            ("connections.same_station", {"to": SEARCH["from"], "to_name": SEARCH["from_name"]}),
            ("connections.validation", {"time": "25:00"}),
        ):
            request = dict(SEARCH) | changes
            response = client.get(connections_route, params=request, headers=bearer)
            add(name, "ErrorResponse", response, method="GET", route=connections_route,
                request=request)  # fmt: skip

        # Failures of the timetable source (a query the cache has not seen each time).
        def timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("fake timeout", request=request)

        for name, handler, query in (
            ("stations.provider_unavailable", lambda _: httpx.Response(500), "Basel"),
            ("stations.provider_timeout", timeout, "Luzern"),
            ("stations.provider_error", lambda _: httpx.Response(200, content=b""), "Chur"),
        ):
            ojp.handler = handler
            request = {"q": query}
            response = client.get(stations_route, params=request, headers=bearer)
            add(name, "ErrorResponse", response, method="GET", route=stations_route,
                request=request)  # fmt: skip
        ojp.handler = None
        budget.error = ProviderRateLimited("ojp", "budget_minute", retry_after=17)
        request = {"q": "Thun"}
        response = client.get(stations_route, params=request, headers=bearer)
        add("stations.provider_busy", "ErrorResponse", response, method="GET",
            route=stations_route, request=request)  # fmt: skip

    # The project's default: train search switched off (TRAINS_ENABLED=false).
    with _client(_settings(trains_enabled=False), db) as client:
        request = {"q": "Bern"}
        response = client.get(stations_route, params=request, headers=_bearer(db))
        add("trains.switched_off", "ErrorResponse", response, method="GET",
            route=stations_route, request=request)  # fmt: skip

    # Flight estimates: FLIGHTS_ENABLED on in this app only, one accepted
    # market, made-up month-matrix answers. Today is 2027-01-15 in Zurich (NOW). Amounts
    # kept here (FLIGHT_AMOUNTS_POLICY=t1t2-v1), hidden in the next block.
    flights_settings = _settings(
        flights_enabled=True, travelpayouts_market="ch", flight_amounts_policy="t1t2-v1"
    )
    provider = Provider()
    flights = FlightsService.from_settings(
        flights_settings, transport=httpx.MockTransport(provider), budget=FakeFlightsBudget()
    )
    assert flights is not None
    flight_request = {
        "origin": "ZRH",
        "destination": "PAR",
        "selected_date": "2027-02-14",
        "cabin": "economy",
        "one_way": True,
    }
    provider.payload = {
        "success": True,
        "currency": "chf",
        "data": [
            # found_at against NOW (2027-01-15T08:00:00Z): 3 h and 12 h → t1,
            # 50 h → t2, 5 days → expired (the amount and its time are null).
            rec("2027-02-20", 10000, number_of_changes=None, found_at="2027-01-15T05:00:00Z"),
            rec("2027-02-14", 59, found_at="2027-01-14T20:00:00Z"),
            rec("2027-02-03", 72.5, number_of_changes=0, found_at="2027-01-13T06:00:00Z"),
            rec("2027-02-25", 640, found_at="2027-01-10T08:00:00Z"),
            rec("2027-02-14", 300, trip_class=1),  # business: left out
            rec("2027-02-10", 0),  # out of range: left out
        ],
    }
    with _client(flights_settings, db, flights=flights) as client:
        bearer = _bearer(db)

        def estimate(name: str, schema: str, **changes: Any) -> None:
            # Each example gets its own provider answer: the estimates cache
            # would otherwise serve the previous answer for the same query.
            flights._cache.clear()
            request = flight_request | changes
            response = client.post(estimates_route, json=request, headers=bearer)
            add(name, schema, response, method="POST", route=estimates_route, request=request)

        estimate("flights.estimates", "EstimateResponse")
        provider.payload = {"success": True, "currency": "chf", "data": []}
        estimate("flights.empty", "EstimateResponse")
        estimate("flights.unsupported_cabin", "EstimateResponse", cabin="business")
        estimate("flights.unsupported_trip_type", "EstimateResponse", one_way=False)
        estimate("flights.validation", "ErrorResponse", selected_date="2027-01-14")

        def flight_timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("fake timeout", request=request)

        for name, handler in (
            ("flights.provider_busy", lambda _: httpx.Response(429, headers={"Retry-After": "30"})),
            ("flights.provider_unavailable", lambda _: httpx.Response(500)),
            ("flights.provider_timeout", flight_timeout),
            ("flights.provider_error", lambda _: httpx.Response(200, content=b"{not json")),
        ):
            provider.handler = handler
            estimate(name, "ErrorResponse")
        provider.handler = None
    assert not provider.requests[0].url.params.get("trip_duration")

    # The project's default amounts policy (FLIGHT_AMOUNTS_POLICY unset = hidden):
    # the same search and answer shape, every amount null.
    hidden_settings = _settings(flights_enabled=True, travelpayouts_market="ch")
    hidden_provider = Provider()
    hidden_flights = FlightsService.from_settings(
        hidden_settings, transport=httpx.MockTransport(hidden_provider), budget=FakeFlightsBudget()
    )
    assert hidden_flights is not None and not hidden_flights.amounts_shown
    hidden_provider.payload = {
        "success": True,
        "currency": "chf",
        "data": [rec("2027-02-14", 59), rec("2027-02-03", 72.5, number_of_changes=0)],
    }
    with _client(hidden_settings, db, flights=hidden_flights) as client:
        response = client.post(estimates_route, json=flight_request, headers=_bearer(db))
        add("flights.amounts_hidden", "EstimateResponse", response, method="POST",
            route=estimates_route, request=flight_request)  # fmt: skip

    # The project's default: flight estimates switched off (FLIGHTS_ENABLED=false).
    with _client(_settings(), db) as client:
        response = client.post(estimates_route, json=flight_request, headers=_bearer(db))
        add("flights.switched_off", "ErrorResponse", response, method="POST",
            route=estimates_route, request=flight_request)  # fmt: skip

    # The Mini App's partner link. The link itself needs approved host lists:
    # test values here only (the code's lists are empty, so the real answer is 503).
    partner_route = f"{API_V1_PREFIX}/flights/partner-link"
    partner_request = {
        "origin": "ZRH",
        "destination": "PAR",
        "depart_date": "2027-02-14",
        "return_date": "2027-02-20",
        "cabin": "economy",
        "adults": 1,
        "children": 0,
        "infants": 0,
    }
    links_provider = LinksProvider()
    links = registry(links_provider, sources=(MINIAPP,))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(links_service, "MINIAPP_SOURCE_HOSTS", SOURCES)
        check = partial(targets.is_allowed_target, allowed_hosts=targets.ALLOWED_HOSTS | PARTNERS)
        patch.setattr(links_router, "is_allowed_target", check)
        patch.setattr(signing, "is_allowed_target", check)
        with _client(partner_settings(), db, partner_links=links) as client:
            bearer = _bearer(db)

            def partner(name: str, schema: str, **changes: Any) -> None:
                request = partner_request | changes
                response = client.post(partner_route, json=request, headers=bearer)
                add(name, schema, response, method="POST", route=partner_route, request=request)

            partner("partner_link.link", "PartnerLinkResponse")
            links_provider.failed = True  # the Links API did not create the link
            partner("partner_link.none", "PartnerLinkResponse", adults=2)
            partner("partner_link.validation", "ErrorResponse", source="telegram_bot")
    assert len(links_provider.bodies) == 2
    # The project's default: partner links switched off (PARTNER_LINKS_MINIAPP_ENABLED off).
    with _client(_settings(), db) as client:
        response = client.post(partner_route, json=partner_request, headers=_bearer(db))
        add("partner_link.switched_off", "ErrorResponse", response, method="POST",
            route=partner_route, request=partner_request)  # fmt: skip

    # The website's plain Aviasales search link: guests only, its own switch.
    search_link_route = f"{API_V1_PREFIX}/flights/search-link"
    search_settings = _settings(
        web_guest_enabled=True, flights_enabled=True, aviasales_search_links_enabled=True
    )
    with _client(search_settings, db) as client:
        token = client.post(f"{API_V1_PREFIX}/auth/guest", json={}).json()["access_token"]
        visitor = {"Authorization": f"Bearer {token}"}

        def search_link(name: str, schema: str, **changes: Any) -> None:
            request = partner_request | changes
            response = client.post(search_link_route, json=request, headers=visitor)
            add(name, schema, response, method="POST", route=search_link_route, request=request)

        search_link("search_link.link", "SearchLinkResponse")
        search_link("search_link.none", "SearchLinkResponse", return_date="2028-02-20")

    _record_observations(add, db)

    # The per-user limit of the private API (one request a minute here; a fixed clock).
    limited = _settings(rate_limit_api_per_minute=1)
    rate_limits = RateLimits.from_settings(limited, clock=lambda: 1000.0)
    with _client(limited, db, rate_limits=rate_limits) as client:
        client.get(me_route, headers=_bearer(db))
        response = client.get(me_route, headers=_bearer(db))
        add("session.rate_limited", "ErrorResponse", response, method="GET", route=me_route)

    model_only = [
        _model_only(
            "stations.model_only", stations_route, "StationsResponse", _model_only_stations()
        ),
        _model_only(
            "connections.model_only",
            connections_route,
            "ConnectionsResponse",
            _model_only_connections(),
        ),
    ]
    return {
        "about": (
            "Contract of the backend API used by the Mini App. Generated by "
            "backend/tests/test_api_contract.py (UPDATE_API_CONTRACT=1); do not edit by "
            "hand. Checked by that module and by miniapp/src/api/contract.test.ts."
        ),
        "schemas": schemas(),
        "examples": [*recorder.examples, *model_only],
    }


def _observations_service(
    settings: Settings, provider: GraphqlProvider, budget: FakeFlightsBudget
) -> FlightObservationsService:
    service = FlightObservationsService.from_settings(
        settings, budget=budget, transport=httpx.MockTransport(provider)
    )
    assert service is not None
    return service


def _record_observations(add: Any, db: FakeDatabase) -> None:
    """Flight observations: FLIGHT_OBSERVATIONS_ENABLED on in these apps only;
    made-up GraphQL answers. NOW is 2027-01-15T08:00:00Z; ``found_at`` (Int!, Unix seconds)
    3 h before → t1, 50 h → t2, 5 days → expired."""
    route = f"{API_V1_PREFIX}/flights/observations"
    t1, t2, expired = NOW - 3 * 3600, NOW - 50 * 3600, NOW - 5 * 86_400
    one_way = {"origin": "ZRH", "destination": "LHR", "depart_date": "2027-01-23",
               "return_date": None}  # fmt: skip
    round_trip = one_way | {"return_date": "2027-01-24"}
    # A leg whose carrier and number are not in a known form: both null in the answer.
    unknown_leg = [leg("ZRH", "LHR", "2027-01-23T13:10:00+01:00", "2027-01-23T13:55:00+00:00",
                       None, "LX9X99")]  # fmt: skip
    shown_settings = _settings(
        flight_observations_enabled=True,
        travelpayouts_market="ch",
        flight_amounts_policy="t1t2-v1",
    )
    provider, budget = GraphqlProvider(), FakeFlightsBudget()
    service = _observations_service(shown_settings, provider, budget)
    with _client(shown_settings, db, flight_observations=service) as client:
        bearer = _bearer(db)

        def observe(name: str, schema: str, request: dict[str, Any]) -> None:
            service._cache.clear()  # each example gets its own provider answer
            response = client.post(route, json=request, headers=bearer)
            add(name, schema, response, method="POST", route=route, request=request)

        provider.payload = graphql_body(
            price(OUT_DIRECT, value=182, found_at=t1, with_baggage=True, baggage_code="1PC"),
            price(OUT_VIA_FRA, value=151.5, found_at=t2),
            price(unknown_leg, value=240, found_at=t1),
            price(OUT_DIRECT, value=90, found_at=expired),  # too old: left out
            price(OUT_DIRECT, value=80, found_at=t1, provider="PREDICTED"),  # left out
        )
        observe("observations.one_way", "ObservationsResponse", one_way)
        provider.payload = graphql_body(
            price(OUT_VIA_FRA, BACK_DIRECT, value=431.5, found_at=t1),
        )
        observe("observations.round_trip", "ObservationsResponse", round_trip)
        provider.payload = graphql_body()
        observe("observations.no_data", "ObservationsResponse", one_way)
        provider.payload = graphql_body(price(OUT_DIRECT, value=90, found_at=expired))
        observe("observations.stale", "ObservationsResponse", one_way)
        observe("observations.validation", "ErrorResponse", one_way | {"destination": "ZRH"})

        def timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("fake timeout", request=request)

        budget.error = ProviderRateLimited("travelpayouts", "graphql_budget_exhausted", 12)
        observe("observations.provider_busy", "ErrorResponse", one_way)
        budget.error = None
        for name, handler in (
            ("observations.provider_unavailable", lambda _: httpx.Response(500)),
            ("observations.provider_timeout", timeout),
            # GraphQL errors with HTTP 200 (and partial data): the whole answer is refused.
            (
                "observations.provider_error",
                lambda _: httpx.Response(
                    200, json={"errors": [{"message": "fake"}], "data": {"prices": []}}
                ),
            ),
        ):
            provider.handler = handler
            observe(name, "ErrorResponse", one_way)
        provider.handler = None

    # The project's default amounts policy (hidden): the same shape, every amount null.
    hidden_settings = _settings(flight_observations_enabled=True, travelpayouts_market="ch")
    hidden_provider = GraphqlProvider()
    hidden_provider.payload = graphql_body(price(OUT_DIRECT, value=182, found_at=t1))
    hidden = _observations_service(hidden_settings, hidden_provider, FakeFlightsBudget())
    assert not hidden.amounts_shown
    with _client(hidden_settings, db, flight_observations=hidden) as client:
        response = client.post(route, json=one_way, headers=_bearer(db))
        add("observations.amounts_hidden", "ObservationsResponse", response, method="POST",
            route=route, request=one_way)  # fmt: skip

    # The project's default: observations switched off (FLIGHT_OBSERVATIONS_ENABLED=false).
    with _client(_settings(), db) as client:
        response = client.post(route, json=one_way, headers=_bearer(db))
        add("observations.switched_off", "ErrorResponse", response, method="POST",
            route=route, request=one_way)  # fmt: skip


def _dump(contract: dict[str, Any]) -> str:
    return json.dumps(contract, ensure_ascii=False, indent=2) + "\n"


@pytest.fixture(scope="module")
def generated() -> dict[str, Any]:
    return generate_contract()


@pytest.fixture(scope="module")
def committed(generated: dict[str, Any]) -> dict[str, Any]:
    if os.environ.get(UPDATE_ENV) == "1":
        CONTRACT_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONTRACT_PATH.write_bytes(_dump(generated).encode("utf-8"))
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _examples(contract: dict[str, Any], *, schema: str | None = None) -> list[dict[str, Any]]:
    return [e for e in contract["examples"] if schema is None or e["schema"] == schema]


# --- the file matches the backend -----------------------------------------------------------


def test_the_schemas_match_the_backend_models(
    generated: dict[str, Any], committed: dict[str, Any]
) -> None:
    changed = sorted(
        name
        for name in generated["schemas"].keys() | committed["schemas"].keys()
        if generated["schemas"].get(name) != committed["schemas"].get(name)
    )
    assert not changed, f"contract schemas changed: {changed} (see the module docstring)"


def test_the_examples_match_the_answers_of_the_application(
    generated: dict[str, Any], committed: dict[str, Any]
) -> None:
    now = {e["name"]: e for e in generated["examples"]}
    then = {e["name"]: e for e in committed["examples"]}
    changed = sorted(name for name in now.keys() | then.keys() if now.get(name) != then.get(name))
    assert not changed, f"contract examples changed: {changed} (see the module docstring)"


def test_the_file_is_stored_as_generated(generated: dict[str, Any]) -> None:
    """Byte for byte: LF, UTF-8, two-space indentation, one final newline."""
    if os.environ.get(UPDATE_ENV) == "1":
        pytest.skip("the file was just written")
    assert CONTRACT_PATH.read_bytes() == _dump(generated).encode("utf-8")


def test_every_mini_app_route_has_a_success_example(committed: dict[str, Any]) -> None:
    """A new /api/v1 route (or method) cannot be added without its contract."""
    paths = create_app(_settings()).openapi()["paths"]
    routes = {
        (method.upper(), path)
        for path, operations in paths.items()
        if path.startswith(API_V1_PREFIX) and path not in SERVICE_ROUTES
        for method in operations
    }
    covered = {(e["method"], e["route"]) for e in committed["examples"] if e["status"] == 200}
    assert NOT_YET_IN_MINI_APP <= routes  # an entry for a removed route is stale
    assert not NOT_YET_IN_MINI_APP & covered  # once in the file, remove it from the set
    assert routes - NOT_YET_IN_MINI_APP == covered


# --- the examples follow the schemas --------------------------------------------------------


def test_success_examples_round_trip_through_the_response_models(
    committed: dict[str, Any],
) -> None:
    """Exactly the model's fields, values of the model's types: nothing dropped, nothing
    added, no format changed (datetimes with their offset, dates, times)."""
    for example in committed["examples"]:
        if example["status"] != 200:
            continue
        assert example["schema"] in RESPONSE_MODELS, example["name"]
        model = RESPONSE_MODELS[example["schema"]]
        dumped = model.model_validate(example["body"]).model_dump(mode="json")
        assert dumped == example["body"], example["name"]
        assert example["headers"].get("cache-control") == "no-store", example["name"]


def test_error_examples_follow_the_error_format(committed: dict[str, Any]) -> None:
    detail = ERROR_SCHEMA["$defs"]["ErrorDetail"]
    allowed, required = set(detail["properties"]), set(detail["required"])
    for example in _examples(committed, schema="ErrorResponse"):
        name, body = example["name"], example["body"]
        assert example["status"] >= 400, name
        assert set(body) == {"error"}, name
        error = body["error"]
        assert required <= set(error) <= allowed, name
        assert error["message_key"] == f"errors.{error['code']}", name
        assert isinstance(error["retryable"], bool), name
        assert ("fields" in error) == (error["code"] == "validation_error"), name
        assert ("suggested_local_time" in error) == (error["code"] == "nonexistent_local_time")


def test_every_answer_of_the_session_exchange_is_no_store(committed: dict[str, Any]) -> None:
    """The session and its refusals (400, 401, 403) are never kept by a cache."""
    exchange = [e for e in committed["examples"] if e["route"] == f"{API_V1_PREFIX}/auth/telegram"]
    assert sorted(e["status"] for e in exchange) == [200, 400, 401, 403]
    for example in exchange:
        assert example["headers"].get("cache-control") == "no-store", example["name"]


# The errors the Mini App tells apart (src/api/errors.ts, TrainSearchScreen.tsx):
# example → (status, code, retryable, Retry-After).
EXPECTED_ERRORS: Final[dict[str, tuple[int, str, bool, str | None]]] = {
    "auth.bad_request": (400, "bad_request", False, None),
    "auth.unauthorized": (401, "unauthorized", False, None),
    "auth.not_registered": (403, "user_not_registered", False, None),
    "guest.not_allowed": (403, "guest_not_allowed", False, None),
    "guest.switched_off": (403, "guest_access_disabled", False, None),
    "session.missing": (401, "unauthorized", False, None),
    "session.rate_limited": (429, "rate_limited", True, "60"),
    "places.validation": (422, "validation_error", False, None),
    "me.patch_invalid": (422, "validation_error", False, None),
    "connections.nonexistent_local_time": (422, "nonexistent_local_time", False, None),
    "connections.invalid_station": (422, "invalid_station", False, None),
    "connections.same_station": (422, "same_station", False, None),
    "connections.validation": (422, "validation_error", False, None),
    "stations.provider_unavailable": (503, "provider_unavailable", True, None),
    "stations.provider_timeout": (504, "provider_timeout", True, None),
    "stations.provider_error": (502, "provider_error", False, None),
    "stations.provider_busy": (503, "provider_busy", True, "17"),
    "trains.switched_off": (503, "service_unavailable", False, None),
    # Flight estimates.
    "flights.validation": (422, "validation_error", False, None),
    "flights.provider_busy": (503, "provider_busy", True, "30"),
    "flights.provider_unavailable": (503, "provider_unavailable", True, None),
    "flights.provider_timeout": (504, "provider_timeout", True, None),
    "flights.provider_error": (502, "provider_error", False, None),
    "flights.switched_off": (503, "service_unavailable", False, None),
    "partner_link.validation": (422, "validation_error", False, None),
    "partner_link.switched_off": (503, "service_unavailable", False, None),
    # Flight observations.
    "observations.validation": (422, "validation_error", False, None),
    "observations.provider_busy": (503, "provider_busy", True, "12"),
    "observations.provider_unavailable": (503, "provider_unavailable", True, None),
    "observations.provider_timeout": (504, "provider_timeout", True, None),
    "observations.provider_error": (502, "provider_error", False, None),
    "observations.switched_off": (503, "service_unavailable", False, None),
}


def test_the_error_examples_are_the_expected_ones(committed: dict[str, Any]) -> None:
    found = {
        e["name"]: (
            e["status"],
            e["body"]["error"]["code"],
            e["body"]["error"]["retryable"],
            e["headers"].get("retry-after"),
        )
        for e in _examples(committed, schema="ErrorResponse")
    }
    assert found == EXPECTED_ERRORS


# --- the examples cover the schemas ---------------------------------------------------------


def _resolve(schema: dict[str, Any], root: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """The schema behind a ``$ref`` and the key of its definition (None: not a ref).

    The key is the model's name; two different models of the same name (``PlaceItem`` of
    the places and of the trains router) are told apart by the response they belong to.
    """
    ref = schema.get("$ref")
    if ref is None:
        return schema, None
    name = ref.rsplit("/", 1)[-1]
    definition = root["$defs"][name]
    for key, known in _DEFINITIONS[name]:
        if known == definition:
            return definition, key
    raise AssertionError(f"unknown definition {name}")


def _definitions(all_schemas: dict[str, Any]) -> dict[str, list[tuple[str, Any]]]:
    """Model name → (key, definition) for each different definition of that name; the
    key is the name, or ``name@response`` (the first response using it) when two models
    share a name."""
    found: dict[str, list[tuple[str, Any]]] = {}
    for title, root in all_schemas.items():
        for name, definition in root.get("$defs", {}).items():
            known = found.setdefault(name, [])
            if all(definition != other for _, other in known):
                known.append((f"{name}@{title}", definition))
    return {name: [(name, defs[0][1])] if len(defs) == 1 else defs for name, defs in found.items()}


_DEFINITIONS: Final = _definitions(schemas())


def _matches(schema: dict[str, Any], root: dict[str, Any], value: object) -> bool:
    """Enough of JSON Schema to tell union members apart (type, const, required keys)."""
    schema, _ = _resolve(schema, root)
    if "anyOf" in schema:
        return any(_matches(option, root, value) for option in schema["anyOf"])
    if "const" in schema:
        return value == schema["const"]
    kind = schema.get("type")
    if kind == "null":
        return value is None
    if kind == "object":
        if not isinstance(value, dict) or not set(schema.get("required", ())) <= set(value):
            return False
        return all(
            _matches(sub, root, value[key])
            for key, sub in schema.get("properties", {}).items()
            if key in value
        )
    if kind == "array":
        return isinstance(value, list)
    types = {"string": str, "integer": int, "number": int | float, "boolean": bool}
    return kind in types and isinstance(value, types[kind])


def _is_nullable(options: list[dict[str, Any]], root: dict[str, Any]) -> bool:
    return any(_resolve(option, root)[0].get("type") == "null" for option in options)


def _states(
    schema: dict[str, Any], root: dict[str, Any], at: str, value: object, seen: set[str]
) -> None:
    """Records what one value shows, keyed by model and field (``PlaceItem.city_code``):
    ``=null`` / ``=value`` for a nullable field, ``[]`` for a non-empty list and ``|n``
    for the union member it is. A model shared by several responses (``PlaceItem`` of
    ``/places`` and ``/me``) is one key: the Mini App reads it with one check."""
    schema, name = _resolve(schema, root)
    at = name or at
    if "anyOf" in schema:
        options = schema["anyOf"]
        if _is_nullable(options, root):
            seen.add(f"{at}={'null' if value is None else 'value'}")
        member = next((i for i, o in enumerate(options) if _matches(o, root, value)), None)
        assert member is not None, f"{at}: no member matches"
        if len(options) > 1:
            seen.add(f"{at}|{member}")
        _states(options[member], root, at, value, seen)
    elif schema.get("type") == "object" and isinstance(value, dict):
        for key, sub in schema.get("properties", {}).items():
            if key in value:
                _states(sub, root, f"{at}.{key}", value[key], seen)
    elif schema.get("type") == "array" and isinstance(value, list):
        if value:
            seen.add(f"{at}[]")
        for item in value:
            _states(schema.get("items", {}), root, f"{at}[]", item, seen)


def _possible(schema: dict[str, Any], root: dict[str, Any], at: str, out: set[str]) -> None:
    """Every key ``_states`` can record for this schema."""
    schema, name = _resolve(schema, root)
    at = name or at
    if "anyOf" in schema:
        options = schema["anyOf"]
        if _is_nullable(options, root):
            out.update({f"{at}=null", f"{at}=value"})
        if len(options) > 1:
            out.update(f"{at}|{index}" for index in range(len(options)))
        for option in options:
            _possible(option, root, at, out)
    elif schema.get("type") == "object":
        for key, sub in schema.get("properties", {}).items():
            _possible(sub, root, f"{at}.{key}", out)
    elif schema.get("type") == "array":
        out.add(f"{at}[]")
        _possible(schema.get("items", {}), root, f"{at}[]", out)


def test_the_examples_show_every_optional_value_and_every_union_member(
    committed: dict[str, Any],
) -> None:
    """Across the success examples: every nullable field both null and set, every list
    non-empty, every member of a union (each leg kind) — so the Mini App's tests see all
    of them. (Error bodies have their own checks above.)"""
    possible: set[str] = set()
    seen: set[str] = set()
    for name, root in committed["schemas"].items():
        if name == "ErrorResponse":
            continue
        _possible(root, root, name, possible)
        for example in _examples(committed, schema=name):
            _states(root, root, name, example["body"], seen)
    assert possible - seen == set()
    assert seen <= possible


def test_the_examples_contain_no_secret() -> None:
    """The file is committed and served to the Mini App's tests: only fake values."""
    text = CONTRACT_PATH.read_text(encoding="utf-8")
    for secret in FAKE_SECRETS.values():
        assert secret not in text
    assert not re.search(r"v1\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}", text)
    assert "Bearer " not in text
