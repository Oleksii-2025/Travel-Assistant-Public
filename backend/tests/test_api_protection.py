"""Every ``/api/v1`` request except the public (method, path) pairs needs a
valid session.

Tokens come from the real ``SessionTokenService``; users from the real ``UsersService``
over the in-memory database of ``tests/test_users.py`` (or a fake lookup). There are no
private API routes in the application yet, so the tests register their own — exactly
how a future route would be added. Time is fixed: no clock, no sleep.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime

import anyio
import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request, WebSocket
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from starlette.websockets import WebSocketDisconnect

from app.api import PUBLIC_API_V1_ROUTES, api_v1_router
from app.core.config import Settings, load_settings
from app.core.errors import ApiError, error_body
from app.main import create_app
from app.modules.auth import SessionTokenService
from app.modules.auth.dependencies import CurrentUser, SessionUser
from app.modules.users import UserProfile, UserSettings, UsersService
from tests.fakes import FAKE_DB_PASSWORD, FAKE_MARKER, FAKE_SECRETS
from tests.test_auth_api import BOT_TOKEN, init_data
from tests.test_users import Clock, FakeDatabase

SIGNING_KEY = FAKE_SECRETS["session_signing_key"]
NOW = 1_800_000_000
TTL = 43_200
TELEGRAM_ID = 777_000_111
PRIVATE = "/api/v1/_test/me"
UNAUTHORIZED = error_body("unauthorized")
UNAVAILABLE = error_body("service_unavailable", retryable=True)
PUBLIC_REQUESTS = [
    ("GET", "/health"),
    ("GET", "/ready"),
    ("GET", "/api/v1/health"),
    ("GET", "/api/v1/ready"),
]

tokens = SessionTokenService(SIGNING_KEY, TTL)


def add_private_routes(app: FastAPI) -> list[str]:
    """Private test routes registered in every way a future route could be."""

    @app.get(PRIVATE)
    def me(user: SessionUser) -> dict[str, object]:
        return {"user_id": user.user_id, "language": user.language}

    @app.post("/api/v1/_test/direct")
    def direct() -> dict[str, str]:  # no dependency at all: still protected
        return {"ok": "direct"}

    nested = APIRouter(prefix="/api/v1/_test/nested")
    inner = APIRouter(prefix="/inner")

    @inner.get("/item")
    def item() -> dict[str, str]:
        return {"ok": "nested"}

    nested.include_router(inner)
    app.include_router(nested)
    return [PRIVATE, "/api/v1/_test/direct", "/api/v1/_test/nested/inner/item"]


@pytest.fixture
def db() -> FakeDatabase:
    database = FakeDatabase(Clock())
    with database.unit_of_work() as repo:
        repo.get_or_create(TELEGRAM_ID, "fr")
    return database


@pytest.fixture
def users(db: FakeDatabase) -> UsersService:
    return UsersService(db.unit_of_work)


def build(settings: Settings, users: object, now: float = NOW) -> FastAPI:
    app = create_app(settings, users=users, clock=lambda: now)  # type: ignore[arg-type]
    add_private_routes(app)
    return app


@pytest.fixture
def client(settings: Settings, users: UsersService) -> Iterator[TestClient]:
    with TestClient(build(settings, users), raise_server_exceptions=False) as test_client:
        yield test_client


def token_for(db: FakeDatabase, telegram_user_id: int = TELEGRAM_ID, *, now: int = NOW) -> str:
    return tokens.issue(db.users[telegram_user_id].id, telegram_user_id, now=now).token


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def assert_unauthorized(response: object) -> None:
    assert response.status_code == 401  # type: ignore[attr-defined]
    assert response.json() == UNAUTHORIZED  # type: ignore[attr-defined]
    assert response.headers["www-authenticate"] == "Bearer"  # type: ignore[attr-defined]


# --- Public routes ------------------------------------------------------------------------


def test_public_allowlist_is_exactly_the_agreed_method_and_path_pairs() -> None:
    assert PUBLIC_API_V1_ROUTES == {
        ("GET", "/api/v1/health"),
        ("GET", "/api/v1/ready"),
        ("POST", "/api/v1/auth/telegram"),
        ("POST", "/api/v1/auth/guest"),
    }


@pytest.mark.parametrize(("method", "path"), PUBLIC_REQUESTS)
def test_public_service_routes_need_no_token(client: TestClient, method: str, path: str) -> None:
    response = client.request(method, path)

    assert response.status_code in {200, 503}  # /ready: the fake DATABASE_URL is unreachable
    assert response.status_code != 401
    assert "www-authenticate" not in response.headers


def test_auth_telegram_stays_public(client: TestClient, db: FakeDatabase) -> None:
    response = client.post("/api/v1/auth/telegram", json={"init_data": init_data()})

    assert response.status_code == 200
    token = response.json()["access_token"]
    assert client.get(PRIVATE, headers=bearer(token)).status_code == 200


def test_public_routes_ignore_a_broken_authorization_header(client: TestClient) -> None:
    headers = {"Authorization": "Bearer broken"}

    assert client.get("/api/v1/health", headers=headers).status_code == 200
    exchange = client.post(
        "/api/v1/auth/telegram", json={"init_data": init_data()}, headers=headers
    )
    assert exchange.status_code == 200


# --- Private by default -------------------------------------------------------------------


def test_every_registered_api_v1_path_outside_the_allowlist_is_protected(
    settings: Settings, users: UsersService
) -> None:
    app = build(settings, users)
    private = api_v1_operations(app) - PUBLIC_API_V1_ROUTES

    assert {path for _, path in private} == {
        PRIVATE,
        "/api/v1/_test/direct",
        "/api/v1/_test/nested/inner/item",
        "/api/v1/places",
        "/api/v1/places/swiss-departures",
        "/api/v1/me",
        "/api/v1/trains/stations",
        "/api/v1/trains/connections",
        "/api/v1/flights/estimates",
        "/api/v1/flights/partner-link",
        "/api/v1/flights/search-link",
        "/api/v1/flights/observations",
    }
    with TestClient(app, raise_server_exceptions=False) as test_client:
        for method, path in sorted(private):
            assert_unauthorized(test_client.request(method, path))


def api_v1_operations(app: FastAPI) -> set[tuple[str, str]]:
    """(METHOD, path) of every /api/v1 operation; OpenAPI walks nested routers."""
    paths = app.openapi()["paths"]
    return {
        (method.upper(), path)
        for path, operations in paths.items()
        if path.startswith("/api/v1")
        for method in operations
    }


def test_the_application_routes_are_the_public_ones_plus_private_ones(settings: Settings) -> None:
    operations = api_v1_operations(create_app(settings))

    assert operations - PUBLIC_API_V1_ROUTES == {
        ("GET", "/api/v1/places"),
        ("GET", "/api/v1/places/swiss-departures"),
        ("GET", "/api/v1/me"),
        ("PATCH", "/api/v1/me"),
        ("GET", "/api/v1/trains/stations"),
        ("GET", "/api/v1/trains/connections"),
        ("POST", "/api/v1/flights/estimates"),
        ("POST", "/api/v1/flights/partner-link"),
        ("POST", "/api/v1/flights/search-link"),
        ("POST", "/api/v1/flights/observations"),
    }
    assert PUBLIC_API_V1_ROUTES <= operations


def test_route_added_to_the_shared_api_v1_router_is_protected(
    settings: Settings, users: UsersService
) -> None:
    extra = APIRouter()

    @extra.get("/_test/via-api-router")
    def via() -> dict[str, str]:
        return {"ok": "via"}

    router = APIRouter()
    router.include_router(api_v1_router)
    router.include_router(extra, prefix="/api/v1")
    app = create_app(settings, users=users, clock=lambda: NOW)
    app.include_router(router)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        assert_unauthorized(test_client.get("/api/v1/_test/via-api-router"))


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1",
        "/api/v1/",
        "/api/v1/unknown",
        "/api/v1/health/",
        "/api/v1/health/x",
        "/api/v1/auth",
        "/api/v1/auth/telegram/",
        "/api/v1/auth/telegramx",
        "/api/v1//health",
    ],
)
def test_unknown_or_look_alike_paths_are_private(client: TestClient, path: str) -> None:
    assert_unauthorized(client.get(path))


def test_paths_outside_the_prefix_are_not_affected(client: TestClient) -> None:
    assert client.get("/api/v10/x").status_code == 404
    assert client.get("/apiv1/x").status_code == 404
    assert client.get("/docs").status_code == 200


# --- Bearer header ------------------------------------------------------------------------


def test_valid_token_reaches_the_endpoint_with_the_user(
    client: TestClient, db: FakeDatabase
) -> None:
    response = client.get(PRIVATE, headers=bearer(token_for(db)))

    assert response.status_code == 200
    assert response.json() == {"user_id": db.users[TELEGRAM_ID].id, "language": "fr"}


@pytest.mark.parametrize("path", ["/api/v1/_test/direct", "/api/v1/_test/nested/inner/item"])
def test_valid_token_opens_every_private_route(
    client: TestClient, db: FakeDatabase, path: str
) -> None:
    method = "POST" if path.endswith("direct") else "GET"

    assert client.request(method, path, headers=bearer(token_for(db))).status_code == 200


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
def test_bearer_scheme_is_case_insensitive(
    client: TestClient, db: FakeDatabase, scheme: str
) -> None:
    headers = {"Authorization": f"{scheme} {token_for(db)}"}

    assert client.get(PRIVATE, headers=headers).status_code == 200


def test_missing_header_is_401(client: TestClient) -> None:
    assert_unauthorized(client.get(PRIVATE))


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        "Bearer",
        "Bearer ",
        "Bearer  ",
        "Basic dXNlcjpwYXNz",
        "Token {token}",
        "{token}",
        "Bearer{token}",
        "Bearer {token} extra",
        "Bearer {token},Bearer {token}",
        "Bearer\t{token}",
    ],
)
def test_malformed_authorization_header_is_401(
    client: TestClient, db: FakeDatabase, value: str
) -> None:
    headers = {"Authorization": value.format(token=token_for(db))}

    assert_unauthorized(client.get(PRIVATE, headers=headers))


def test_repeated_authorization_header_is_401(client: TestClient, db: FakeDatabase) -> None:
    token = token_for(db)
    headers = [("Authorization", f"Bearer {token}"), ("Authorization", f"Bearer {token}")]

    assert_unauthorized(client.get(PRIVATE, headers=headers))


def test_token_in_the_query_string_is_ignored(client: TestClient, db: FakeDatabase) -> None:
    token = token_for(db)

    assert_unauthorized(client.get(PRIVATE, params={"access_token": token}))
    assert_unauthorized(client.get(PRIVATE, headers={"Cookie": f"access_token={token}"}))


# --- Token --------------------------------------------------------------------------------


def test_corrupted_token_is_401(client: TestClient, db: FakeDatabase) -> None:
    token = token_for(db)
    for broken in (token[:-1], token + "x", token.replace("v1.", "v2.", 1), "v1.a.b", "x" * 600):
        assert_unauthorized(client.get(PRIVATE, headers=bearer(broken)))


def test_token_signed_with_another_key_is_401(client: TestClient, db: FakeDatabase) -> None:
    other = SessionTokenService("fake-other-session-signing-key-for-tests-0017", TTL)
    token = other.issue(db.users[TELEGRAM_ID].id, TELEGRAM_ID, now=NOW).token

    assert_unauthorized(client.get(PRIVATE, headers=bearer(token)))


def test_expired_token_is_401(settings: Settings, users: UsersService, db: FakeDatabase) -> None:
    token = token_for(db)
    with TestClient(build(settings, users, now=NOW + TTL - 1)) as almost:
        assert almost.get(PRIVATE, headers=bearer(token)).status_code == 200
    with TestClient(build(settings, users, now=NOW + TTL)) as late:
        assert_unauthorized(late.get(PRIVATE, headers=bearer(token)))


def test_token_from_the_future_is_401(client: TestClient, db: FakeDatabase) -> None:
    assert_unauthorized(client.get(PRIVATE, headers=bearer(token_for(db, now=NOW + 61))))


# --- User record --------------------------------------------------------------------------


def test_unknown_user_is_401_and_not_created(client: TestClient, db: FakeDatabase) -> None:
    before = dict(db.users)
    token = tokens.issue(99, 4242, now=NOW).token

    assert_unauthorized(client.get(PRIVATE, headers=bearer(token)))
    assert db.users == before


def test_deleted_user_token_stops_working(
    client: TestClient, db: FakeDatabase, users: UsersService
) -> None:
    token = token_for(db)
    assert client.get(PRIVATE, headers=bearer(token)).status_code == 200

    users.delete(TELEGRAM_ID)  # /deletedata
    assert_unauthorized(client.get(PRIVATE, headers=bearer(token)))

    users.get_or_create(TELEGRAM_ID, "fr")  # /start again
    # PostgreSQL never reuses an identity value (users.id is Identity(always=True)); the
    # in-memory store numbers by size, so give the new record the id PostgreSQL would.
    db.users[TELEGRAM_ID].id = 1000
    assert_unauthorized(client.get(PRIVATE, headers=bearer(token)))
    assert client.get(PRIVATE, headers=bearer(token_for(db))).status_code == 200


@pytest.mark.parametrize("change", ["user_id", "telegram_user_id"])
def test_ids_must_both_match_the_user_record(
    settings: Settings, db: FakeDatabase, change: str
) -> None:
    record = db.users[TELEGRAM_ID]
    other_id = record.id + 1 if change == "user_id" else record.id
    mismatched = tokens.issue(other_id, TELEGRAM_ID, now=NOW).token
    # A lookup that returns the record even for another Telegram ID, to prove that the
    # telegram_user_id of the record is compared too.
    t0 = datetime(2026, 11, 29, tzinfo=UTC)
    stored = UserProfile(
        id=record.id,
        telegram_user_id=TELEGRAM_ID if change == "user_id" else TELEGRAM_ID + 1,
        language="fr",
        settings=UserSettings(),
        created_at=t0,
        last_seen_at=t0,
    )
    lookup = FixedLookup(stored)
    token = (
        mismatched if change == "user_id" else tokens.issue(record.id, TELEGRAM_ID, now=NOW).token
    )
    with TestClient(build(settings, lookup), raise_server_exceptions=False) as test_client:
        assert_unauthorized(test_client.get(PRIVATE, headers=bearer(token)))
    assert lookup.calls == [TELEGRAM_ID]


class FixedLookup:
    """Returns one stored profile for any Telegram ID; any other method fails the test."""

    def __init__(self, profile: UserProfile | None = None, error: Exception | None = None):
        self.profile = profile
        self.error = error
        self.calls: list[int] = []

    def get(self, telegram_user_id: int) -> UserProfile | None:
        self.calls.append(telegram_user_id)
        if self.error is not None:
            raise self.error
        return self.profile

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"the session check must not call UsersService.{name}")


def test_private_request_only_reads_the_user(
    settings: Settings, db: FakeDatabase, users: UsersService
) -> None:
    record = db.users[TELEGRAM_ID]
    snapshot = (record.language, dict(record.settings), record.last_seen_at)
    lookup = FixedLookup(users.get(TELEGRAM_ID))
    token = token_for(db)
    with TestClient(build(settings, lookup)) as test_client:
        assert test_client.get(PRIVATE, headers=bearer(token)).status_code == 200

    assert lookup.calls == [TELEGRAM_ID]
    assert (record.language, dict(record.settings), record.last_seen_at) == snapshot
    assert list(db.users) == [TELEGRAM_ID]


# --- 503 and 500 --------------------------------------------------------------------------


def test_database_error_is_503(
    settings: Settings, db: FakeDatabase, caplog: pytest.LogCaptureFixture
) -> None:
    failing = FixedLookup(error=OperationalError("SELECT", {}, Exception(FAKE_DB_PASSWORD)))
    with caplog.at_level(logging.DEBUG), TestClient(build(settings, failing)) as test_client:
        response = test_client.get(PRIVATE, headers=bearer(token_for(db)))

    assert response.status_code == 503
    assert response.json() == UNAVAILABLE
    assert "OperationalError" in caplog.text
    assert FAKE_DB_PASSWORD not in caplog.text + response.text


def test_no_database_is_503(db: FakeDatabase) -> None:
    settings = load_settings(
        _env_file=None,
        app_env="test",
        telegram_bot_token=BOT_TOKEN,
        session_signing_key=SIGNING_KEY,
    )
    app = create_app(settings, clock=lambda: NOW)
    add_private_routes(app)
    with TestClient(app) as test_client:
        response = test_client.get(PRIVATE, headers=bearer(token_for(db)))

    assert response.status_code == 503
    assert response.json() == UNAVAILABLE


@pytest.mark.parametrize(
    "overrides",
    [
        {"session_signing_key": None},
        {"session_signing_key": "fake-short-key-0018"},
        {"telegram_bot_token": None},
    ],
)
def test_missing_auth_configuration_is_503(
    users: UsersService, db: FakeDatabase, overrides: dict[str, object]
) -> None:
    values: dict[str, object] = {**FAKE_SECRETS, "travelpayouts_marker": FAKE_MARKER}
    values.update(overrides)
    settings = load_settings(_env_file=None, app_env="test", **values)
    with TestClient(build(settings, users)) as test_client:
        response = test_client.get(PRIVATE, headers=bearer(token_for(db)))
        no_header = test_client.get(PRIVATE)
        health = test_client.get("/api/v1/health")

    assert response.status_code == 503
    assert response.json() == UNAVAILABLE
    assert no_header.status_code == 401  # a missing header is refused before configuration
    assert health.status_code == 200


def test_unexpected_error_is_500_without_details(settings: Settings, db: FakeDatabase) -> None:
    failing = FixedLookup(error=RuntimeError(f"boom {SIGNING_KEY}"))
    with TestClient(build(settings, failing), raise_server_exceptions=False) as test_client:
        response = test_client.get(PRIVATE, headers=bearer(token_for(db)))

    assert response.status_code == 500
    assert response.json() == error_body("internal_error", retryable=True)
    assert "boom" not in response.text


def test_current_user_on_a_public_path_fails_closed(settings: Settings) -> None:
    app = create_app(settings)

    @app.get("/health/_test/user")
    def leaky(user: SessionUser) -> dict[str, int]:
        return {"user_id": user.user_id}

    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.get("/health/_test/user")

    assert response.status_code == 500
    assert response.json() == error_body("internal_error", retryable=True)


# --- Privacy ------------------------------------------------------------------------------


def test_no_token_init_data_or_claims_in_responses_or_logs(
    client: TestClient, db: FakeDatabase, caplog: pytest.LogCaptureFixture
) -> None:
    good = token_for(db)
    foreign = tokens.issue(99, 4242, now=NOW).token
    expired = token_for(db, now=NOW - TTL)
    record_id = str(db.users[TELEGRAM_ID].id)
    with caplog.at_level(logging.DEBUG):
        responses = [
            client.get(PRIVATE, headers=bearer(token))
            for token in (good, foreign, expired, good[:-1], "garbage")
        ]
        exchange = client.post("/api/v1/auth/telegram", json={"init_data": init_data()})

    assert [r.status_code for r in responses] == [200, 401, 401, 401, 401]
    issued = exchange.json()["access_token"]
    for response in responses[1:]:
        for value in (good, foreign, expired, str(TELEGRAM_ID), "4242", record_id, "claims"):
            assert value not in response.text
        for word in ("expired", "signature", "not found", "match"):
            assert word not in response.text
    for value in (good, foreign, expired, issued, init_data(), BOT_TOKEN, SIGNING_KEY):
        assert value not in caplog.text
    for value in (str(TELEGRAM_ID), "4242", *good.split(".")[1:], *foreign.split(".")[1:]):
        assert value not in caplog.text


def test_current_user_repr_hides_values() -> None:
    assert repr(CurrentUser(1, 2, "fr")) == "CurrentUser()"


# --- Regression tests (method + path, root_path, WebSocket) and ASGI behaviour --------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/health"),
        ("DELETE", "/api/v1/health"),
        ("HEAD", "/api/v1/health"),
        ("OPTIONS", "/api/v1/health"),
        ("PUT", "/api/v1/ready"),
        ("PATCH", "/api/v1/ready"),
        ("GET", "/api/v1/auth/telegram"),
        ("PUT", "/api/v1/auth/telegram"),
        ("DELETE", "/api/v1/auth/telegram"),
        ("HEAD", "/api/v1/auth/telegram"),
        ("OPTIONS", "/api/v1/auth/telegram"),
    ],
)
def test_other_method_on_a_public_path_is_private(
    client: TestClient, db: FakeDatabase, method: str, path: str
) -> None:
    # Without a token 401; with one the usual 405 (no handler for that method).
    without = client.request(method, path)
    if method == "HEAD":  # no body in a HEAD response
        assert (without.status_code, without.headers["www-authenticate"]) == (401, "Bearer")
    else:
        assert_unauthorized(without)
    with_token = client.request(method, path, headers=bearer(token_for(db)))
    assert with_token.status_code == 405
    if method != "HEAD":
        assert with_token.json() == error_body("method_not_allowed")


def test_private_handler_on_a_public_path_with_another_method_stays_private(
    settings: Settings, users: UsersService, db: FakeDatabase
) -> None:
    app = build(settings, users)

    @app.post("/api/v1/health")
    def health_post() -> dict[str, str]:
        return {"ok": "private"}

    with TestClient(app, raise_server_exceptions=False) as test_client:
        assert_unauthorized(test_client.post("/api/v1/health"))
        assert test_client.post("/api/v1/health", headers=bearer(token_for(db))).json() == {
            "ok": "private"
        }
        assert test_client.get("/api/v1/health").status_code == 200  # the GET stays public


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def test_every_http_method_on_a_private_path_needs_a_token(client: TestClient, method: str) -> None:
    response = client.request(method, PRIVATE)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_cors_preflight_does_not_bypass_the_check(client: TestClient) -> None:
    headers = {
        "Origin": "https://other.example",
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization",
    }

    response = client.options(PRIVATE, headers=headers)

    assert_unauthorized(response)
    assert not [h for h in response.headers if h.startswith("access-control-")]


@pytest.mark.parametrize(
    "value",
    ["Bearer  {token}", "  Bearer {token}  ", "bearer {token}"],
)
def test_tolerated_authorization_spellings(
    client: TestClient, db: FakeDatabase, value: str
) -> None:
    # RFC 7235: 1*SP after the scheme, optional whitespace around the value, any case.
    headers = {"Authorization": value.format(token=token_for(db))}

    assert client.get(PRIVATE, headers=headers).status_code == 200


ROOT = "/prefix"


def test_root_path_cannot_move_a_route_out_of_the_check(
    settings: Settings, users: UsersService, db: FakeDatabase
) -> None:
    # uvicorn --root-path /prefix sends path = "/prefix" + request path.
    with TestClient(build(settings, users), root_path=ROOT) as test_client:
        for path in ("/api/v1/_test/direct", PRIVATE):
            method = "POST" if path.endswith("direct") else "GET"
            assert_unauthorized(test_client.request(method, ROOT + path))
            authorized = test_client.request(method, ROOT + path, headers=bearer(token_for(db)))
            assert authorized.status_code == 200
        assert test_client.get(ROOT + "/api/v1/health").status_code == 200
        assert_unauthorized(test_client.post(ROOT + "/api/v1/health"))


def test_root_path_request_without_the_prefix_is_still_checked(
    settings: Settings, users: UsersService, db: FakeDatabase
) -> None:
    # A path that does not start with root_path is routed as is: checked as is too.
    with TestClient(build(settings, users), root_path=ROOT) as test_client:
        assert_unauthorized(test_client.post("/api/v1/_test/direct"))
        token = bearer(token_for(db))
        assert test_client.post("/api/v1/_test/direct", headers=token).status_code == 200
        assert test_client.get("/api/v1/health").status_code == 200


@pytest.mark.parametrize(
    ("path", "root_path"),
    [
        ("/api/v1/x", ""),
        ("/prefix/api/v1/x", "/prefix"),
        ("/prefix", "/prefix"),
        ("/prefixapi/v1/x", "/prefix"),
        ("/api/v1/x", "/prefix"),
        ("/prefix/", "/prefix"),
    ],
)
def test_route_path_matches_starlette_routing(path: str, root_path: str) -> None:
    from starlette._utils import get_route_path  # only to pin the reimplementation

    from app.modules.auth.middleware import route_path

    scope = {"type": "http", "path": path, "root_path": root_path}
    assert route_path(scope) == get_route_path(scope)


def test_client_x_forwarded_prefix_changes_nothing(client: TestClient, db: FakeDatabase) -> None:
    for prefix in ("/api/v1", "/x", "/api/v1/health"):
        headers = {"X-Forwarded-Prefix": prefix}
        assert_unauthorized(client.post("/api/v1/_test/direct", headers=headers))
        assert client.get("/api/v1/health", headers=headers).status_code == 200
        assert_unauthorized(client.post("/api/v1/health", headers=headers))


def test_websocket_under_the_prefix_is_closed_before_accept(
    settings: Settings, users: UsersService, db: FakeDatabase
) -> None:
    app = build(settings, users)
    accepted: list[str] = []

    @app.websocket("/api/v1/_test/ws")
    async def ws(websocket: WebSocket) -> None:
        accepted.append("accept")
        await websocket.accept()
        await websocket.close()

    with TestClient(app) as test_client:
        for headers in ({}, bearer(token_for(db))):
            with (
                pytest.raises(WebSocketDisconnect) as excinfo,
                test_client.websocket_connect("/api/v1/_test/ws", headers=headers),
            ):
                pass
            assert excinfo.value.code == 1008
    assert accepted == []


def test_websocket_outside_the_prefix_is_not_affected(settings: Settings) -> None:
    app = create_app(settings)

    @app.websocket("/ws-outside")
    async def ws(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("hello")
        await websocket.close()

    with TestClient(app) as test_client, test_client.websocket_connect("/ws-outside") as conn:
        assert conn.receive_text() == "hello"


async def _call(app: FastAPI, path: str, headers: list[tuple[str, str]], body: bytes) -> tuple:
    """A raw ASGI request that counts receive() calls."""
    received: list[str] = []
    messages: list[dict] = []
    delivered = False

    async def receive() -> dict:
        nonlocal delivered
        received.append("receive")
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
        "state": {},
        "app": app,
    }
    await app(scope, receive, send)
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    data = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return status, data, received


def test_body_is_not_read_before_authentication_and_reaches_the_endpoint(
    settings: Settings, users: UsersService, db: FakeDatabase
) -> None:
    app = build(settings, users)

    @app.post("/api/v1/_test/echo")
    async def echo(request: Request, user: SessionUser) -> dict[str, object]:
        body = await request.body()
        return {"size": len(body), "sha": hashlib.sha256(body).hexdigest()}

    payload = bytes(range(256)) * 40
    refused = anyio.run(_call, app, "/api/v1/_test/echo", [], payload)
    accepted = anyio.run(
        _call, app, "/api/v1/_test/echo", [("Authorization", f"Bearer {token_for(db)}")], payload
    )

    assert refused[0] == 401
    assert refused[2] == []  # receive() never called: the body was not read
    assert accepted[0] == 200
    assert json.loads(accepted[1]) == {
        "size": len(payload),
        "sha": hashlib.sha256(payload).hexdigest(),
    }


def test_responses_and_errors_pass_through_unchanged_with_a_valid_token(
    settings: Settings, users: UsersService, db: FakeDatabase
) -> None:
    app = build(settings, users)

    @app.get("/api/v1/_test/http404")
    def http404(user: SessionUser) -> None:
        raise HTTPException(404)

    @app.get("/api/v1/_test/api-error")
    def api_error(user: SessionUser) -> None:
        raise ApiError(409, "test_conflict")

    @app.get("/api/v1/_test/boom")
    def boom(user: SessionUser) -> None:
        raise RuntimeError("boom")

    headers = bearer(token_for(db))
    with TestClient(app, raise_server_exceptions=False) as test_client:
        cases = {
            "/api/v1/_test/http404": (404, error_body("not_found")),
            "/api/v1/_test/api-error": (409, error_body("test_conflict")),
            "/api/v1/_test/boom": (500, error_body("internal_error", retryable=True)),
            "/api/v1/_test/missing": (404, error_body("not_found")),
        }
        for path, (status, body) in cases.items():
            response = test_client.get(path, headers=headers)
            assert (response.status_code, response.json()) == (status, body), path
            assert "www-authenticate" not in response.headers
        wrong_method = test_client.delete(PRIVATE, headers=headers)
        assert wrong_method.status_code == 405
        assert wrong_method.json() == error_body("method_not_allowed")
