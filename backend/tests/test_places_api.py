"""``GET /api/v1/places`` and the ``kind`` filter of ``PlacesService.find``.

The endpoint is tested over the real catalog (``data/places/places.json``): expected
names come from the catalog itself, nothing is invented. Users come from the real
``UsersService`` over the in-memory database of ``tests/test_users.py``; tokens from the
real ``SessionTokenService``. Time is fixed.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import Settings, load_settings
from app.core.errors import error_body
from app.main import create_app
from app.modules.auth import SessionTokenService
from app.modules.places import PlaceKind, PlacesService, parse_catalog
from app.modules.places.models import LANGUAGES
from app.modules.users import UsersService
from tests.fakes import FAKE_MARKER, FAKE_SECRETS
from tests.test_auth_api import init_data
from tests.test_places import _airport, _catalog, _city
from tests.test_users import Clock, FakeDatabase

URL = "/api/v1/places"
NOW = 1_800_000_000
TTL = 43_200
TELEGRAM_ID = 777_000_111  # the user of init_data()
USERS = {"fr": 1001, "de": 1002, "it": 1003, "en": 1004, "ru": 1005}
ITEM_KEYS = {
    "code",
    "kind",
    "name",
    "display_name",
    "display_lang",
    "country",
    "city_code",
    "airports",
}
tokens = SessionTokenService(FAKE_SECRETS["session_signing_key"], TTL)


@pytest.fixture(scope="module")
def catalog_service() -> PlacesService:
    return PlacesService.from_file()


@pytest.fixture
def db() -> FakeDatabase:
    database = FakeDatabase(Clock())
    with database.unit_of_work() as repo:
        repo.get_or_create(TELEGRAM_ID, "fr")
        for language, telegram_user_id in USERS.items():
            repo.get_or_create(telegram_user_id, language)
    return database


@pytest.fixture
def users(db: FakeDatabase) -> UsersService:
    return UsersService(db.unit_of_work)


def build(settings: Settings, users: UsersService, **kwargs: object) -> FastAPI:
    return create_app(settings, users=users, clock=lambda: NOW, **kwargs)  # type: ignore[arg-type]


@pytest.fixture
def client(settings: Settings, users: UsersService) -> Iterator[TestClient]:
    with TestClient(build(settings, users), raise_server_exceptions=False) as test_client:
        yield test_client


def auth(db: FakeDatabase, language: str = "fr") -> dict[str, str]:
    telegram_user_id = USERS[language]
    token = tokens.issue(db.users[telegram_user_id].id, telegram_user_id, now=NOW).token
    return {"Authorization": f"Bearer {token}"}


def codes(response: object) -> list[str]:
    return [item["code"] for item in response.json()["items"]]  # type: ignore[attr-defined]


def expected_items(service: PlacesService, query: str, language: str, **kwargs: object) -> list:
    return [
        {
            "code": p.code,
            "kind": p.kind.value,
            "name": p.name,
            "display_name": p.display_name,
            "display_lang": p.display_lang,
            "country": p.country,
            "city_code": p.city_code,
            "airports": list(p.airports),
        }
        for p in service.find(query, language, **kwargs)  # type: ignore[arg-type]
    ]


# --- PlacesService.find(kind=...) ---------------------------------------------------------


def test_find_without_kind_is_unchanged(catalog_service: PlacesService) -> None:
    assert [p.code for p in catalog_service.find("Paris", "fr")] == ["PAR", "CDG", "ORY", "BVA"]
    assert catalog_service.find("Paris", "fr") == catalog_service.find("Paris", "fr", kind=None)


def test_find_kind_city_and_airport(catalog_service: PlacesService) -> None:
    cities = catalog_service.find("Paris", "fr", kind=PlaceKind.CITY)
    airports = catalog_service.find("Paris", "fr", kind=PlaceKind.AIRPORT)

    assert [p.code for p in cities] == ["PAR"]
    assert [p.code for p in airports] == ["CDG", "ORY", "BVA"]
    assert all(p.kind is PlaceKind.CITY for p in cities)
    assert all(p.kind is PlaceKind.AIRPORT for p in airports)


def _synthetic() -> PlacesService:
    named = {lang: "Foo" for lang in LANGUAGES}
    return PlacesService(
        parse_catalog(
            _catalog(
                _airport("AAA", names=named),
                _airport("AAB", names=named),
                _airport("AAC", names=named),
                _city("CCC", ["DDD"], names={lang: "Foo Bar" for lang in LANGUAGES}),
                _airport("DDD", city_code="CCC", names={lang: "Dddd" for lang in LANGUAGES}),
            )
        )
    )


def test_find_kind_is_applied_before_the_limit() -> None:
    service = _synthetic()
    # Rank 1 (exact "Foo"): three airports; rank 2 (words): the city, then its airport.
    assert [p.code for p in service.find("Foo", "en")] == ["AAA", "AAB", "AAC", "CCC", "DDD"]

    assert [p.code for p in service.find("Foo", "en", limit=1, kind=PlaceKind.CITY)] == ["CCC"]
    assert [p.code for p in service.find("Foo", "en", limit=2, kind=PlaceKind.AIRPORT)] == [
        "AAA",
        "AAB",
    ]


def test_find_kind_airport_keeps_the_airports_of_a_matching_city() -> None:
    service = _synthetic()

    assert [p.code for p in service.find("Foo Bar", "en", kind=PlaceKind.AIRPORT)] == ["DDD"]
    assert [p.code for p in service.find("Foo Bar", "en", kind=PlaceKind.CITY)] == ["CCC"]


# --- Authorization ------------------------------------------------------------------------


def test_places_needs_a_session(client: TestClient) -> None:
    for headers in ({}, {"Authorization": "Bearer garbage"}, {"Authorization": "Basic x"}):
        response = client.get(URL, params={"q": "Geneva"}, headers=headers)
        assert response.status_code == 401
        assert response.json() == error_body("unauthorized")
        assert response.headers["www-authenticate"] == "Bearer"


def test_no_bypass_through_methods_slashes_or_root_path(
    settings: Settings, users: UsersService, db: FakeDatabase
) -> None:
    app = build(settings, users)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        assert test_client.post(URL, params={"q": "GVA"}).status_code == 401
        assert test_client.get(URL + "/", params={"q": "GVA"}).status_code == 401
        assert test_client.post(URL, params={"q": "GVA"}, headers=auth(db)).status_code == 405
    with TestClient(app, root_path="/prefix") as prefixed:
        assert prefixed.get("/prefix" + URL, params={"q": "GVA"}).status_code == 401
        assert (
            prefixed.get("/prefix" + URL, params={"q": "GVA"}, headers=auth(db)).status_code == 200
        )


def test_session_from_the_auth_endpoint_opens_places(client: TestClient) -> None:
    exchange = client.post("/api/v1/auth/telegram", json={"init_data": init_data()})
    token = exchange.json()["access_token"]

    response = client.get(URL, params={"q": "GVA"}, headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    assert codes(response) == ["GVA"]


# --- Search -------------------------------------------------------------------------------


@pytest.mark.parametrize("query", ["Genf", "Genève", "Ginevra", "Geneva", "Женева", "gva"])
def test_geneva_in_every_language_finds_gva(
    client: TestClient, db: FakeDatabase, catalog_service: PlacesService, query: str
) -> None:
    response = client.get(URL, params={"q": query}, headers=auth(db, "de"))

    assert response.status_code == 200
    first = response.json()["items"][0]
    gva = catalog_service.catalog.by_code["GVA"]
    assert first["code"] == "GVA"
    assert first["display_lang"] == "de"
    assert first["name"] == gva.names["de"]
    assert first["display_name"] == f"{gva.names['de']} (GVA)"


def test_city_search_returns_the_city_then_its_airports(
    client: TestClient, db: FakeDatabase, catalog_service: PlacesService
) -> None:
    response = client.get(URL, params={"q": "Paris"}, headers=auth(db))

    assert codes(response) == ["PAR", "CDG", "ORY", "BVA"]
    assert response.json()["items"] == expected_items(catalog_service, "Paris", "fr", limit=10)
    city = response.json()["items"][0]
    assert (city["kind"], city["city_code"], city["airports"]) == ("city", None, ["CDG", "ORY"])
    assert response.json()["items"][1]["city_code"] == "PAR"


def test_airport_search_by_code(client: TestClient, db: FakeDatabase) -> None:
    response = client.get(URL, params={"q": "zrh"}, headers=auth(db))

    assert codes(response) == ["ZRH"]
    assert response.json()["items"][0]["kind"] == "airport"
    assert response.json()["items"][0]["country"] == "CH"


@pytest.mark.parametrize("query", ["Atlantis", "XXX", "Parix", "Genfx", "   ", "!!!", "BRN"])
def test_no_match_is_an_empty_list_without_approximations(
    client: TestClient, db: FakeDatabase, query: str
) -> None:
    response = client.get(URL, params={"q": query}, headers=auth(db))

    assert response.status_code == 200
    assert response.json() == {"items": []}
    assert response.headers["cache-control"] == "no-store"


# --- kind ---------------------------------------------------------------------------------


def test_kind_filter(client: TestClient, db: FakeDatabase) -> None:
    headers = auth(db)

    assert codes(client.get(URL, params={"q": "Paris", "kind": "city"}, headers=headers)) == ["PAR"]
    airports = client.get(URL, params={"q": "Paris", "kind": "airport"}, headers=headers)
    assert codes(airports) == ["CDG", "ORY", "BVA"]
    assert {item["kind"] for item in airports.json()["items"]} == {"airport"}
    cities_by_code = client.get(URL, params={"q": "CDG", "kind": "city"}, headers=headers)
    assert codes(cities_by_code) == ["PAR"]  # the city of the airport


@pytest.mark.parametrize("query", ["Zürich", "Цюрих", "Zurigo", "ZRH"])
def test_the_city_of_a_single_airport(client: TestClient, db: FakeDatabase, query: str) -> None:
    response = client.get(URL, params={"q": query, "kind": "city"}, headers=auth(db))

    [item] = response.json()["items"]
    assert (item["code"], item["kind"], item["country"]) == ("ZRH", "city", "CH")
    assert (item["city_code"], item["airports"]) == (None, ["ZRH"])


def test_a_city_of_several_airports_without_a_code(client: TestClient, db: FakeDatabase) -> None:
    response = client.get(URL, params={"q": "New York", "kind": "city"}, headers=auth(db))

    [item] = response.json()["items"]
    assert (item["code"], item["airports"]) == ("", ["EWR", "JFK", "LGA"])
    assert item["display_name"] == item["name"]  # no invented code


@pytest.mark.parametrize("kind", ["", "CITY", "Airport", "station", "city,airport", "1"])
def test_invalid_kind_is_422(client: TestClient, db: FakeDatabase, kind: str) -> None:
    response = client.get(URL, params={"q": "Paris", "kind": kind}, headers=auth(db))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["fields"] == ["query.kind"]


# --- limit --------------------------------------------------------------------------------


def test_default_limit_is_10_and_maximum_is_20(
    client: TestClient, db: FakeDatabase, catalog_service: PlacesService
) -> None:
    total = len(catalog_service.find("Airport", "en", limit=20))
    assert total == 20  # enough matches to see both bounds

    default = client.get(URL, params={"q": "Airport"}, headers=auth(db, "en"))
    maximum = client.get(URL, params={"q": "Airport", "limit": 20}, headers=auth(db, "en"))
    one = client.get(URL, params={"q": "Airport", "limit": 1}, headers=auth(db, "en"))

    assert len(default.json()["items"]) == 10
    assert len(maximum.json()["items"]) == 20
    assert codes(one) == codes(maximum)[:1]
    assert codes(default) == codes(maximum)[:10]


@pytest.mark.parametrize("limit", ["0", "21", "-1", "100", "abc", "1.5", "", "1e1"])
def test_limit_out_of_range_is_422(client: TestClient, db: FakeDatabase, limit: str) -> None:
    response = client.get(URL, params={"q": "Paris", "limit": limit}, headers=auth(db))

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == ["query.limit"]


# --- q ------------------------------------------------------------------------------------


def test_q_is_required_and_bounded(client: TestClient, db: FakeDatabase) -> None:
    headers = auth(db)
    secret_like = "user-input-should-not-echo-" + "x" * 40

    missing = client.get(URL, headers=headers)
    empty = client.get(URL, params={"q": ""}, headers=headers)
    too_long = client.get(URL, params={"q": secret_like}, headers=headers)
    longest = client.get(URL, params={"q": "y" * 64}, headers=headers)

    for response in (missing, empty, too_long):
        assert response.status_code == 422
        assert response.json()["error"]["fields"] == ["query.q"]
    assert "user-input-should-not-echo" not in too_long.text
    assert longest.status_code == 200
    assert longest.json() == {"items": []}


# --- Language and format ------------------------------------------------------------------


@pytest.mark.parametrize("language", list(USERS))
def test_names_follow_the_user_language(
    client: TestClient, db: FakeDatabase, catalog_service: PlacesService, language: str
) -> None:
    response = client.get(URL, params={"q": "GVA"}, headers=auth(db, language))

    item = response.json()["items"][0]
    assert item["display_lang"] == language
    assert item["name"] == catalog_service.catalog.by_code["GVA"].names[language]
    assert response.json()["items"] == expected_items(catalog_service, "GVA", language, limit=10)


def test_search_aliases_are_searched_but_never_returned(
    client: TestClient, db: FakeDatabase
) -> None:
    response = client.get(URL, params={"q": "Женева"}, headers=auth(db, "fr"))

    assert codes(response)[0] == "GVA"
    assert "Женева" not in response.text
    assert "aliases" not in response.text


def test_response_format_and_headers(client: TestClient, db: FakeDatabase) -> None:
    response = client.get(URL, params={"q": "Paris"}, headers=auth(db))

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"items"}
    for item in body["items"]:
        assert set(item) == ITEM_KEYS
        assert item["kind"] in {"city", "airport"}
        assert item["display_name"] == f"{item['name']} ({item['code']})"


def test_openapi_documents_the_parameters(client: TestClient) -> None:
    operation = client.get("/openapi.json").json()["paths"][URL]

    assert set(operation) == {"get"}
    params = {p["name"]: p for p in operation["get"]["parameters"]}
    assert set(params) == {"q", "kind", "limit"}
    assert params["q"]["required"] is True
    assert params["limit"]["schema"]["default"] == 10


# --- Catalog unavailable ------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [None, b"", b"{not json", b"\xff\xfe", json.dumps({"schema_version": 4}).encode()],
    ids=["missing", "empty", "broken-json", "not-utf8", "invalid-catalog"],
)
def test_missing_or_corrupted_catalog_is_503(
    tmp_path: Path,
    users: UsersService,
    db: FakeDatabase,
    caplog: pytest.LogCaptureFixture,
    content: bytes | None,
) -> None:
    path = tmp_path / "places.json"
    if content is not None:
        path.write_bytes(content)
    settings = load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_marker=FAKE_MARKER,
        places_catalog_path=str(path),
        **FAKE_SECRETS,
    )
    with caplog.at_level(logging.WARNING):
        app = build(settings, users)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.get(URL, params={"q": "GVA"}, headers=auth(db))
        without_token = test_client.get(URL, params={"q": "GVA"})
        health = test_client.get("/api/v1/health")
        ready = test_client.get("/api/v1/ready")
        exchange = test_client.post("/api/v1/auth/telegram", json={"init_data": init_data()})
        bad_token = test_client.get(
            URL, params={"q": "GVA"}, headers={"Authorization": "Bearer garbage"}
        )
        bad_params = test_client.get(URL, params={"q": "GVA", "limit": 0}, headers=auth(db))

    assert app.state.places is None
    assert response.status_code == 503
    assert response.json() == error_body("service_unavailable", retryable=True)
    assert without_token.status_code == 401  # the session is checked first
    assert bad_token.status_code == 401
    assert bad_params.status_code == 422  # parameters are validated before the catalog
    assert health.status_code == 200
    assert ready.status_code == 503
    assert ready.json()["checks"]["places"] == "unavailable"
    # /auth/telegram does not depend on the catalog: same 200 and token as usual.
    assert exchange.status_code == 200
    assert set(exchange.json()) == {"access_token", "token_type", "expires_in"}
    assert "Places catalog unavailable" in caplog.text


def test_injected_service_is_used(
    settings: Settings, users: UsersService, db: FakeDatabase
) -> None:
    app = build(settings, users, places=_synthetic())
    with TestClient(app) as test_client:
        response = test_client.get(URL, params={"q": "Foo", "kind": "city"}, headers=auth(db))

    assert codes(response) == ["CCC"]


# --- GET /api/v1/places/swiss-departures ---------------------------------------

SWISS_URL = "/api/v1/places/swiss-departures"


def test_swiss_departures_are_zrh_gva_bsl_in_the_bot_order(
    client: TestClient, db: FakeDatabase, catalog_service: PlacesService
) -> None:
    response = client.get(SWISS_URL, headers=auth(db, "en"))

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {"items"}
    assert codes(response) == ["ZRH", "GVA", "BSL"]
    # The same list as the bot's dialog: PlacesService.swiss_airports, one source of truth.
    assert codes(response) == [p.code for p in catalog_service.swiss_airports("en")]
    for item in response.json()["items"]:
        assert set(item) == ITEM_KEYS  # the /places item format, field for field
        assert item["kind"] == "airport"


def test_swiss_departures_include_bsl_although_its_country_is_france(
    client: TestClient, db: FakeDatabase
) -> None:
    items = {item["code"]: item for item in client.get(SWISS_URL, headers=auth(db)).json()["items"]}

    assert items["BSL"]["country"] == "FR"  # the catalog's country is not the criterion
    assert {items["ZRH"]["country"], items["GVA"]["country"]} == {"CH"}


@pytest.mark.parametrize("language", list(USERS))
def test_swiss_departures_follow_the_user_language(
    client: TestClient, db: FakeDatabase, catalog_service: PlacesService, language: str
) -> None:
    response = client.get(SWISS_URL, headers=auth(db, language))

    assert response.json()["items"] == [
        {
            "code": p.code,
            "kind": p.kind.value,
            "name": p.name,
            "display_name": p.display_name,
            "display_lang": p.display_lang,
            "country": p.country,
            "city_code": p.city_code,
            "airports": list(p.airports),
        }
        for p in catalog_service.swiss_airports(language)
    ]
    assert {item["display_lang"] for item in response.json()["items"]} == {language}


def test_swiss_departures_need_a_session(client: TestClient, db: FakeDatabase) -> None:
    for headers in ({}, {"Authorization": "Bearer garbage"}):
        response = client.get(SWISS_URL, headers=headers)
        assert response.status_code == 401
        assert response.json() == error_body("unauthorized")
        assert response.headers["www-authenticate"] == "Bearer"
    assert client.post(SWISS_URL).status_code == 401
    assert client.post(SWISS_URL, headers=auth(db)).status_code == 405


def test_swiss_departures_use_the_injected_service(
    settings: Settings, users: UsersService, db: FakeDatabase
) -> None:
    service = PlacesService(
        parse_catalog(
            _catalog(
                _airport(
                    "BSL",
                    category="swiss_departure",
                    country="FR",
                    swiss_departure="main",
                    swiss_offered=True,
                ),
                _airport(
                    "ZRH",
                    category="swiss_departure",
                    country="CH",
                    swiss_departure="main",
                    swiss_offered=True,
                ),
                _airport("CDG"),
            )
        )
    )
    with TestClient(build(settings, users, places=service)) as test_client:
        response = test_client.get(SWISS_URL, headers=auth(db))

    assert codes(response) == ["ZRH", "BSL"]  # approved order, not catalog order


def test_swiss_departures_without_a_catalog_are_503(
    tmp_path: Path, users: UsersService, db: FakeDatabase
) -> None:
    settings = load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_marker=FAKE_MARKER,
        places_catalog_path=str(tmp_path / "missing.json"),
        **FAKE_SECRETS,
    )
    with TestClient(build(settings, users), raise_server_exceptions=False) as test_client:
        response = test_client.get(SWISS_URL, headers=auth(db))
        without_token = test_client.get(SWISS_URL)

    assert response.status_code == 503
    assert response.json() == error_body("service_unavailable", retryable=True)
    assert without_token.status_code == 401


def test_openapi_documents_swiss_departures_without_parameters(client: TestClient) -> None:
    operation = client.get("/openapi.json").json()["paths"][SWISS_URL]

    assert set(operation) == {"get"}
    assert operation["get"].get("parameters", []) == []
