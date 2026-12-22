"""``GET /api/v1/trains/stations`` and ``GET /api/v1/trains/connections``.

The whole stack runs: session middleware and per-user limit, router, ``TrainsService``
(input checks, Europe/Zurich time, cache), ``OjpClient`` with the saved OJP responses of
``tests/fixtures/ojp`` on ``httpx.MockTransport``, and ``FakeBudget`` for the shared budget
(the PostgreSQL budget itself: ``tests/integration``). Users come from ``UsersService``
over the in-memory database of ``tests/test_users.py``. No network, no PostgreSQL.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api import PUBLIC_API_V1_ROUTES
from app.core.config import ConfigurationError, Settings, load_settings
from app.core.errors import ProviderError, ProviderRateLimited, ProviderUnavailable
from app.main import create_app
from app.modules.auth import SessionTokenService
from app.modules.outbound.targets import is_allowed_target
from app.modules.trains.cache import CONNECTIONS_TTL, STATIONS_TTL, TrainsCache
from app.modules.trains.models import ZURICH
from app.modules.trains.providers.ojp import OjpClient
from app.modules.trains.providers.ojp_parser import parse_location_information, parse_trip
from app.modules.trains.service import TrainsService
from app.modules.users import UsersService
from tests.fakes import FAKE_MARKER, FAKE_OJP_REQUESTOR_REF, FAKE_SECRETS, FakeBudget
from tests.test_users import Clock, FakeDatabase

STATIONS = "/api/v1/trains/stations"
CONNECTIONS = "/api/v1/trains/connections"
FIXTURES = Path(__file__).parent / "fixtures" / "ojp"
LIR_XML = (FIXTURES / "lir-response-be.xml").read_bytes()
TR_XML = (FIXTURES / "tr-response-zh-be.xml").read_bytes()
NOW = 1_800_000_000
TTL = 43_200
USERS = {"fr": 2001, "de": 2002, "it": 2003, "en": 2004, "ru": 2005}
NO_STORE = "no-store"
SEARCH = {
    "from": "8503000",
    "from_name": "Zürich HB",
    "to": "8507000",
    "to_name": "Bern",
    "date": "2026-12-09",
    "time": "08:00",
}
# Words that must never appear as a field of a train answer (no prices, no booking).
FORBIDDEN_FIELDS = re.compile(r"price|fare|seat|book|ticket|availab", re.IGNORECASE)

tokens = SessionTokenService(FAKE_SECRETS["session_signing_key"], TTL)


@pytest.fixture
def settings() -> Settings:
    """The shared test settings with train search switched on (TRAINS_ENABLED); the
    switched-off app is tested in its own section below."""
    return load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_marker=FAKE_MARKER,
        trains_enabled=True,
        **FAKE_SECRETS,
    )


class Ojp:
    """Mock OJP endpoint: records request bodies; answers with the saved responses."""

    def __init__(self) -> None:
        self.bodies: list[bytes] = []
        self.handler: Callable[[httpx.Request], httpx.Response] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(request.content)
        if self.handler is not None:
            return self.handler(request)
        xml = TR_XML if b"<OJPTripRequest>" in request.content else LIR_XML
        return httpx.Response(200, content=xml)

    @property
    def calls(self) -> int:
        return len(self.bodies)


class MonotonicClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def db() -> FakeDatabase:
    database = FakeDatabase(Clock())
    with database.unit_of_work() as repo:
        for language, telegram_user_id in USERS.items():
            repo.get_or_create(telegram_user_id, language)
    return database


@pytest.fixture
def users(db: FakeDatabase) -> UsersService:
    return UsersService(db.unit_of_work)


@pytest.fixture
def ojp() -> Ojp:
    return Ojp()


@pytest.fixture
def budget() -> FakeBudget:
    return FakeBudget()


@pytest.fixture
def cache_clock() -> MonotonicClock:
    return MonotonicClock()


def trains_service(ojp: Ojp, budget: FakeBudget, clock: MonotonicClock) -> TrainsService:
    client = OjpClient(
        SecretStr(FAKE_SECRETS["ojp_api_key"]),
        FAKE_OJP_REQUESTOR_REF,
        budget=budget,
        transport=httpx.MockTransport(ojp),
    )
    return TrainsService(client, cache=TrainsCache(clock=clock))


def build(settings: Settings, users: UsersService, **kwargs: Any) -> FastAPI:
    return create_app(settings, users=users, clock=lambda: NOW, **kwargs)


@pytest.fixture
def client(
    settings: Settings,
    users: UsersService,
    ojp: Ojp,
    budget: FakeBudget,
    cache_clock: MonotonicClock,
) -> Iterator[TestClient]:
    app = build(settings, users, trains=trains_service(ojp, budget, cache_clock))
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def auth(db: FakeDatabase, language: str = "de") -> dict[str, str]:
    telegram_user_id = USERS[language]
    token = tokens.issue(db.users[telegram_user_id].id, telegram_user_id, now=NOW).token
    return {"Authorization": f"Bearer {token}"}


def search(**changes: str | None) -> dict[str, str]:
    params = dict(SEARCH) | changes
    return {name: value for name, value in params.items() if value is not None}


def error(response: httpx.Response) -> dict[str, Any]:
    return response.json()["error"]  # type: ignore[no-any-return]


def keys(value: object) -> set[str]:
    """Every field name in a JSON value, at any depth."""
    if isinstance(value, dict):
        return set(value) | {name for item in value.values() for name in keys(item)}
    if isinstance(value, list):
        return {name for item in value for name in keys(item)}
    return set()


def remove_all(data: bytes, pattern: str) -> bytes:
    text, count = re.subn(pattern, "", data.decode("utf-8"), flags=re.S)
    assert count > 0, pattern
    return text.encode("utf-8")


# --- protection ---------------------------------------------------------------------------


def test_endpoints_are_private() -> None:
    assert ("GET", STATIONS) not in PUBLIC_API_V1_ROUTES
    assert ("GET", CONNECTIONS) not in PUBLIC_API_V1_ROUTES


@pytest.mark.parametrize(("url", "params"), [(STATIONS, {"q": "Bern"}), (CONNECTIONS, SEARCH)])
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer fake-not-a-token"}])
def test_without_a_valid_session_nothing_is_searched(
    client: TestClient,
    ojp: Ojp,
    budget: FakeBudget,
    url: str,
    params: dict[str, str],
    headers: dict[str, str],
) -> None:
    response = client.get(url, params=params, headers=headers)

    assert response.status_code == 401
    assert error(response)["code"] == "unauthorized"
    assert (ojp.calls, budget.acquired) == (0, 0)


def test_the_per_user_limit_of_the_private_api_applies(
    users: UsersService, db: FakeDatabase, ojp: Ojp, budget: FakeBudget
) -> None:
    settings = load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_marker=FAKE_MARKER,
        trains_enabled=True,
        rate_limit_api_per_minute=2,
        **FAKE_SECRETS,
    )
    app = build(settings, users, trains=trains_service(ojp, budget, MonotonicClock()))
    with TestClient(app, raise_server_exceptions=False) as client:
        answers = [
            client.get(STATIONS, params={"q": f"Bern {n}"}, headers=auth(db)) for n in range(3)
        ]

    assert [answer.status_code for answer in answers] == [200, 200, 429]
    assert error(answers[2]) == {
        "code": "rate_limited",
        "message_key": "errors.rate_limited",
        "retryable": True,
    }
    assert int(answers[2].headers["Retry-After"]) >= 1
    assert (ojp.calls, budget.acquired) == (2, 2)


def test_without_train_settings_the_endpoints_answer_503(
    settings: Settings, users: UsersService, db: FakeDatabase
) -> None:
    # The test settings have no OJP_REQUESTOR_REF: TrainsService.from_settings gives None.
    with TestClient(build(settings, users), raise_server_exceptions=False) as client:
        for url, params in ((STATIONS, {"q": "Bern"}), (CONNECTIONS, SEARCH)):
            response = client.get(url, params=params, headers=auth(db))
            assert response.status_code == 503
            assert error(response) == {
                "code": "service_unavailable",
                "message_key": "errors.service_unavailable",
                "retryable": False,
            }
            assert response.headers["Cache-Control"] == NO_STORE


def test_the_app_builds_the_service_with_its_factory_and_closes_it(
    users: UsersService,
) -> None:
    settings = load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_marker=FAKE_MARKER,
        ojp_requestor_ref=FAKE_OJP_REQUESTOR_REF,
        trains_enabled=True,
        **FAKE_SECRETS,
    )
    app = build(settings, users)
    service = app.state.trains
    assert isinstance(service, TrainsService)
    assert isinstance(service._cache, TrainsCache)  # from_settings gives it the cache
    with TestClient(app, raise_server_exceptions=False):
        assert not service._client._http.is_closed
    assert service._client._http.is_closed


def test_an_injected_service_is_left_open(
    settings: Settings, users: UsersService, ojp: Ojp, budget: FakeBudget
) -> None:
    service = trains_service(ojp, budget, MonotonicClock())
    with TestClient(build(settings, users, trains=service), raise_server_exceptions=False):
        pass
    assert not service._client._http.is_closed


# --- TRAINS_ENABLED ------------------------------------------------------------


def off_settings(**values: Any) -> Settings:
    return load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_marker=FAKE_MARKER,
        ojp_requestor_ref=FAKE_OJP_REQUESTOR_REF,
        **FAKE_SECRETS,
        **values,
    )


def test_train_search_is_off_by_default() -> None:
    assert off_settings().trains_enabled is False


@pytest.mark.parametrize(
    ("value", "enabled"),
    [("", False), ("false", False), ("0", False), ("true", True), ("1", True)],
)
def test_trains_enabled_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str, enabled: bool
) -> None:
    # An empty value means "not set" (env_ignore_empty): off.
    monkeypatch.setenv("TRAINS_ENABLED", value)
    assert off_settings().trains_enabled is enabled


def test_trains_enabled_from_the_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("TRAINS_ENABLED=\n", encoding="utf-8")
    assert load_settings(_env_file=env_file).trains_enabled is False
    env_file.write_text("TRAINS_ENABLED=true\n", encoding="utf-8")
    assert load_settings(_env_file=env_file).trains_enabled is True


def test_an_unreadable_trains_enabled_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRAINS_ENABLED", "maybe")
    with pytest.raises(ConfigurationError) as excinfo:
        off_settings()
    assert "TRAINS_ENABLED" in str(excinfo.value)
    assert "maybe" not in str(excinfo.value)


def test_switched_off_the_app_builds_no_service(users: UsersService) -> None:
    # Everything train search needs is configured, except the switch.
    app = build(off_settings(), users)
    assert app.state.trains is None


OFF_REQUESTS = [
    (STATIONS, {"q": "Bern"}),
    (STATIONS, {}),  # invalid parameters: still the same 503
    (STATIONS, {"q": "Bern", "limit": "99"}),
    (CONNECTIONS, SEARCH),
    (CONNECTIONS, {"from": "8503000"}),
    (CONNECTIONS, search(date="2026-02-30")),
]


@pytest.mark.parametrize(("url", "params"), OFF_REQUESTS)
def test_switched_off_every_endpoint_answers_503(
    users: UsersService,
    db: FakeDatabase,
    ojp: Ojp,
    budget: FakeBudget,
    url: str,
    params: dict[str, str],
) -> None:
    # Even an injected, working service is never used while the switch is off.
    app = build(off_settings(), users, trains=trains_service(ojp, budget, MonotonicClock()))
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(url, params=params, headers=auth(db))

    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "service_unavailable",
            "message_key": "errors.service_unavailable",
            "retryable": False,
        }
    }
    assert response.headers["Cache-Control"] == NO_STORE
    assert "Retry-After" not in response.headers
    assert (ojp.calls, budget.acquired) == (0, 0)


@pytest.mark.parametrize(("url", "params"), [(STATIONS, {"q": "Bern"}), (CONNECTIONS, SEARCH)])
def test_switched_off_the_session_is_still_checked_first(
    users: UsersService, url: str, params: dict[str, str]
) -> None:
    with TestClient(build(off_settings(), users), raise_server_exceptions=False) as client:
        response = client.get(url, params=params)

    assert response.status_code == 401
    assert error(response)["code"] == "unauthorized"
    assert response.headers["Cache-Control"] == NO_STORE


def test_switched_on_the_same_service_answers(
    users: UsersService, db: FakeDatabase, ojp: Ojp, budget: FakeBudget
) -> None:
    service = trains_service(ojp, budget, MonotonicClock())
    app = build(off_settings(trains_enabled=True), users, trains=service)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(STATIONS, params={"q": "Bern"}, headers=auth(db))

    assert response.status_code == 200
    assert (ojp.calls, budget.acquired) == (1, 1)


# --- stations -----------------------------------------------------------------------------


def test_stations_are_found(client: TestClient, db: FakeDatabase, budget: FakeBudget) -> None:
    response = client.get(STATIONS, params={"q": "Bern"}, headers=auth(db, "fr"))

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == NO_STORE
    expected = [
        {
            "id": station.stop_place_ref,
            "name": station.name,
            "display_name": station.display_name,
            "latitude": station.latitude,
            "longitude": station.longitude,
            "modes": list(station.modes),
        }
        for station in parse_location_information(LIR_XML).stations
    ]
    assert response.json() == {"source": "opentransportdata.swiss", "stations": expected}
    assert expected[0]["id"] == "8507000" and expected[0]["name"] == "Bern"
    assert budget.acquired == 1


@pytest.mark.parametrize(
    ("language", "ojp_language"),
    [("fr", "fr"), ("de", "de"), ("it", "it"), ("en", "en"), ("ru", "en")],
)
def test_stations_are_searched_in_the_users_language(
    client: TestClient, db: FakeDatabase, ojp: Ojp, language: str, ojp_language: str
) -> None:
    client.get(STATIONS, params={"q": "Bern"}, headers=auth(db, language))

    assert f"<siri:Language>{ojp_language}</siri:Language>".encode() in ojp.bodies[0]


def test_the_query_and_limit_are_sent(client: TestClient, db: FakeDatabase, ojp: Ojp) -> None:
    client.get(STATIONS, params={"q": "  Bern  ", "limit": "3"}, headers=auth(db))

    assert b"<Name>Bern</Name>" in ojp.bodies[0]
    assert b"<NumberOfResults>3</NumberOfResults>" in ojp.bodies[0]


@pytest.mark.parametrize(
    ("params", "fields"),
    [
        ({}, ["query.q"]),
        ({"q": ""}, ["query.q"]),
        ({"q": "x" * 65}, ["query.q"]),
        ({"q": "Bern", "limit": "0"}, ["query.limit"]),
        ({"q": "Bern", "limit": "21"}, ["query.limit"]),
        ({"q": "Bern", "limit": "five"}, ["query.limit"]),
    ],
)
def test_invalid_station_parameters(
    client: TestClient,
    db: FakeDatabase,
    ojp: Ojp,
    budget: FakeBudget,
    params: dict[str, str],
    fields: list[str],
) -> None:
    response = client.get(STATIONS, params=params, headers=auth(db))

    assert response.status_code == 422
    assert error(response) == {
        "code": "validation_error",
        "message_key": "errors.validation_error",
        "retryable": False,
        "fields": fields,
    }
    assert (ojp.calls, budget.acquired) == (0, 0)


@pytest.mark.parametrize("query", ["   ", "Bern\x07"])
def test_a_query_the_service_refuses(
    client: TestClient, db: FakeDatabase, ojp: Ojp, budget: FakeBudget, query: str
) -> None:
    response = client.get(STATIONS, params={"q": query}, headers=auth(db))

    assert response.status_code == 422
    assert error(response) == {
        "code": "invalid_query",
        "message_key": "errors.invalid_query",
        "retryable": False,
    }
    assert response.headers["Cache-Control"] == NO_STORE
    assert (ojp.calls, budget.acquired) == (0, 0)


def test_no_station_found_is_an_empty_list(client: TestClient, db: FakeDatabase, ojp: Ojp) -> None:
    empty = remove_all(LIR_XML, r"<PlaceResult>.*?</PlaceResult>")
    ojp.handler = lambda _: httpx.Response(200, content=empty)

    response = client.get(STATIONS, params={"q": "Nowhere"}, headers=auth(db))

    assert response.status_code == 200
    assert response.json() == {"source": "opentransportdata.swiss", "stations": []}


# --- connections --------------------------------------------------------------------------


def test_connections_are_found(client: TestClient, db: FakeDatabase, budget: FakeBudget) -> None:
    response = client.get(CONNECTIONS, params=SEARCH, headers=auth(db))

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == NO_STORE
    body = response.json()
    parsed = parse_trip(TR_XML)
    assert body["source"] == "opentransportdata.swiss"
    assert body["requested"] == {
        "local_date": "2026-12-09",
        "local_time": "08:00:00",
        "departure": "2026-12-09T08:00:00+01:00",
        "utc_offset": "+01:00",
        "ambiguous_time": False,
    }
    assert (body["skipped"], body["problem_codes"]) == (parsed.skipped, [])
    assert [c["trip_id"] for c in body["connections"]] == [c.trip_id for c in parsed.connections]
    for item, trip in zip(body["connections"], parsed.connections, strict=True):
        assert item["start_time"] == trip.start_time.isoformat()
        assert item["end_time"] == trip.end_time.isoformat()
        assert item["duration_seconds"] == trip.duration.total_seconds()
        assert item["transfers"] == trip.transfers
        assert item["has_unsupported_legs"] == trip.has_unsupported_legs
        assert [leg["kind"] for leg in item["legs"]] == [leg.kind for leg in trip.legs]
        assert [leg["leg_id"] for leg in item["legs"]] == [leg.leg_id for leg in trip.legs]
        for flag in ("cancelled", "infeasible", "delayed", "deviation", "unplanned"):
            assert item[flag] is getattr(trip, flag)
    assert budget.acquired == 1


def test_a_timed_leg_is_passed_on_as_received(client: TestClient, db: FakeDatabase) -> None:
    body = client.get(CONNECTIONS, params=SEARCH, headers=auth(db)).json()
    trip = parse_trip(TR_XML).connections[0]
    leg = next(leg for leg in trip.legs if leg.kind == "timed")
    item = next(item for item in body["connections"][0]["legs"] if item["leg_id"] == leg.leg_id)

    assert item["service_name"] == leg.service_name
    assert item["journey_ref"] == leg.journey_ref
    assert item["board"]["name"] == leg.board.name
    assert item["board"]["planned_quay"] == leg.board.planned_quay
    assert item["board"]["arrival"] is None
    assert item["board"]["departure"]["timetabled"] == leg.board.departure.timetabled.isoformat()  # type: ignore[union-attr]
    assert item["alight"]["departure"] is None
    assert len(item["intermediate"]) == len(leg.intermediate)


def test_an_unsupported_leg_is_passed_on_and_marked(
    client: TestClient, db: FakeDatabase, ojp: Ojp
) -> None:
    # As in test_trains_ojp_parser: a TransferLeg replaced by a ContinuousLeg.
    data = remove_all(TR_XML, r"<TransferLeg>.*?</TransferLeg>").decode("utf-8")
    old = "<Duration>PT4M</Duration>\n              \n"
    assert data.count(old) == 1
    data = data.replace(old, "<Duration>PT4M</Duration>\n              <ContinuousLeg/>\n")
    ojp.handler = lambda _: httpx.Response(200, content=data.encode("utf-8"))

    body = client.get(CONNECTIONS, params=SEARCH, headers=auth(db)).json()

    trips = [trip for trip in body["connections"] if trip["has_unsupported_legs"]]
    assert len(trips) == 1
    assert trips[0]["legs"][1] == {
        "kind": "unsupported",
        "leg_id": "2",
        "leg_type": "ContinuousLeg",
        "duration_seconds": 240,
    }
    assert body["skipped"] == 1


def test_no_price_seat_or_booking_field_exists(client: TestClient, db: FakeDatabase) -> None:
    stations = client.get(STATIONS, params={"q": "Bern"}, headers=auth(db)).json()
    connections = client.get(CONNECTIONS, params=SEARCH, headers=auth(db)).json()

    names = keys(stations) | keys(connections)
    assert not [name for name in names if FORBIDDEN_FIELDS.search(name)]
    schemas = client.app.openapi()["components"]["schemas"]  # type: ignore[attr-defined]
    # Every schema of the train answers (other modules, e.g. flight estimates, have their own
    # fields and their own tests).
    train_schemas = _referenced(schemas, ["StationsResponse", "ConnectionsResponse"])
    assert {
        "StationsResponse",
        "ConnectionsResponse",
        "ConnectionItem",
        "TimedLegItem",
    } <= train_schemas
    found = keys([schemas[name] for name in sorted(train_schemas)])
    assert not [name for name in found if FORBIDDEN_FIELDS.search(name)]


def _referenced(schemas: dict[str, Any], roots: list[str]) -> set[str]:
    """The named schemas reachable from ``roots`` through ``$ref``."""
    seen: set[str] = set()
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        pending += re.findall(r'"#/components/schemas/([^"]+)"', json.dumps(schemas[name]))
    return seen


def test_the_request_sent_to_ojp(client: TestClient, db: FakeDatabase, ojp: Ojp) -> None:
    client.get(CONNECTIONS, params=search(limit="4"), headers=auth(db, "it"))

    body = ojp.bodies[0]
    assert b"<OJPTripRequest>" in body
    assert b"<DepArrTime>2026-12-09T07:00:00Z</DepArrTime>" in body  # 08:00 CET
    assert b"8503000" in body and b"8507000" in body
    assert "Zürich HB".encode() in body
    assert b"<siri:Language>it</siri:Language>" in body
    assert b"<NumberOfResults>4</NumberOfResults>" in body


def test_summer_time_is_used_in_summer(client: TestClient, db: FakeDatabase, ojp: Ojp) -> None:
    body = client.get(CONNECTIONS, params=search(date="2026-07-01"), headers=auth(db)).json()

    assert body["requested"]["utc_offset"] == "+02:00"
    assert b"<DepArrTime>2026-07-01T06:00:00Z</DepArrTime>" in ojp.bodies[0]


def test_an_ambiguous_autumn_time_is_the_earlier_instant(
    client: TestClient, db: FakeDatabase, ojp: Ojp
) -> None:
    response = client.get(
        CONNECTIONS, params=search(date="2026-10-25", time="02:30"), headers=auth(db)
    )

    assert response.status_code == 200
    assert response.json()["requested"] == {
        "local_date": "2026-10-25",
        "local_time": "02:30:00",
        "departure": "2026-10-25T02:30:00+02:00",
        "utc_offset": "+02:00",
        "ambiguous_time": True,
    }
    assert b"<DepArrTime>2026-10-25T00:30:00Z</DepArrTime>" in ojp.bodies[0]


def test_a_nonexistent_spring_time_is_refused_with_a_suggestion(
    client: TestClient, db: FakeDatabase, ojp: Ojp, budget: FakeBudget
) -> None:
    response = client.get(
        CONNECTIONS, params=search(date="2026-03-29", time="02:30"), headers=auth(db)
    )

    assert response.status_code == 422
    assert error(response) == {
        "code": "nonexistent_local_time",
        "message_key": "errors.nonexistent_local_time",
        "retryable": False,
        "suggested_local_time": "03:00",
    }
    assert response.headers["Cache-Control"] == NO_STORE
    assert (ojp.calls, budget.acquired) == (0, 0)


@pytest.mark.parametrize(
    ("changes", "fields"),
    [
        ({"from": None}, ["query.from"]),
        ({"to": None, "to_name": None}, ["query.to", "query.to_name"]),
        ({"date": None, "time": None}, ["query.date", "query.time"]),
        ({"from": ""}, ["query.from"]),
        ({"from_name": "x" * 257}, ["query.from_name"]),
        ({"date": "2026-13-01"}, ["query.date"]),
        ({"date": "09.12.2026"}, ["query.date"]),
        ({"time": "25:00"}, ["query.time"]),
        ({"time": "8 Uhr"}, ["query.time"]),
        ({"limit": "0"}, ["query.limit"]),
        ({"limit": "21"}, ["query.limit"]),
    ],
)
def test_invalid_connection_parameters(
    client: TestClient,
    db: FakeDatabase,
    ojp: Ojp,
    budget: FakeBudget,
    changes: dict[str, str | None],
    fields: list[str],
) -> None:
    response = client.get(CONNECTIONS, params=search(**changes), headers=auth(db))

    assert response.status_code == 422
    assert error(response)["code"] == "validation_error"
    assert error(response)["fields"] == fields
    assert (ojp.calls, budget.acquired) == (0, 0)


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"to": "8503000"}, "same_station"),
        ({"to": " 8503000 "}, "same_station"),
        ({"from": "   "}, "invalid_station"),
        ({"to_name": "Bern\x00"}, "invalid_station"),
        ({"time": "08:00+01:00"}, "invalid_datetime"),
    ],
)
def test_connection_input_the_service_refuses(
    client: TestClient,
    db: FakeDatabase,
    ojp: Ojp,
    budget: FakeBudget,
    changes: dict[str, str],
    code: str,
) -> None:
    response = client.get(CONNECTIONS, params=search(**changes), headers=auth(db))

    assert response.status_code == 422
    assert error(response) == {"code": code, "message_key": f"errors.{code}", "retryable": False}
    assert (ojp.calls, budget.acquired) == (0, 0)


@pytest.mark.parametrize("local_time", ["00:00", "00:34"])
def test_a_departure_before_the_first_utc_instant_is_refused(
    client: TestClient, db: FakeDatabase, ojp: Ojp, budget: FakeBudget, local_time: str
) -> None:
    # 0001-01-01 in Europe/Zurich is local mean time +00:34:08: until 00:34:07 the UTC
    # instant would be in year 0, which datetime cannot hold.
    response = client.get(
        CONNECTIONS, params=search(date="0001-01-01", time=local_time), headers=auth(db)
    )

    assert response.status_code == 422
    assert error(response) == {
        "code": "invalid_datetime",
        "message_key": "errors.invalid_datetime",
        "retryable": False,
    }
    assert response.headers["Cache-Control"] == NO_STORE
    assert (ojp.calls, budget.acquired) == (0, 0)


def test_the_first_representable_instant_is_searched(
    client: TestClient, db: FakeDatabase, ojp: Ojp
) -> None:
    response = client.get(
        CONNECTIONS, params=search(date="0001-01-01", time="00:34:08"), headers=auth(db)
    )

    assert response.status_code == 200
    assert b"<DepArrTime>0001-01-01T00:00:00Z</DepArrTime>" in ojp.bodies[0]


def test_no_connection_found_is_an_empty_list(
    client: TestClient, db: FakeDatabase, ojp: Ojp
) -> None:
    empty = remove_all(TR_XML, r"<TripResult>.*?</TripResult>")
    ojp.handler = lambda _: httpx.Response(200, content=empty)

    response = client.get(CONNECTIONS, params=SEARCH, headers=auth(db))

    assert response.status_code == 200
    body = response.json()
    assert (body["connections"], body["skipped"], body["problem_codes"]) == ([], 0, [])


# --- provider and budget errors -----------------------------------------------------------


def raise_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("fake timeout", request=request)


def raise_connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("fake connection refused", request=request)


STATUS_FALSE = remove_all(TR_XML, r"<OJPTripDelivery>.*</OJPTripDelivery>").replace(
    b"<siri:ProducerRef>MENTZ</siri:ProducerRef>",
    b"<siri:ProducerRef>MENTZ</siri:ProducerRef><siri:Status>false</siri:Status>",
)

PROVIDER_FAILURES = [
    (raise_timeout, 504, "provider_timeout", True),
    (raise_connect_error, 503, "provider_unavailable", True),
    (lambda _: httpx.Response(500), 503, "provider_unavailable", True),
    (lambda _: httpx.Response(503), 503, "provider_unavailable", True),
    (lambda _: httpx.Response(429), 503, "provider_busy", True),
    (lambda _: httpx.Response(401), 502, "provider_error", False),
    (lambda _: httpx.Response(403), 502, "provider_error", False),
    (
        lambda _: httpx.Response(302, headers={"Location": "https://example.org"}),
        502,
        "provider_error",
        False,
    ),
    (lambda _: httpx.Response(200, content=b""), 502, "provider_error", False),
    (lambda _: httpx.Response(200, content=b"<OJP><broken"), 502, "provider_error", False),
    (lambda _: httpx.Response(200, content=STATUS_FALSE), 502, "provider_error", False),
]


@pytest.mark.parametrize(("handler", "status", "code", "retryable"), PROVIDER_FAILURES)
@pytest.mark.parametrize(("url", "params"), [(STATIONS, {"q": "Bern"}), (CONNECTIONS, SEARCH)])
def test_ojp_failures_give_a_clear_error_and_no_data(
    client: TestClient,
    db: FakeDatabase,
    ojp: Ojp,
    handler: Callable[[httpx.Request], httpx.Response],
    status: int,
    code: str,
    retryable: bool,
    url: str,
    params: dict[str, str],
) -> None:
    ojp.handler = handler

    response = client.get(url, params=params, headers=auth(db))

    assert response.status_code == status
    assert response.json() == {
        "error": {"code": code, "message_key": f"errors.{code}", "retryable": retryable}
    }
    assert response.headers["Cache-Control"] == NO_STORE
    assert ojp.calls == 1  # no retry: every request costs a budget slot


class UnlistedProviderError(ProviderError):
    """A provider error kind the router's table does not know."""


