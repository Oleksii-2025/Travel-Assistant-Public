"""``POST /api/v1/auth/telegram`` with isolated dependencies.

initData is signed here with the fake bot token (Telegram algorithm);
users come from the real ``UsersService`` over the in-memory database of
``tests/test_users.py`` or from a fake lookup. Time is fixed: no clock, no sleep.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlencode

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.core.config import Settings, load_settings
from app.core.errors import error_body
from app.db.models import Base
from app.main import create_app
from app.modules.auth import SessionTokenService
from app.modules.users import UserProfile, UserSettings, UsersService
from tests.fakes import FAKE_DB_PASSWORD, FAKE_MARKER, FAKE_SECRETS
from tests.test_users import TELEGRAM_OVER_PROFILE, Clock, FakeDatabase

URL = "/api/v1/auth/telegram"
BOT_TOKEN = FAKE_SECRETS["telegram_bot_token"]
SIGNING_KEY = FAKE_SECRETS["session_signing_key"]
NOW = 1_800_000_000
TTL = 43_200
TELEGRAM_ID = 777_000_111
FIRST_NAME = "Fakename-0011"
USERNAME = "fake_username_0012"
USER = {"id": TELEGRAM_ID, "first_name": FIRST_NAME, "username": USERNAME, "language_code": "de"}
BACKEND_DIR = Path(__file__).resolve().parents[1]


def init_data(*, auth_date: int = NOW, user: object = USER, bot_token: str = BOT_TOKEN) -> str:
    fields = {
        "query_id": "AAHfake-query-id-0015",
        "user": json.dumps(user, ensure_ascii=False),
        "auth_date": str(auth_date),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode([*fields.items(), ("hash", digest)], quote_via=quote)


def profile(user_id: int = 5, telegram_user_id: int = TELEGRAM_ID) -> UserProfile:
    t0 = datetime(2026, 11, 29, tzinfo=UTC)
    return UserProfile(
        id=user_id,
        telegram_user_id=telegram_user_id,
        language="ru",
        settings=UserSettings(),
        created_at=t0,
        last_seen_at=t0,
    )


class FakeUsers:
    """Records calls; anything but ``open_app`` and ``get`` fails the test."""

    def __init__(self, *profiles: UserProfile, error: Exception | None = None) -> None:
        self.profiles = {p.telegram_user_id: p for p in profiles}
        self.error = error
        self.calls: list[tuple[int, str | None]] = []

    def open_app(self, telegram_user_id: int, code: str | None) -> UserProfile | None:
        self.calls.append((telegram_user_id, code))
        return self._profile(telegram_user_id)

    def get(self, telegram_user_id: int) -> UserProfile | None:  # the session check only
        self.calls.append((telegram_user_id, "get"))
        return self._profile(telegram_user_id)

    def _profile(self, telegram_user_id: int) -> UserProfile | None:
        if self.error is not None:
            raise self.error
        return self.profiles.get(telegram_user_id)

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"the auth endpoint must not call UsersService.{name}")


def make_client(settings: Settings, users: object, now: float = NOW) -> TestClient:
    app = create_app(settings, users=users, clock=lambda: now)  # type: ignore[arg-type]
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def db() -> FakeDatabase:
    database = FakeDatabase(Clock())
    with database.unit_of_work() as repo:
        repo.get_or_create(TELEGRAM_ID, "ru")  # registered earlier through /start
    return database


@pytest.fixture
def users(db: FakeDatabase) -> UsersService:
    return UsersService(db.unit_of_work)


@pytest.fixture
def client(settings: Settings, users: UsersService) -> Iterator[TestClient]:
    with make_client(settings, users) as test_client:
        yield test_client


def post(client: TestClient, value: object) -> object:
    return client.post(URL, json={"init_data": value})


# --- Success ------------------------------------------------------------------------------


def test_valid_init_data_gives_a_bearer_session(client: TestClient, db: FakeDatabase) -> None:
    response = client.post(URL, json={"init_data": init_data()})

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"access_token", "token_type", "expires_in"}
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == TTL
    claims = SessionTokenService(SIGNING_KEY, TTL).verify(body["access_token"], now=NOW)
    assert claims.user_id == db.users[TELEGRAM_ID].id
    assert claims.telegram_user_id == TELEGRAM_ID
    assert (claims.issued_at, claims.expires_at) == (NOW, NOW + TTL)
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"


def test_response_has_no_personal_data(client: TestClient) -> None:
    response = client.post(URL, json={"init_data": init_data()})

    for value in (FIRST_NAME, USERNAME, str(TELEGRAM_ID), '"de"', '"ru"', "query_id", "user"):
        assert value not in response.text


def test_endpoint_needs_no_bearer_token(client: TestClient) -> None:
    plain = client.post(URL, json={"init_data": init_data()})
    garbage = client.post(
        URL, json={"init_data": init_data()}, headers={"Authorization": "Bearer not-a-token"}
    )

    assert plain.status_code == 200
    assert garbage.status_code == 200


def test_same_init_data_can_be_exchanged_again_within_its_window(
    settings: Settings, users: UsersService
) -> None:
    # Project decision: no cache of used initData (documented limitation).
    value = init_data()
    with make_client(settings, users) as first_client:
        first = first_client.post(URL, json={"init_data": value})
        again = first_client.post(URL, json={"init_data": value})
    with make_client(settings, users, now=NOW + 3600) as later_client:
        later = later_client.post(URL, json={"init_data": value})

    assert [r.status_code for r in (first, again, later)] == [200, 200, 200]
    assert first.json() == again.json()  # deterministic token for the same second
    assert later.json()["access_token"] != first.json()["access_token"]


def test_only_open_app_is_used_and_no_user_is_created(settings: Settings) -> None:
    fake = FakeUsers(profile(user_id=9))
    with make_client(settings, fake) as test_client:
        ok = test_client.post(URL, json={"init_data": init_data()})
        missing = test_client.post(URL, json={"init_data": init_data(user={"id": 1})})

    assert ok.status_code == 200
    assert missing.status_code == 403
    assert fake.calls == [(TELEGRAM_ID, "de"), (1, None)]


@pytest.mark.parametrize(("telegram", "stored", "expected"), TELEGRAM_OVER_PROFILE)
def test_opening_the_app_stores_telegrams_language(
    settings: Settings, users: UsersService, telegram: str | None, stored: str, expected: str
) -> None:
    """The names of places (``/me``, search) follow at once, also at the next opening."""
    users.get_or_create(TELEGRAM_ID, stored)
    user = {"id": TELEGRAM_ID} | ({} if telegram is None else {"language_code": telegram})
    with make_client(settings, users) as test_client:
        token = test_client.post(URL, json={"init_data": init_data(user=user)}).json()
        headers = {"Authorization": f"Bearer {token['access_token']}"}
        assert test_client.get("/api/v1/me", headers=headers).json()["language"] == expected

        again = {"id": TELEGRAM_ID, "language_code": "it"}  # Telegram changed, app reopened
        test_client.post(URL, json={"init_data": init_data(user=again)})
        assert test_client.get("/api/v1/me", headers=headers).json()["language"] == "it"


def test_a_forged_language_changes_nothing(client: TestClient, users: UsersService) -> None:
    forged = init_data().replace("%22de%22", "%22it%22")
    assert forged != init_data()
    assert client.post(URL, json={"init_data": forged}).status_code == 401
    assert users.get(TELEGRAM_ID).language == "ru"  # type: ignore[union-attr]


# --- 401: invalid initData ----------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        init_data(bot_token="fake-other-telegram-token-for-tests-0013"),
        init_data().replace("auth_date=", "auth_date=1"),
        init_data() + "&start_param=x",
        init_data().rsplit("&hash=", 1)[0],
        init_data(auth_date=NOW - 3601),  # expired
        init_data(auth_date=NOW + 61),  # in the future
        init_data(user={"id": True}),
        init_data(user=[1]),
        "",
        "not initData at all",
        "a" * 5000,
    ],
    ids=[
        "other-bot",
        "changed",
        "added-field",
        "no-hash",
        "expired",
        "future",
        "bool-id",
        "user-list",
        "empty",
        "garbage",
        "too-long",
    ],
)
def test_invalid_init_data_is_401_without_a_reason(client: TestClient, value: str) -> None:
    response = client.post(URL, json={"init_data": value})

    assert response.status_code == 401
    assert response.json() == error_body("unauthorized")


def test_init_data_on_the_age_boundary(settings: Settings, users: UsersService) -> None:
    value = init_data(auth_date=NOW - 3600)
    with make_client(settings, users) as ok_client:
        assert ok_client.post(URL, json={"init_data": value}).status_code == 200
    with make_client(settings, users, now=NOW + 1) as late_client:
        assert late_client.post(URL, json={"init_data": value}).status_code == 401


# --- 400: malformed body ------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not json",
        b"\xff\xfe",
        b"[]",
        b'"init_data"',
        b"null",
        b"{}",
        b'{"init_data": 1}',
        b'{"init_data": null}',
        b'{"init_data": ["x"]}',
        b'{"init_data": {"user": 1}}',
        b'{"init_data": true}',
        b'{"init_data": NaN}',
        b'{"init_data": "a", "extra": 1}',
        b'{"initData": "a"}',
        b'{"init_data": "a", "init_data": "b"}',
        b'{"init_data": "a"',
        b'{"init_data": "' + b"a" * (33 * 1024) + b'"}',
    ],
)
def test_malformed_body_is_400(client: TestClient, content: bytes) -> None:
    response = client.post(URL, content=content, headers={"Content-Type": "application/json"})

    assert response.status_code == 400
    assert response.json() == error_body("bad_request")


@pytest.mark.parametrize(
    "content_type", [None, "text/plain", "application/x-www-form-urlencoded", "application/jsonx"]
)
def test_body_must_be_declared_as_json(client: TestClient, content_type: str | None) -> None:
    headers = {"Content-Type": content_type} if content_type else {}
    content = json.dumps({"init_data": init_data()}).encode()

    response = client.post(URL, content=content, headers=headers)

    assert response.status_code == 400


def test_json_content_type_with_charset_is_accepted(client: TestClient) -> None:
    content = json.dumps({"init_data": init_data()}).encode()

    response = client.post(
        URL, content=content, headers={"Content-Type": "application/json; charset=utf-8"}
    )

    assert response.status_code == 200


def test_init_data_in_the_query_string_is_not_accepted(client: TestClient) -> None:
    response = client.post(URL, params={"init_data": init_data()})

    assert response.status_code == 400


def test_get_is_not_allowed(client: TestClient, db: FakeDatabase) -> None:
    # Only POST is public (allowlist of method + path): another method needs a
    # session first, and then gets the usual 405.
    token = SessionTokenService(SIGNING_KEY, TTL).issue(
        db.users[TELEGRAM_ID].id, TELEGRAM_ID, now=NOW
    )
    assert client.get(URL).status_code == 401
    authorized = client.get(URL, headers={"Authorization": f"Bearer {token.token}"})
    assert authorized.status_code == 405


# --- 403: not registered ------------------------------------------------------------------


def test_unregistered_user_is_403_and_not_created(settings: Settings, db: FakeDatabase) -> None:
    before = dict(db.users)
    with make_client(settings, UsersService(db.unit_of_work)) as test_client:
        response = test_client.post(URL, json={"init_data": init_data(user={"id": 4242})})

    assert response.status_code == 403
    assert response.json() == error_body("user_not_registered")
    assert db.users == before
    assert 4242 not in db.users


def test_deleted_user_cannot_get_a_new_session(settings: Settings, db: FakeDatabase) -> None:
    users = UsersService(db.unit_of_work)
    users.delete(TELEGRAM_ID)  # /deletedata
    with make_client(settings, users) as test_client:
        response = test_client.post(URL, json={"init_data": init_data()})

    assert response.status_code == 403
    assert db.users == {}


# --- no cache keeps a refusal ------------------------------------------------


@pytest.mark.parametrize(
    ("request_kwargs", "status", "code"),
    [
        ({"content": b"{}", "headers": {"Content-Type": "application/json"}}, 400, "bad_request"),
        ({"json": {"init_data": init_data(bot_token="fake-other-bot-token")}}, 401, "unauthorized"),
        ({"json": {"init_data": init_data(user={"id": 4242})}}, 403, "user_not_registered"),
    ],
)
def test_refusals_are_not_stored_by_caches(
    client: TestClient, request_kwargs: dict[str, object], status: int, code: str
) -> None:
    """400, 401 and 403 carry the same ``Cache-Control: no-store`` (and ``Pragma``) as the
    session itself, exactly once; the body is unchanged."""
    response = client.post(URL, **request_kwargs)  # type: ignore[arg-type]

    assert response.status_code == status
    assert response.json() == error_body(code)
    assert response.headers.get_list("cache-control") == ["no-store"]
    assert response.headers.get_list("pragma") == ["no-cache"]


def test_the_session_answer_keeps_a_single_no_store(client: TestClient) -> None:
    response = client.post(URL, json={"init_data": init_data()})

    assert response.status_code == 200
    assert response.headers.get_list("cache-control") == ["no-store"]
    assert response.headers.get_list("pragma") == ["no-cache"]


def test_other_answers_keep_their_headers(settings: Settings) -> None:
    """Only the three refusals of the exchange changed: 503 of the exchange and the 401 of a
    private route without a session are as before (no Cache-Control added)."""
    with make_client(settings, FakeUsers(error=OperationalError("SELECT", {}, None))) as c:
        unavailable = c.post(URL, json={"init_data": init_data()})
        private = c.get("/api/v1/me")

    assert unavailable.status_code == 503
    assert "cache-control" not in unavailable.headers
    assert private.status_code == 401
    assert "cache-control" not in private.headers


# --- 503: configuration or database -------------------------------------------------------


def test_database_error_is_503(settings: Settings, caplog: pytest.LogCaptureFixture) -> None:
    failing = FakeUsers(
        error=OperationalError("SELECT", {}, Exception(f"host db password {FAKE_DB_PASSWORD}"))
    )
    with caplog.at_level(logging.DEBUG), make_client(settings, failing) as test_client:
        response = test_client.post(URL, json={"init_data": init_data()})

    assert response.status_code == 503
    assert response.json() == error_body("service_unavailable", retryable=True)
    assert "OperationalError" in caplog.text
    assert FAKE_DB_PASSWORD not in caplog.text + response.text


def test_unreachable_real_database_is_503(caplog: pytest.LogCaptureFixture) -> None:
    settings = load_settings(
        _env_file=None,
        app_env="test",
        telegram_bot_token=BOT_TOKEN,
        session_signing_key=SIGNING_KEY,
        database_url=f"postgresql://auth_user:{FAKE_DB_PASSWORD}@127.0.0.1:1/db",
        db_connect_timeout=2,
    )
    app = create_app(settings, clock=lambda: NOW)
    with caplog.at_level(logging.DEBUG), TestClient(app, raise_server_exceptions=False) as c:
        response = c.post(URL, json={"init_data": init_data()})

    assert isinstance(app.state.users, UsersService)
    assert response.status_code == 503
    for text in (response.text, caplog.text):
        assert FAKE_DB_PASSWORD not in text
        assert "auth_user" not in text


def test_no_database_is_503(caplog: pytest.LogCaptureFixture) -> None:
    settings = load_settings(
        _env_file=None,
        app_env="test",
        telegram_bot_token=BOT_TOKEN,
        session_signing_key=SIGNING_KEY,
    )
    with TestClient(create_app(settings, clock=lambda: NOW)) as test_client:
        response = test_client.post(URL, json={"init_data": init_data()})

    assert response.status_code == 503
    assert response.json() == error_body("service_unavailable", retryable=True)


@pytest.mark.parametrize(
    ("overrides", "variable"),
    [
        ({"telegram_bot_token": None}, "TELEGRAM_BOT_TOKEN"),
        ({"session_signing_key": None}, "SESSION_SIGNING_KEY"),
        ({"session_signing_key": "fake-short-key-0018"}, "SESSION_SIGNING_KEY"),
    ],
)
def test_missing_or_weak_auth_configuration_is_503(
    users: UsersService,
    caplog: pytest.LogCaptureFixture,
    overrides: dict[str, object],
    variable: str,
) -> None:
    values: dict[str, object] = {**FAKE_SECRETS, "travelpayouts_marker": FAKE_MARKER}
    values.update(overrides)
    settings = load_settings(_env_file=None, app_env="test", **values)
    with caplog.at_level(logging.WARNING):
        app = create_app(settings, users=users, clock=lambda: NOW)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.post(URL, json={"init_data": init_data()})
        health = test_client.get("/api/v1/health")

    assert app.state.miniapp_auth is None
    assert response.status_code == 503
    assert response.json() == error_body("service_unavailable", retryable=True)
    assert health.status_code == 200
    assert variable in caplog.text
    for secret in (*FAKE_SECRETS.values(), "fake-short-key-0018"):
        assert secret not in caplog.text


def test_malformed_body_is_400_even_without_configuration() -> None:
    settings = load_settings(_env_file=None, app_env="test")
    with TestClient(create_app(settings)) as test_client:
        bad = test_client.post(URL, content=b"[]", headers={"Content-Type": "application/json"})
        good = test_client.post(URL, json={"init_data": init_data()})

    assert bad.status_code == 400
    assert good.status_code == 503


def test_unexpected_error_is_500_without_details(settings: Settings) -> None:
    failing = FakeUsers(error=RuntimeError(f"boom {BOT_TOKEN}"))
    with make_client(settings, failing) as test_client:
        response = test_client.post(URL, json={"init_data": init_data()})

    assert response.status_code == 500
    assert response.json() == error_body("internal_error", retryable=True)
    assert "boom" not in response.text


# --- Privacy ------------------------------------------------------------------------------


def test_no_secrets_or_init_data_in_responses_or_logs(
    settings: Settings, users: UsersService, caplog: pytest.LogCaptureFixture
) -> None:
    good = init_data()
    values = [good, init_data(bot_token="fake-other-telegram-token-for-tests-0013")]
    values += [init_data(auth_date=NOW - 10**6), init_data(user={"id": 4242})]
    with caplog.at_level(logging.DEBUG), make_client(settings, users) as test_client:
        responses = [test_client.post(URL, json={"init_data": v}) for v in values]
        responses.append(test_client.post(URL, content=b"{", headers={"Content-Type": "x"}))

    assert [r.status_code for r in responses] == [200, 401, 401, 403, 400]
    token = responses[0].json()["access_token"]
    logs = caplog.text
    hashes = [v.rsplit("hash=", 1)[1] for v in values]
    for value in (BOT_TOKEN, SIGNING_KEY, token, FIRST_NAME, USERNAME, str(TELEGRAM_ID), "4242"):
        assert value not in logs
    for value in (*values, *hashes, "AAHfake-query-id-0015"):
        assert value not in logs
        for response in responses:
            assert value not in response.text
    for response in responses[1:]:
        assert token not in response.text
        assert "signature" not in response.text and "expired" not in response.text


# --- Storage unchanged --------------------------------------------------------------------


def test_no_new_tables_or_migrations() -> None:
    # Auth stores nothing of its own; the other tables are the OJP request budget
    #  and the Travelpayouts request budget
    #  and the Partner Links budget
    # and the Travelpayouts GraphQL budget.
    assert set(Base.metadata.tables) == {
        "users",
        "ojp_request_log",
        "travelpayouts_request_log",
        "travelpayouts_pause",
        "travelpayouts_links_request_log",
        "travelpayouts_links_pause",
        "travelpayouts_graphql_request_log",
        "travelpayouts_graphql_pause",
    }
    versions = sorted(p.name for p in (BACKEND_DIR / "migrations" / "versions").glob("*.py"))
    assert versions == [
        "0001_create_users.py",
        "0002_create_ojp_request_log.py",
        "0003_create_travelpayouts_budget.py",
        "0004_create_travelpayouts_links_request_log.py",
        "0005_create_travelpayouts_links_pause.py",
        "0006_create_travelpayouts_graphql_budget.py",
    ]


def test_route_is_documented_as_a_public_post(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    operation = schema["paths"][URL]

    assert set(operation) == {"post"}
    assert "security" not in operation["post"]
    assert "securitySchemes" not in schema.get("components", {})
    body = operation["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert body["properties"] == {"init_data": {"title": "Init Data", "type": "string"}}
    assert body["additionalProperties"] is False
