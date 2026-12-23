"""Guest sessions of the website (``POST /api/v1/auth/guest``).

A visitor without Telegram gets a short signed session that opens the searches only. It
names no user, never reaches the users storage and is refused wherever a person's data
could be. The Telegram exchange works as before. Fakes only: no network, no PostgreSQL.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import API_V1_PREFIX, GUEST_API_V1_ROUTES, GUEST_SEARCH_ROUTES, PUBLIC_API_V1_ROUTES
from app.core.config import Settings, load_settings
from app.core.errors import error_body
from app.core.ratelimit import client_network
from app.main import create_app
from app.modules.auth import SessionTokenError, SessionTokenErrorReason, SessionTokenService
from app.modules.auth.dependencies import SessionUser
from app.modules.auth.middleware import guest_language
from app.modules.flights.service import FlightsService
from tests.fakes import FAKE_MARKER, FAKE_SECRETS, FakeBudget
from tests.test_api_protection import api_v1_operations
from tests.test_auth_api import FakeUsers, init_data, profile
from tests.test_flights_api import Provider, service_for
from tests.test_flights_api import settings_with as flight_settings
from tests.test_trains_api import NOW, SEARCH, MonotonicClock, Ojp, trains_service

GUEST = f"{API_V1_PREFIX}/auth/guest"
TELEGRAM = f"{API_V1_PREFIX}/auth/telegram"
ME = f"{API_V1_PREFIX}/me"
KEY = FAKE_SECRETS["session_signing_key"]
SITE = "https://app.example.test"
tokens = SessionTokenService(KEY, 43_200)


def settings_with(**changes: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": "test",
        "travelpayouts_marker": FAKE_MARKER,
        "miniapp_url": SITE + "/",
        "web_guest_enabled": True,
        "trains_enabled": True,
    }
    return load_settings(_env_file=None, **(FAKE_SECRETS | values | changes))


def build(settings: Settings | None = None, **kwargs: Any) -> FastAPI:
    kwargs.setdefault("users", FakeUsers(profile()))
    kwargs.setdefault("clock", lambda: NOW)
    return create_app(settings or settings_with(), **kwargs)


def serve(settings: Settings | None = None, **kwargs: Any) -> TestClient:
    return TestClient(build(settings, **kwargs), base_url=SITE, raise_server_exceptions=False)


@pytest.fixture
def users() -> FakeUsers:
    return FakeUsers(profile())


@pytest.fixture
def client(users: FakeUsers) -> Iterator[TestClient]:
    trains = trains_service(Ojp(), FakeBudget(), MonotonicClock())
    with serve(users=users, trains=trains) as test_client:
        yield test_client


def bearer(token: str, language: str = "de-CH,de;q=0.9") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept-Language": language}


def guest(client: TestClient) -> dict[str, str]:
    response = client.post(GUEST, json={})
    assert response.status_code == 200, response.text
    return bearer(response.json()["access_token"])


def signed(prefix: str, claims: dict[str, Any], key: str = KEY) -> str:
    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    payload = b64(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode())
    message = f"{prefix}.{payload}".encode()
    return f"{prefix}.{payload}.{b64(hmac.new(key.encode(), message, hashlib.sha256).digest())}"


# --- getting a session ----------------------------------------------------------------------


def test_a_visitor_gets_a_short_session_and_no_cookie(client: TestClient, users: FakeUsers) -> None:
    response = client.post(GUEST, json={})

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"access_token", "token_type", "expires_in"}
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 3_600
    assert body["access_token"].startswith("g1.")
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers
    assert "access-control-allow-origin" not in response.headers
    assert users.calls == []


def test_guest_access_is_off_by_default() -> None:
    assert load_settings(_env_file=None).web_guest_enabled is False
    with serve(settings_with(web_guest_enabled=False)) as client:
        response = client.post(GUEST, json={})
        assert response.status_code == 403
        assert response.json() == error_body("guest_access_disabled")
        # A token given out before the switch was turned off stops working too.
        old = tokens.issue_guest(now=NOW).token
        assert client.get(ME, headers=bearer(old)).status_code == 401


def test_it_needs_the_signing_key_but_neither_the_bot_nor_a_database() -> None:
    with serve(settings_with(session_signing_key=None)) as client:
        assert client.post(GUEST, json={}).status_code == 503
    with serve(settings_with(telegram_bot_token=None, database_url=None), users=None) as client:
        assert client.get(ME, headers=guest(client)).status_code == 200
        assert client.post(TELEGRAM, json={"init_data": init_data()}).status_code == 503


@pytest.mark.parametrize(
    "body",
    ['{"user_id":5}', '{"telegram_user_id":777000111}', '{"language":"de"}', "[]", "", "null", "{"],
)
def test_the_body_can_claim_nothing(client: TestClient, body: str) -> None:
    response = client.post(GUEST, content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 400


def test_a_form_of_another_site_is_refused(client: TestClient) -> None:
    # What a cross-site <form> can send without a CORS preflight.
    for media_type in ("text/plain", "application/x-www-form-urlencoded"):
        response = client.post(GUEST, content="{}", headers={"Content-Type": media_type})
        assert response.status_code == 400


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 200),
        ({"Sec-Fetch-Site": "same-origin", "Origin": SITE}, 200),
        ({"Origin": SITE}, 200),
        ({"Origin": "http://127.0.0.1:5173", "Host": "127.0.0.1:5173"}, 200),  # Vite's proxy
        ({"Origin": SITE, "Host": "api:8000"}, 200),  # a proxy that changes Host
        ({"Sec-Fetch-Site": "cross-site"}, 403),
        ({"Sec-Fetch-Site": "same-site"}, 403),
        ({"Sec-Fetch-Site": "none"}, 403),
        ({"Sec-Fetch-Site": "cross-site", "Origin": SITE}, 403),
        ({"Origin": "https://evil.example"}, 403),
        ({"Origin": SITE + ".evil.example"}, 403),
        ({"Origin": "null"}, 403),
        ({"Origin": "https://[bad"}, 403),
    ],
)
def test_only_our_own_pages_get_a_session(
    client: TestClient, headers: dict[str, str], status: int
) -> None:
    response = client.post(GUEST, json={}, headers=headers)
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"


def test_a_cors_preflight_is_not_granted(client: TestClient) -> None:
    response = client.options(
        GUEST,
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert response.status_code == 401
    assert "access-control-allow-origin" not in response.headers


# --- what a guest may call ------------------------------------------------------------------


def test_the_guest_routes_are_exactly_the_agreed_ones() -> None:
    assert GUEST_SEARCH_ROUTES == {
        ("GET", "/api/v1/trains/stations"),
        ("GET", "/api/v1/trains/connections"),
        ("POST", "/api/v1/flights/estimates"),
        ("POST", "/api/v1/flights/observations"),
        ("POST", "/api/v1/flights/search-link"),  # may reach the Links API
    }
    assert GUEST_API_V1_ROUTES - GUEST_SEARCH_ROUTES == {
        ("GET", "/api/v1/me"),
        ("GET", "/api/v1/places"),
        ("GET", "/api/v1/places/swiss-departures"),
    }


def test_every_other_private_route_refuses_a_guest(client: TestClient) -> None:
    operations = api_v1_operations(client.app)  # type: ignore[arg-type]
    assert GUEST_API_V1_ROUTES <= operations
    closed = operations - PUBLIC_API_V1_ROUTES - GUEST_API_V1_ROUTES
    assert closed == {("PATCH", ME), ("POST", f"{API_V1_PREFIX}/flights/partner-link")}
    headers = guest(client)
    for method, path in [*closed, ("DELETE", ME), ("GET", "/api/v1/unknown")]:
        response = client.request(method, path, headers=headers, json={"language": "de"})
        assert response.status_code == 403, (method, path)
        assert response.json() == error_body("guest_not_allowed")


def test_a_new_route_is_closed_to_guests_twice() -> None:
    app = build()

    @app.get("/api/v1/_test/new")
    def new() -> dict[str, str]:  # pragma: no cover - never reached
        return {}

    # Even if its path were open, SessionUser refuses a guest.
    open_paths = GUEST_API_V1_ROUTES | {("GET", "/api/v1/_test/personal")}
    middleware = next(m for m in app.user_middleware if "guest_routes" in m.kwargs)
    middleware.kwargs["guest_routes"] = open_paths

    @app.get("/api/v1/_test/personal")
    def personal(user: SessionUser) -> dict[str, int]:  # pragma: no cover - never reached
        return {"user_id": user.user_id}

    with TestClient(app, base_url=SITE, raise_server_exceptions=False) as client:
        headers = guest(client)
        assert client.get("/api/v1/_test/new", headers=headers).status_code == 403
        assert client.get("/api/v1/_test/personal", headers=headers).status_code == 403


def test_me_of_a_guest_has_nobodys_data(client: TestClient, users: FakeUsers) -> None:
    response = client.get(ME, headers=guest(client))

    assert response.status_code == 200
    assert response.json() == {
        "guest": True,
        "language": "de",  # the browser's; the only user in the storage has "ru"
        "home_airport": None,
        "home_airport_place": None,
        "partner_links_available": False,
        "search_links_available": False,
        "flights_available": False,
        "trains_available": True,
    }
    assert users.calls == []


def test_a_guest_searches_places_and_trains(client: TestClient, users: FakeUsers) -> None:
    headers = guest(client)

    swiss = client.get(f"{API_V1_PREFIX}/places/swiss-departures", headers=headers)
    assert [item["code"] for item in swiss.json()["items"]] == ["ZRH", "GVA", "BSL"]
    french = headers | {"Accept-Language": "fr"}
    places = client.get(f"{API_V1_PREFIX}/places", params={"q": "Genève"}, headers=french)
    assert places.json()["items"][0]["display_lang"] == "fr"

    stations = client.get(f"{API_V1_PREFIX}/trains/stations", params={"q": "Bern"}, headers=headers)
    assert stations.status_code == 200
    assert stations.json()["stations"]
    found = client.get(f"{API_V1_PREFIX}/trains/connections", params=SEARCH, headers=headers)
    assert found.status_code == 200
    links = [item["sbb_url"] for item in found.json()["connections"]]
    assert links
    assert all(link is None or link.startswith(f"{SITE}/out?") for link in links)
    assert any(links)
    assert users.calls == []


def test_a_guest_searches_flights_without_amounts() -> None:
    settings = flight_settings(web_guest_enabled=True)
    service: FlightsService = service_for(settings, Provider())
    with serve(settings, flights=service) as client:
        headers = guest(client)
        assert client.get(ME, headers=headers).json()["flights_available"] is True
        response = client.post(
            f"{API_V1_PREFIX}/flights/estimates",
            headers=headers,
            json={
                "origin": "ZRH",
                "destination": "LHR",
                "selected_date": "2027-01-20",
                "cabin": "economy",
                "one_way": True,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["price_kind"] == "cached_estimate"


def test_a_search_that_is_off_is_reported_by_me() -> None:
    with serve(settings_with(trains_enabled=False)) as client:
        headers = guest(client)
        body = client.get(ME, headers=headers).json()
        assert (body["flights_available"], body["trains_available"]) == (False, False)
        response = client.get(
            f"{API_V1_PREFIX}/trains/stations", params={"q": "Bern"}, headers=headers
        )
        assert response.status_code == 503
        assert response.json() == error_body("service_unavailable", retryable=False)


@pytest.mark.parametrize(
    ("header", "language"),
    [
        ("de-CH,de;q=0.9,en;q=0.8", "de"),
        ("pt-BR, it;q=0.5", "it"),
        ("RU", "ru"),
        ("", "en"),
        ("*", "en"),
        ("zz," * 5000, "en"),
        ("../../etc, <script>", "en"),
    ],
)
def test_guest_language(header: str, language: str) -> None:
    assert guest_language(header, "en") == language


# --- forged, foreign and expired sessions ---------------------------------------------------


@pytest.mark.parametrize(
    "token",
    [
        signed("g1", {"v": 1, "iat": NOW, "exp": NOW + 60}, key="fake-other-key-" + "x" * 32),
        signed("g1", {"v": 1, "iat": NOW - 100, "exp": NOW}),  # expired
        signed("g1", {"v": 1, "iat": NOW + 61, "exp": NOW + 120}),  # from the future
        signed("g1", {"v": 1, "iat": NOW, "exp": NOW + 3_601}),  # lives too long
        signed("g1", {"v": 2, "iat": NOW, "exp": NOW + 60}),
        signed("g1", {"v": 1, "iat": NOW, "exp": NOW + 60, "user_id": 5}),  # extra claims
        signed("g2", {"v": 1, "iat": NOW, "exp": NOW + 60}),
        signed("v1", {"v": 1, "iat": NOW, "exp": NOW + 60}),  # a user session without a user
        "g1.x.y",
        "g",
        "guest",
    ],
)
def test_a_bad_guest_token_is_401(client: TestClient, token: str) -> None:
    response = client.get(ME, headers=bearer(token))
    assert response.status_code == 401
    assert response.json() == error_body("unauthorized")


def test_a_guest_token_cannot_become_a_user_session(client: TestClient, users: FakeUsers) -> None:
    own = tokens.issue_guest(now=NOW).token
    user = tokens.issue(5, 777_000_111, now=NOW).token
    for forged in ("v1" + own[2:], "g1" + user[2:]):
        assert client.get(ME, headers=bearer(forged)).status_code == 401
    assert users.calls == []
    for token, check in ((own, tokens.verify), (user, tokens.verify_guest)):
        with pytest.raises(SessionTokenError) as excinfo:
            check(token, now=NOW)
        assert excinfo.value.reason is SessionTokenErrorReason.UNSUPPORTED_VERSION


def test_a_guest_session_expires_after_an_hour() -> None:
    now = [float(NOW)]
    with serve(clock=lambda: now[0]) as client:
        headers = guest(client)
        now[0] += 3_599
        assert client.get(ME, headers=headers).status_code == 200
        now[0] += 1
        assert client.get(ME, headers=headers).status_code == 401
        assert client.get(ME, headers=guest(client)).status_code == 200  # a new one


def test_a_shorter_session_ttl_shortens_guest_sessions_too() -> None:
    assert SessionTokenService(KEY, 600).guest_ttl == 600


def test_without_a_session_the_guest_routes_are_closed(client: TestClient) -> None:
    for method, path in GUEST_API_V1_ROUTES:
        assert client.request(method, path).status_code == 401, path
    # A session in a cookie or in the URL is no session.
    token = tokens.issue_guest(now=NOW).token
    assert client.get(ME, headers={"Cookie": f"session={token}"}).status_code == 401
    assert client.get(ME, params={"access_token": token}).status_code == 401


# --- Telegram is unchanged ------------------------------------------------------------------


@pytest.mark.parametrize("enabled", [True, False])
def test_the_telegram_session_works_as_before(enabled: bool) -> None:
    users = FakeUsers(profile())
    with serve(settings_with(web_guest_enabled=enabled), users=users) as client:
        exchanged = client.post(TELEGRAM, json={"init_data": init_data(auth_date=NOW)})
        assert exchanged.status_code == 200
        assert exchanged.json()["expires_in"] == 43_200
        # The browser's language does not touch the saved one.
        body = client.get(ME, headers=bearer(exchanged.json()["access_token"])).json()
        assert (body["guest"], body["language"]) == (False, "ru")
        # Bad initData gives nothing: there is no silent guest session instead.
        assert client.post(TELEGRAM, json={"init_data": "hash=x"}).status_code == 401


# --- limits ---------------------------------------------------------------------------------


def test_guest_limits_count_the_network_not_the_session() -> None:
    settings = settings_with(rate_limit_guest_per_minute=3)
    with serve(settings) as client:
        assert [client.get(ME, headers=guest(client)).status_code for _ in range(4)] == [
            200,
            200,
            200,
            429,
        ]
        refused = client.get(ME, headers=guest(client))
        assert refused.json() == error_body("rate_limited", retryable=True)
        assert int(refused.headers["retry-after"]) >= 1


def test_searches_have_a_lower_limit() -> None:
    settings = settings_with(rate_limit_guest_search_per_minute=1)
    trains = trains_service(Ojp(), FakeBudget(), MonotonicClock())
    with serve(settings, trains=trains) as client:
        headers = guest(client)
        url = f"{API_V1_PREFIX}/trains/stations"
        statuses = [
            client.get(url, params={"q": q}, headers=headers).status_code for q in ("Bern", "Bern")
        ]
        assert statuses == [200, 429]
        assert client.get(ME, headers=headers).status_code == 200


def test_starting_sessions_is_limited_and_leaves_telegram_alone() -> None:
    with serve(settings_with(rate_limit_auth_ip_per_minute=2)) as client:
        assert [client.post(GUEST, json={}).status_code for _ in range(3)] == [200, 200, 429]
        telegram = client.post(TELEGRAM, json={"init_data": init_data(auth_date=NOW)})
        assert telegram.status_code == 200


def test_client_network() -> None:
    assert client_network("203.0.113.7") == "203.0.113.7"
    assert client_network("::ffff:203.0.113.7") == "203.0.113.7"
    assert client_network("2001:db8:1:2:3::4") == client_network("2001:db8:1:2:ffff::1")
    assert client_network("2001:db8:1:2::1") != client_network("2001:db8:1:3::1")
    assert client_network("unknown") == "unknown"


# --- nothing leaks --------------------------------------------------------------------------


def test_no_token_or_key_in_logs(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        headers = guest(client)
        client.get(ME, headers=headers)
        client.patch(ME, headers=headers, json={"language": "de"})
        client.get(ME, headers=bearer("g1.x.y"))
    token = headers["Authorization"].removeprefix("Bearer ")
    assert token not in caplog.text
    assert KEY not in caplog.text