@pytest.mark.parametrize(
    "failure",
    [
        UnlistedProviderError("ojp", "fake-internal-reason-0001"),
        ProviderError("ojp", "fake-internal-reason-0002"),
    ],
)
def test_an_unlisted_provider_error_is_a_uniform_502(
    client: TestClient, db: FakeDatabase, ojp: Ojp, budget: FakeBudget, failure: ProviderError
) -> None:
    budget.error = failure

    response = client.get(CONNECTIONS, params=SEARCH, headers=auth(db))

    assert response.status_code == 502
    assert response.json() == {
        "error": {
            "code": "provider_error",
            "message_key": "errors.provider_error",
            "retryable": False,
        }
    }
    assert response.headers["Cache-Control"] == NO_STORE
    assert "Retry-After" not in response.headers
    assert "fake-internal-reason" not in response.text
    assert ojp.calls == 0


def test_ojp_retry_after_is_passed_on(client: TestClient, db: FakeDatabase, ojp: Ojp) -> None:
    ojp.handler = lambda _: httpx.Response(429, headers={"Retry-After": "30"})

    response = client.get(CONNECTIONS, params=SEARCH, headers=auth(db))

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"


@pytest.mark.parametrize(("url", "params"), [(STATIONS, {"q": "Bern"}), (CONNECTIONS, SEARCH)])
def test_a_full_budget_stops_the_search(
    client: TestClient,
    db: FakeDatabase,
    ojp: Ojp,
    budget: FakeBudget,
    url: str,
    params: dict[str, str],
) -> None:
    budget.error = ProviderRateLimited("ojp", "budget_minute", retry_after=17)

    response = client.get(url, params=params, headers=auth(db))

    assert response.status_code == 503
    assert error(response) == {
        "code": "provider_busy",
        "message_key": "errors.provider_busy",
        "retryable": True,
    }
    assert response.headers["Retry-After"] == "17"
    assert ojp.calls == 0


