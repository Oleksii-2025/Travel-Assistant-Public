"""``GET`` and ``PATCH /api/v1/me`` (language and home airport only).

Users come from the real ``UsersService`` over the in-memory database of
``tests/test_users.py``; places from the real catalog; tokens from the real
``SessionTokenService``. Time is fixed.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.core.config import Settings
from app.core.errors import error_body
from app.main import create_app
from app.modules.auth import SessionTokenService
from app.modules.places import PlacesService
from app.modules.users import UserProfile, UsersService
from tests.fakes import FAKE_SECRETS
from tests.test_users import Clock, FakeDatabase, InMemoryUserRepository

URL = "/api/v1/me"
NOW = 1_800_000_000
TELEGRAM_ID = 777_000_111
tokens = SessionTokenService(FAKE_SECRETS["session_signing_key"], 43_200)


@pytest.fixture(scope="module")
def catalog() -> PlacesService:
    return PlacesService.from_file()


@pytest.fixture
def db() -> FakeDatabase:
    database = FakeDatabase(Clock())
    with database.unit_of_work() as repo:
        repo.get_or_create(TELEGRAM_ID, "fr")
    return database


@pytest.fixture
def users(db: FakeDatabase) -> UsersService:
    return UsersService(db.unit_of_work)


def build(settings: Settings, users: object, **kwargs: object):  # type: ignore[no-untyped-def]
    return create_app(settings, users=users, clock=lambda: NOW, **kwargs)  # type: ignore[arg-type]


@pytest.fixture
def client(settings: Settings, users: UsersService) -> Iterator[TestClient]:
    with TestClient(build(settings, users), raise_server_exceptions=False) as test_client:
        yield test_client


def auth(db: FakeDatabase) -> dict[str, str]:
    token = tokens.issue(db.users[TELEGRAM_ID].id, TELEGRAM_ID, now=NOW).token
    return {"Authorization": f"Bearer {token}"}


def assert_invalid(response: object, *fields: str) -> None:
    assert response.status_code == 422  # type: ignore[attr-defined]
    body = response.json()  # type: ignore[attr-defined]
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["fields"] == sorted(fields)


# --- authorization -------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "PATCH"])
def test_me_needs_a_session(client: TestClient, method: str) -> None:
    for headers in ({}, {"Authorization": "Bearer garbage"}):
        response = client.request(method, URL, headers=headers, json={"language": "de"})
        assert response.status_code == 401
        assert response.json() == error_body("unauthorized")
        assert response.headers["www-authenticate"] == "Bearer"


def test_other_methods_are_not_allowed(client: TestClient, db: FakeDatabase) -> None:
    assert client.post(URL, headers=auth(db), json={}).status_code == 405
    assert client.delete(URL, headers=auth(db)).status_code == 405


def test_deleted_user_gets_401(client: TestClient, db: FakeDatabase, users: UsersService) -> None:
    headers = auth(db)
    users.delete(TELEGRAM_ID)

    assert client.get(URL, headers=headers).status_code == 401


# --- GET ------------------------------------------------------------------------------------


def test_get_returns_language_and_no_airport(client: TestClient, db: FakeDatabase) -> None:
    response = client.get(URL, headers=auth(db))

    assert response.status_code == 200
    assert response.json() == {
        "guest": False,
        "language": "fr",
        "home_airport": None,
        "home_airport_place": None,
        "partner_links_available": False,
        "search_links_available": False,
        "flights_available": False,
        "trains_available": False,
    }
    assert response.headers["cache-control"] == "no-store"


def test_get_returns_the_localized_home_airport(
    client: TestClient, db: FakeDatabase, users: UsersService, catalog: PlacesService
) -> None:
    from app.modules.users import UserSettingsUpdate

    users.update_settings(TELEGRAM_ID, UserSettingsUpdate(home_airport="GVA"))

    body = client.get(URL, headers=auth(db)).json()

    gva = catalog.get("GVA", "fr")
    assert gva is not None
    assert body["home_airport"] == "GVA"
    assert body["home_airport_place"]["code"] == "GVA"
    assert body["home_airport_place"]["kind"] == "airport"
    assert body["home_airport_place"]["name"] == gva.name
    assert body["home_airport_place"]["display_lang"] == "fr"


def test_get_exposes_nothing_else(
    client: TestClient, db: FakeDatabase, users: UsersService
) -> None:
    from app.modules.users import UserSettingsUpdate

    users.update_settings(TELEGRAM_ID, UserSettingsUpdate(notifications_opt_in=True))
    response = client.get(URL, headers=auth(db))

    assert set(response.json()) == {
        "guest",
        "language",
        "home_airport",
        "home_airport_place",
        "partner_links_available",
        "search_links_available",
        "flights_available",
        "trains_available",
    }
    for value in (str(TELEGRAM_ID), str(db.users[TELEGRAM_ID].id), "notifications", "created"):
        assert value not in response.text


# --- PATCH: language --------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["fr", "de", "it", "en", "ru"])
def test_patch_language(client: TestClient, db: FakeDatabase, language: str) -> None:
    response = client.patch(URL, headers=auth(db), json={"language": language})

    assert response.status_code == 200
    assert response.json()["language"] == language
    assert db.users[TELEGRAM_ID].language == language
    assert client.get(URL, headers=auth(db)).json()["language"] == language


def test_new_language_also_localizes_places(
    client: TestClient, db: FakeDatabase, catalog: PlacesService
) -> None:
    client.patch(URL, headers=auth(db), json={"language": "de", "home_airport": "ZRH"})

    me = client.get(URL, headers=auth(db)).json()
    places = client.get("/api/v1/places", params={"q": "ZRH"}, headers=auth(db)).json()

    zrh = catalog.get("ZRH", "de")
    assert zrh is not None
    assert me["home_airport_place"]["name"] == zrh.name
    assert places["items"][0]["display_lang"] == "de"


@pytest.mark.parametrize("language", ["es", "", "FR", "english", 5, True])
def test_patch_rejects_unsupported_language(
    client: TestClient, db: FakeDatabase, language: object
) -> None:
    response = client.patch(URL, headers=auth(db), json={"language": language})

    assert_invalid(response, "body.language")
    assert db.users[TELEGRAM_ID].language == "fr"


def test_language_cannot_be_cleared(client: TestClient, db: FakeDatabase) -> None:
    assert_invalid(client.patch(URL, headers=auth(db), json={"language": None}), "body.language")


# --- PATCH: home airport -------------------------------------------------------------------


@pytest.mark.parametrize("code", ["GVA", "zrh", " bsl "])
def test_patch_home_airport(client: TestClient, db: FakeDatabase, code: str) -> None:
    response = client.patch(URL, headers=auth(db), json={"home_airport": code})

    expected = code.strip().upper()
    assert response.status_code == 200
    assert response.json()["home_airport"] == expected
    assert response.json()["home_airport_place"]["code"] == expected
    assert db.users[TELEGRAM_ID].settings["home_airport"] == expected


def test_patch_can_clear_the_home_airport(client: TestClient, db: FakeDatabase) -> None:
    client.patch(URL, headers=auth(db), json={"home_airport": "GVA"})

    response = client.patch(URL, headers=auth(db), json={"home_airport": None})

    assert response.json()["home_airport"] is None
    assert response.json()["home_airport_place"] is None
    assert db.users[TELEGRAM_ID].settings.get("home_airport") is None


def test_patch_language_keeps_the_airport(client: TestClient, db: FakeDatabase) -> None:
    client.patch(URL, headers=auth(db), json={"home_airport": "GVA"})

    response = client.patch(URL, headers=auth(db), json={"language": "it"})

    assert response.json()["home_airport"] == "GVA"


@pytest.mark.parametrize(
    "code",
    [
        "XXX",  # not in the catalog
        "PAR",  # a city, not an airport
        "BRN",  # Swiss airport in the catalog but not offered
        "MLH",  # alias of BSL, never a place of its own
    ],
)
def test_unknown_or_unavailable_airport_is_refused(
    client: TestClient, db: FakeDatabase, code: str
) -> None:
    response = client.patch(URL, headers=auth(db), json={"home_airport": code})

    assert_invalid(response, "body.home_airport")
    assert code not in response.text
    assert db.users[TELEGRAM_ID].settings.get("home_airport") is None


@pytest.mark.parametrize("code", ["GV", "GVAX", "G1A", "", 123, ["GVA"]])
def test_malformed_airport_is_refused(client: TestClient, db: FakeDatabase, code: object) -> None:
    assert_invalid(
        client.patch(URL, headers=auth(db), json={"home_airport": code}), "body.home_airport"
    )


def test_nothing_is_written_when_one_field_is_invalid(client: TestClient, db: FakeDatabase) -> None:
    response = client.patch(URL, headers=auth(db), json={"language": "de", "home_airport": "XXX"})

    assert response.status_code == 422
    assert db.users[TELEGRAM_ID].language == "fr"


# --- PATCH: body ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "fields"),
    [
        ({}, ["body"]),
        ({"name": "Fakename-0011"}, ["body.name"]),
        ({"notifications_opt_in": True}, ["body.notifications_opt_in"]),
        ({"language": "de", "username": "x"}, ["body.username"]),
    ],
)
def test_patch_refuses_empty_or_unknown_fields(
    client: TestClient, db: FakeDatabase, body: dict, fields: list[str]
) -> None:
    response = client.patch(URL, headers=auth(db), json=body)

    assert_invalid(response, *fields)
    assert "Fakename-0011" not in response.text
    assert db.users[TELEGRAM_ID].settings.get("notifications_opt_in") in (None, False)


def test_patch_refuses_a_non_object_body(client: TestClient, db: FakeDatabase) -> None:
    for content in (b"[]", b"not json", b'"de"'):
        response = client.patch(
            URL, headers={**auth(db), "Content-Type": "application/json"}, content=content
        )
        assert response.status_code == 422


# --- unavailable dependencies -------------------------------------------------------------------


class FailingUsers:
    def __init__(self, profile: UserProfile) -> None:
        self.profile = profile
        self.fail_reads = False

    def get(self, telegram_user_id: int) -> UserProfile | None:
        if self.fail_reads:
            raise OperationalError("SELECT", {}, Exception("db down"))
        return self.profile

    def update_profile(self, telegram_user_id: int, **changes: object) -> UserProfile:
        raise OperationalError("UPDATE", {}, Exception("db down"))


def test_database_errors_are_503(
    settings: Settings, db: FakeDatabase, users: UsersService, caplog: pytest.LogCaptureFixture
) -> None:
    profile = users.get(TELEGRAM_ID)
    assert profile is not None
    failing = FailingUsers(profile)
    with (
        caplog.at_level(logging.DEBUG),
        TestClient(build(settings, failing), raise_server_exceptions=False) as test_client,
    ):
        patch = test_client.patch(URL, headers=auth(db), json={"language": "de"})
        failing.fail_reads = True
        get = test_client.get(URL, headers=auth(db))

    assert patch.status_code == 503
    assert patch.json() == error_body("service_unavailable", retryable=True)
    assert get.status_code == 503  # the session check itself fails first
    assert "OperationalError" in caplog.text
    assert str(TELEGRAM_ID) not in caplog.text


def test_failure_on_the_second_field_keeps_the_first_unchanged(
    client: TestClient, db: FakeDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.patch(URL, headers=auth(db), json={"home_airport": "BSL"})
    rollbacks = db.rollbacks

    def fail(self: InMemoryUserRepository, user: object, settings: object) -> None:
        raise OperationalError("UPDATE users", {}, Exception("db down"))

    # The language is written first; saving the airport fails inside the same transaction.
    monkeypatch.setattr(InMemoryUserRepository, "set_settings", fail)
    response = client.patch(URL, headers=auth(db), json={"language": "de", "home_airport": "GVA"})

    assert response.status_code == 503
    assert response.json() == error_body("service_unavailable", retryable=True)
    assert db.rollbacks == rollbacks + 1
    assert db.users[TELEGRAM_ID].language == "fr"
    assert db.users[TELEGRAM_ID].settings["home_airport"] == "BSL"
    monkeypatch.undo()
    me = client.get(URL, headers=auth(db)).json()
    assert (me["language"], me["home_airport"]) == ("fr", "BSL")


def test_both_fields_are_saved_in_one_transaction(client: TestClient, db: FakeDatabase) -> None:
    before = db.commits
    client.patch(URL, headers=auth(db), json={"language": "en"})
    one_field = db.commits - before

    before = db.commits
    response = client.patch(URL, headers=auth(db), json={"language": "it", "home_airport": "ZRH"})
    both_fields = db.commits - before

    assert response.status_code == 200
    assert (response.json()["language"], response.json()["home_airport"]) == ("it", "ZRH")
    assert db.users[TELEGRAM_ID].language == "it"
    assert db.users[TELEGRAM_ID].settings["home_airport"] == "ZRH"
    assert both_fields == one_field  # no extra transaction for the second field


def test_patch_airport_only_keeps_the_language(client: TestClient, db: FakeDatabase) -> None:
    client.patch(URL, headers=auth(db), json={"language": "en"})

    response = client.patch(URL, headers=auth(db), json={"home_airport": "GVA"})

    assert response.json()["language"] == "en"
    assert db.users[TELEGRAM_ID].language == "en"
    assert db.users[TELEGRAM_ID].settings["home_airport"] == "GVA"


def test_catalog_unavailable(settings: Settings, db: FakeDatabase, users: UsersService) -> None:
    from app.modules.users import UserSettingsUpdate

    users.update_settings(TELEGRAM_ID, UserSettingsUpdate(home_airport="GVA"))
    app = build(settings, users)
    app.state.places = None  # as when the catalog failed to load
    with TestClient(app, raise_server_exceptions=False) as test_client:
        get = test_client.get(URL, headers=auth(db))
        set_airport = test_client.patch(URL, headers=auth(db), json={"home_airport": "ZRH"})
        set_language = test_client.patch(URL, headers=auth(db), json={"language": "en"})
        clear = test_client.patch(URL, headers=auth(db), json={"home_airport": None})

    assert get.status_code == 200
    assert get.json()["home_airport"] == "GVA"
    assert get.json()["home_airport_place"] is None
    assert set_airport.status_code == 503  # cannot check the code without the catalog
    assert set_language.status_code == 200
    assert clear.status_code == 200
    assert db.users[TELEGRAM_ID].settings.get("home_airport") is None


def test_no_personal_data_in_logs(
    client: TestClient, db: FakeDatabase, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        client.patch(URL, headers=auth(db), json={"language": "ru", "home_airport": "GVA"})
        client.patch(URL, headers=auth(db), json={"home_airport": "XXX"})
        client.get(URL, headers=auth(db))

    for value in (str(TELEGRAM_ID), "GVA", "XXX", auth(db)["Authorization"].split()[1]):
        assert value not in caplog.text