def test_an_unavailable_budget_stops_the_search(
    client: TestClient, db: FakeDatabase, ojp: Ojp, budget: FakeBudget
) -> None:
    budget.error = ProviderUnavailable("ojp", "budget_unavailable")

    response = client.get(CONNECTIONS, params=SEARCH, headers=auth(db))

    assert response.status_code == 503
    assert error(response)["code"] == "provider_unavailable"
    assert "Retry-After" not in response.headers
    assert ojp.calls == 0


# --- cache --------------------------------------------------------------------------------


def test_an_identical_connection_search_is_answered_from_the_cache(
    client: TestClient, db: FakeDatabase, ojp: Ojp, budget: FakeBudget, cache_clock: MonotonicClock
) -> None:
    first = client.get(CONNECTIONS, params=SEARCH, headers=auth(db))
    cache_clock.now += CONNECTIONS_TTL - 0.5
    second = client.get(CONNECTIONS, params=SEARCH, headers=auth(db))

    assert second.json() == first.json()
    assert (ojp.calls, budget.acquired) == (1, 1)

    cache_clock.now += 0.5  # 60 s after the answer: expired
    client.get(CONNECTIONS, params=SEARCH, headers=auth(db))
    assert (ojp.calls, budget.acquired) == (2, 2)


def test_an_identical_station_search_is_answered_from_the_cache(
    client: TestClient, db: FakeDatabase, ojp: Ojp, budget: FakeBudget, cache_clock: MonotonicClock
) -> None:
    client.get(STATIONS, params={"q": "Bern"}, headers=auth(db))
    client.get(STATIONS, params={"q": " Bern "}, headers=auth(db))  # same after trimming
    cache_clock.now += STATIONS_TTL - 0.5
    client.get(STATIONS, params={"q": "Bern"}, headers=auth(db))
    assert ojp.calls == 1

    cache_clock.now += 0.5
    client.get(STATIONS, params={"q": "Bern"}, headers=auth(db))
    assert (ojp.calls, budget.acquired) == (2, 2)


def test_users_searching_in_the_same_ojp_language_share_entries(
    client: TestClient, db: FakeDatabase, ojp: Ojp
) -> None:
    client.get(STATIONS, params={"q": "Bern"}, headers=auth(db, "en"))
    client.get(STATIONS, params={"q": "Bern"}, headers=auth(db, "ru"))  # ru searches in en
    assert ojp.calls == 1

    client.get(STATIONS, params={"q": "Bern"}, headers=auth(db, "de"))
    assert ojp.calls == 2


@pytest.mark.parametrize(
    "changes",
    [
        {"from": "8500010"},
        {"from_name": "Zürich Hauptbahnhof"},
        {"to": "8500218"},
        {"to_name": "Bern Bahnhof"},
        {"date": "2026-12-10"},
        {"time": "08:01"},
        {"limit": "6"},
    ],
)
def test_a_different_connection_search_is_not_served_from_the_cache(
    client: TestClient, db: FakeDatabase, ojp: Ojp, changes: dict[str, str]
) -> None:
    client.get(CONNECTIONS, params=SEARCH, headers=auth(db))
    client.get(CONNECTIONS, params=search(**changes), headers=auth(db))

    assert ojp.calls == 2


def test_the_same_departure_written_differently_is_one_entry(
    client: TestClient, db: FakeDatabase, ojp: Ojp
) -> None:
    client.get(CONNECTIONS, params=search(time="08:00"), headers=auth(db))
    client.get(CONNECTIONS, params=search(time="08:00:00"), headers=auth(db))

    assert ojp.calls == 1


def test_departures_differing_below_a_second_are_one_request(
    client: TestClient, db: FakeDatabase, ojp: Ojp
) -> None:
    client.get(CONNECTIONS, params=search(time="08:00:30.5"), headers=auth(db))
    client.get(CONNECTIONS, params=search(time="08:00:30.9"), headers=auth(db))
    client.get(CONNECTIONS, params=search(time="08:00:30"), headers=auth(db))
    assert ojp.calls == 1
    assert b"<DepArrTime>2026-12-09T07:00:30Z</DepArrTime>" in ojp.bodies[0]

    client.get(CONNECTIONS, params=search(time="08:00:31"), headers=auth(db))
    assert ojp.calls == 2
    assert b"<DepArrTime>2026-12-09T07:00:31Z</DepArrTime>" in ojp.bodies[1]


def test_results_with_problem_codes_are_not_cached(
    client: TestClient, db: FakeDatabase, ojp: Ojp
) -> None:
    anchor = b"<CalcTime>583</CalcTime>"
    with_problem = TR_XML.replace(
        anchor,
        b"<siri:Status>true</siri:Status><ErrorCondition>"
        b"<OJPGenericProblemType>OJPGENERIC_FEATURENOTSUPPORTED</OJPGenericProblemType>"
        b"</ErrorCondition>" + anchor,
    )
    assert with_problem != TR_XML
    ojp.handler = lambda _: httpx.Response(200, content=with_problem)

    first = client.get(CONNECTIONS, params=SEARCH, headers=auth(db))
    client.get(CONNECTIONS, params=SEARCH, headers=auth(db))

    assert first.json()["problem_codes"] == ["OJPGENERIC_FEATURENOTSUPPORTED"]
    assert len(first.json()["connections"]) == 3
    assert ojp.calls == 2


def test_failures_are_not_cached(client: TestClient, db: FakeDatabase, ojp: Ojp) -> None:
    ojp.handler = lambda _: httpx.Response(500)
    assert client.get(CONNECTIONS, params=SEARCH, headers=auth(db)).status_code == 503

    ojp.handler = None
    assert client.get(CONNECTIONS, params=SEARCH, headers=auth(db)).status_code == 200
    assert ojp.calls == 2


def test_a_cached_answer_is_served_while_the_budget_is_unavailable(
    client: TestClient, db: FakeDatabase, ojp: Ojp, budget: FakeBudget
) -> None:
    first = client.get(CONNECTIONS, params=SEARCH, headers=auth(db))
    budget.error = ProviderUnavailable("ojp", "budget_unavailable")  # PostgreSQL down

    cached = client.get(CONNECTIONS, params=SEARCH, headers=auth(db))
    missed = client.get(CONNECTIONS, params=search(time="09:00"), headers=auth(db))

    assert (cached.status_code, cached.json()) == (200, first.json())
    assert (missed.status_code, error(missed)["code"]) == (503, "provider_unavailable")
    assert ojp.calls == 1


def test_an_ambiguous_time_is_cached_as_the_instant_searched(
    client: TestClient, db: FakeDatabase, ojp: Ojp
) -> None:
    """The service searches the earlier instant (CEST); the same request again is one
    entry, and the hour later in CET (03:30 is unambiguous, 02:30 UTC) is another."""
    client.get(CONNECTIONS, params=search(date="2026-10-25", time="02:30"), headers=auth(db))
    client.get(CONNECTIONS, params=search(date="2026-10-25", time="02:30:00"), headers=auth(db))
    assert ojp.calls == 1

    client.get(CONNECTIONS, params=search(date="2026-10-25", time="03:30"), headers=auth(db))
    assert ojp.calls == 2
    assert b"<DepArrTime>2026-10-25T02:30:00Z</DepArrTime>" in ojp.bodies[1]


# --- logs and OpenAPI ---------------------------------------------------------------------


def test_search_input_is_not_logged(
    client: TestClient, db: FakeDatabase, ojp: Ojp, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    marker = "Fakehausen-4711"
    client.get(STATIONS, params={"q": marker}, headers=auth(db))
    client.get(CONNECTIONS, params=search(from_name=marker), headers=auth(db))
    ojp.handler = lambda _: httpx.Response(500)
    client.get(STATIONS, params={"q": marker + "x"}, headers=auth(db))
    client.get(CONNECTIONS, params=search(from_name=marker, time="09:00"), headers=auth(db))

    assert ojp.calls == 4
    assert marker not in caplog.text
    assert "8503000" not in caplog.text


def test_the_endpoints_are_documented_in_openapi(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()

    stations = schema["paths"][STATIONS]["get"]
    connections = schema["paths"][CONNECTIONS]["get"]
    assert {p["name"] for p in stations["parameters"]} == {"q", "limit"}
    assert {p["name"] for p in connections["parameters"]} == {
        "from",
        "from_name",
        "to",
        "to_name",
        "date",
        "time",
        "limit",
    }
    for operation in (stations, connections):
        assert set(operation["responses"]) == {"200", "401", "422", "429", "502", "503", "504"}
        assert operation["tags"] == ["trains"]
    assert "StationsResponse" in schema["components"]["schemas"]
    assert "ConnectionsResponse" in schema["components"]["schemas"]


# --- Cache-Control: no-store on every trains response -------------------------------------


class FailingService:
    """Stands in for TrainsService: every search fails unexpectedly (an unhandled 500)."""

    async def search_stations(self, *_: object, **__: object) -> None:
        raise RuntimeError("fake-unexpected-failure")

    async def aclose(self) -> None:
        return None


def assert_no_store(response: httpx.Response) -> None:
    assert response.headers.get_list("Cache-Control") == [NO_STORE], response.status_code


@pytest.mark.parametrize(("url", "params"), [(STATIONS, {"q": "Bern"}), (CONNECTIONS, SEARCH)])
def test_no_store_on_success_and_on_errors_of_the_router(
    client: TestClient,
    db: FakeDatabase,
    ojp: Ojp,
    budget: FakeBudget,
    url: str,
    params: dict[str, str],
) -> None:
    answers = [client.get(url, params=params, headers=auth(db))]  # 200
    ojp.handler = lambda _: httpx.Response(500)
    answers.append(client.get(url, params=params | {"limit": "7"}, headers=auth(db)))  # 503
    ojp.handler = raise_timeout
    answers.append(client.get(url, params=params | {"limit": "8"}, headers=auth(db)))  # 504
    ojp.handler = lambda _: httpx.Response(401)
    answers.append(client.get(url, params=params | {"limit": "9"}, headers=auth(db)))  # 502
    budget.error = ProviderRateLimited("ojp", "budget_minute", retry_after=5)
    answers.append(client.get(url, params=params | {"limit": "11"}, headers=auth(db)))  # 503

    assert [answer.status_code for answer in answers] == [200, 503, 504, 502, 503]
    for answer in answers:
        assert_no_store(answer)


@pytest.mark.parametrize("url", [STATIONS, CONNECTIONS])
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer fake-not-a-token"}])
def test_no_store_on_401_of_the_session_middleware(
    client: TestClient, url: str, headers: dict[str, str]
) -> None:
    response = client.get(url, params={"q": "Bern"}, headers=headers)

    assert response.status_code == 401
    assert_no_store(response)


@pytest.mark.parametrize(("url", "params"), [(STATIONS, {}), (CONNECTIONS, {"from": "8503000"})])
def test_no_store_on_422_validation_error(
    client: TestClient, db: FakeDatabase, url: str, params: dict[str, str]
) -> None:
    response = client.get(url, params=params, headers=auth(db))

    assert (response.status_code, error(response)["code"]) == (422, "validation_error")
    assert_no_store(response)


def test_no_store_on_429_of_the_per_user_limit(
    users: UsersService, db: FakeDatabase, ojp: Ojp, budget: FakeBudget
) -> None:
    settings = load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_marker=FAKE_MARKER,
        rate_limit_api_per_minute=1,
        **FAKE_SECRETS,
    )
    app = build(settings, users, trains=trains_service(ojp, budget, MonotonicClock()))
    with TestClient(app, raise_server_exceptions=False) as client:
        client.get(STATIONS, params={"q": "Bern"}, headers=auth(db))
        limited = client.get(CONNECTIONS, params=SEARCH, headers=auth(db))

    assert limited.status_code == 429
    assert "Retry-After" in limited.headers
    assert_no_store(limited)


def test_no_store_on_503_without_train_settings(
    settings: Settings, users: UsersService, db: FakeDatabase
) -> None:
    with TestClient(build(settings, users), raise_server_exceptions=False) as client:
        for url, params in ((STATIONS, {"q": "Bern"}), (CONNECTIONS, SEARCH)):
            response = client.get(url, params=params, headers=auth(db))
            assert response.status_code == 503
            assert_no_store(response)


def test_no_store_on_an_unhandled_500(
    settings: Settings, users: UsersService, db: FakeDatabase
) -> None:
    app = build(settings, users, trains=FailingService())
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(STATIONS, params={"q": "Bern"}, headers=auth(db))

    assert (response.status_code, error(response)["code"]) == (500, "internal_error")
    assert "fake-unexpected-failure" not in response.text
    assert_no_store(response)


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("POST", STATIONS, 405),
        ("DELETE", CONNECTIONS, 405),
        ("GET", "/api/v1/trains", 404),
        ("GET", "/api/v1/trains/unknown", 404),
    ],
)
def test_no_store_on_other_answers_under_the_prefix(
    client: TestClient, db: FakeDatabase, method: str, path: str, status: int
) -> None:
    response = client.request(method, path, headers=auth(db))

    assert response.status_code == status
    assert_no_store(response)


def test_no_store_with_a_root_path(
    settings: Settings, users: UsersService, db: FakeDatabase, ojp: Ojp, budget: FakeBudget
) -> None:
    app = build(settings, users, trains=trains_service(ojp, budget, MonotonicClock()))
    with TestClient(app, root_path="/proxy", raise_server_exceptions=False) as client:
        ok = client.get(STATIONS, params={"q": "Bern"}, headers=auth(db))
        unauthorized = client.get(STATIONS, params={"q": "Bern"})

    assert (ok.status_code, unauthorized.status_code) == (200, 401)
    assert_no_store(ok)
    assert_no_store(unauthorized)


@pytest.mark.parametrize(
    ("path", "authorized", "status"),
    [
        ("/health", False, 200),
        ("/api/v1/health", False, 200),
        ("/api/v1/me", False, 401),
        ("/api/v1/places?q=Bern", False, 401),
        ("/api/v1/trainsx", False, 401),  # only /trains and below
        ("/api/v1/trains-x/stations", False, 401),
        ("/api/v1/unknown", True, 404),
    ],
)
def test_other_paths_keep_their_cache_policy(
    client: TestClient, db: FakeDatabase, path: str, authorized: bool, status: int
) -> None:
    response = client.get(path, headers=auth(db) if authorized else {})

    assert response.status_code == status
    assert "Cache-Control" not in response.headers


def test_other_endpoints_keep_their_own_no_store(client: TestClient, db: FakeDatabase) -> None:
    # /me and /places set no-store themselves (unchanged): one header, not two.
    for path in ("/api/v1/me", "/api/v1/places/swiss-departures"):
        response = client.get(path, headers=auth(db))
        assert response.status_code in (200, 503), path
        assert response.headers.get_list("Cache-Control") == [NO_STORE]


# --- SBB timetable links ---------------------------------------------------------

MINIAPP_URL = "https://app.example.test/"


@pytest.fixture
def linked_client(
    users: UsersService, ojp: Ojp, budget: FakeBudget, cache_clock: MonotonicClock
) -> Iterator[TestClient]:
    """The app with ``MINIAPP_URL`` set, so ``/out`` links can be built."""
    settings = load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_marker=FAKE_MARKER,
        trains_enabled=True,
        miniapp_url=MINIAPP_URL,
        **FAKE_SECRETS,
    )
    app = build(settings, users, trains=trains_service(ojp, budget, cache_clock))
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _runnable(body: dict[str, Any]) -> list[dict[str, Any]]:
    """The connections that are neither cancelled nor infeasible (they get no SBB link)."""
    found = [c for c in body["connections"] if not (c["cancelled"] or c["infeasible"])]
    assert found
    return found


def _sbb_target(link: str) -> str:
    parts = urlsplit(link)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "app.example.test", "/out")
    return dict(parse_qsl(parts.query, strict_parsing=True))["u"]


def test_each_connection_has_a_signed_sbb_link(linked_client: TestClient, db: FakeDatabase) -> None:
    response = linked_client.get(CONNECTIONS, params=SEARCH, headers=auth(db, "de"))

    assert response.status_code == 200
    parsed = parse_trip(TR_XML)
    for item, trip in zip(response.json()["connections"], parsed.connections, strict=True):
        if trip.cancelled or trip.infeasible:
            assert item["sbb_url"] is None
            continue
        first = next(leg for leg in trip.legs if leg.kind == "timed")
        assert first.board.departure is not None
        planned = first.board.departure.timetabled.astimezone(ZURICH)
        assert _sbb_target(item["sbb_url"]) == (
            "https://www.sbb.ch/de?von=Z%C3%BCrich%20HB&nach=Bern"
            f"&day={planned:%Y-%m-%d}&time={planned:%H_%M}&moment=dep"
        )


def test_the_sbb_link_uses_the_timetabled_not_the_estimated_time(
    linked_client: TestClient, db: FakeDatabase
) -> None:
    # The saved answer: the first trip is timetabled 09:31 and estimated 09:31:30, the
    # second timetabled 09:33 and starts (estimated) 09:34; the third is in summer time.
    body = linked_client.get(CONNECTIONS, params=SEARCH, headers=auth(db)).json()

    times = [_sbb_target(item["sbb_url"]).split("&day=")[1] for item in body["connections"][:2]]
    assert times == ["2025-03-26&time=09_31&moment=dep", "2025-03-26&time=09_33&moment=dep"]
    assert [item["start_time"] for item in body["connections"][:2]] == [
        "2025-03-26T09:31:30+01:00",
        "2025-03-26T09:34:00+01:00",
    ]


@pytest.mark.parametrize(
    ("language", "path"),
    [("de", "/de"), ("fr", "/fr"), ("it", "/it"), ("en", "/en"), ("ru", "/en")],
)
def test_the_sbb_link_follows_the_interface_language(
    linked_client: TestClient, db: FakeDatabase, language: str, path: str
) -> None:
    body = linked_client.get(CONNECTIONS, params=SEARCH, headers=auth(db, language)).json()

    for item in _runnable(body):
        assert urlsplit(_sbb_target(item["sbb_url"])).path == path


def test_the_out_round_trip_redirects_to_exactly_the_sbb_target(
    linked_client: TestClient, db: FakeDatabase
) -> None:
    params = search(from_name="Zürich HB", to_name="Biel/Bienne (BE)")
    body = linked_client.get(CONNECTIONS, params=params, headers=auth(db, "it")).json()

    for item in _runnable(body):
        link = item["sbb_url"]
        target = _sbb_target(link)
        assert "%25" not in target  # encoded once: no %2522 / %253A in the SBB target
        assert "von=Z%C3%BCrich%20HB&nach=Biel%2FBienne%20%28BE%29&" in target
        assert is_allowed_target(target)
        parts = urlsplit(link)
        redirect = linked_client.get(f"{parts.path}?{parts.query}", follow_redirects=False)
        assert redirect.status_code == 302
        assert redirect.headers["Location"] == target


def test_without_miniapp_url_the_connections_have_no_sbb_link(
    client: TestClient, db: FakeDatabase
) -> None:
    response = client.get(CONNECTIONS, params=SEARCH, headers=auth(db))

    assert response.status_code == 200
    connections = response.json()["connections"]
    assert connections
    assert all(item["sbb_url"] is None for item in connections)


def test_without_the_signing_key_the_connections_have_no_sbb_link(
    users: UsersService, ojp: Ojp, budget: FakeBudget, cache_clock: MonotonicClock, db: FakeDatabase
) -> None:
    secrets = {
        name: value for name, value in FAKE_SECRETS.items() if name != "outbound_signing_key"
    }
    settings = load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_marker=FAKE_MARKER,
        trains_enabled=True,
        miniapp_url=MINIAPP_URL,
        **secrets,
    )
    app = build(settings, users, trains=trains_service(ojp, budget, cache_clock))
    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.get(CONNECTIONS, params=SEARCH, headers=auth(db))

    assert response.status_code == 200
    connections = response.json()["connections"]
    assert connections
    assert all(item["sbb_url"] is None for item in connections)
    assert [c["trip_id"] for c in connections] == [
        c.trip_id for c in parse_trip(TR_XML).connections
    ]


def test_a_cached_answer_also_gets_sbb_links(
    linked_client: TestClient, db: FakeDatabase, budget: FakeBudget
) -> None:
    # English and Russian search OJP in English: the second answer comes from the cache.
    first = linked_client.get(CONNECTIONS, params=SEARCH, headers=auth(db, "en")).json()
    second = linked_client.get(CONNECTIONS, params=SEARCH, headers=auth(db, "ru")).json()

    assert budget.acquired == 1
    assert first["connections"] == second["connections"]
    assert all(_sbb_target(item["sbb_url"]) for item in _runnable(second))


def test_cancelled_and_infeasible_connections_get_no_sbb_link(
    linked_client: TestClient, db: FakeDatabase
) -> None:
    # The saved answer has one trip marked <Infeasible>true</Infeasible>.
    body = linked_client.get(CONNECTIONS, params=SEARCH, headers=auth(db)).json()

    flagged = [c for c in body["connections"] if c["cancelled"] or c["infeasible"]]
    assert flagged
    assert all(item["sbb_url"] is None for item in flagged)
    assert len(_runnable(body)) + len(flagged) == len(body["connections"])


def test_sbb_links_need_no_travelpayouts_marker(
    users: UsersService, db: FakeDatabase, ojp: Ojp, budget: FakeBudget, cache_clock: MonotonicClock
) -> None:
    # /out links need only OUTBOUND_SIGNING_KEY and MINIAPP_URL (Feature.OUTBOUND_REDIRECT);
    # the Travelpayouts marker belongs to flights and is deliberately not set here.
    settings = load_settings(
        _env_file=None,
        app_env="test",
        trains_enabled=True,
        miniapp_url=MINIAPP_URL,
        **FAKE_SECRETS,
    )
    assert settings.travelpayouts_marker is None
    app = build(settings, users, trains=trains_service(ojp, budget, cache_clock))
    with TestClient(app, raise_server_exceptions=False) as client:
        body = client.get(CONNECTIONS, params=SEARCH, headers=auth(db, "de")).json()

    for item in _runnable(body):
        target = _sbb_target(item["sbb_url"])
        assert target.startswith("https://www.sbb.ch/de?von=Z%C3%BCrich%20HB&nach=Bern&day=")
        assert is_allowed_target(target)
