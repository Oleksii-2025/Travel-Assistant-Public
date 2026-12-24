"""``partner_links_available`` of ``GET /api/v1/me``.

The value is ``links_router.partner_links_ready`` as a bool, the same check the partner
link endpoint makes before it answers 503. So for every configuration below, ``/me``
says ``true`` exactly when ``POST /api/v1/flights/partner-link`` is not refused with 503.
Test values only (``tests.test_flights_links_projects``); no request leaves the process.
"""

from __future__ import annotations

from collections.abc import Iterator
from functools import partial
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import ConfigurationError, Settings, load_settings
from app.main import create_app
from app.modules.auth import SessionTokenService
from app.modules.flights import links_router, links_service
from app.modules.flights.links_service import PartnerLinks
from app.modules.outbound import signing, targets
from app.modules.users import UsersService
from tests.fakes import FAKE_MARKER, FAKE_SECRETS
from tests.test_flights_links_projects import (
    BOT,
    MARKER,
    MINIAPP,
    PARTNER_HOST,
    PARTNERS,
    SOURCE_HOST,
    SOURCES,
    TRS,
    Provider,
    registry,
)
from tests.test_flights_links_service import FakeLinksBudget
from tests.test_users import Clock, FakeDatabase

ME = "/api/v1/me"
LINK = "/api/v1/flights/partner-link"
NOW = 1_800_000_000
USER = 777_000_222
tokens = SessionTokenService(FAKE_SECRETS["session_signing_key"], 43_200)
LINK_BODY: dict[str, Any] = {
    "origin": "ZRH",
    "destination": "PAR",
    "depart_date": "2027-01-16",
    "return_date": None,
    "cabin": "economy",
    "adults": 1,
    "children": 0,
    "infants": 0,
}
ME_FIELDS = {
    "guest",
    "language",
    "home_airport",
    "home_airport_place",
    "partner_links_available",
    "search_links_available",
    "flights_available",
    "trains_available",
}


def settings_with(**changes: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "app_env": "test",
        "travelpayouts_marker": FAKE_MARKER,
        "travelpayouts_market": "ch",
        "flights_enabled": True,
        "partner_links_miniapp_enabled": True,
        "travelpayouts_miniapp_trs": TRS[MINIAPP],
        "travelpayouts_miniapp_marker": MARKER[MINIAPP],
        "miniapp_url": "https://app.example.test/",
        **FAKE_SECRETS,
    }
    values.update(changes)
    return load_settings(**{k: v for k, v in values.items() if v is not None})


def _approve(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test values only: one approved source host and the test partner host for /out."""
    monkeypatch.setattr(links_service, "MINIAPP_SOURCE_HOSTS", SOURCES)
    check = partial(targets.is_allowed_target, allowed_hosts=targets.ALLOWED_HOSTS | PARTNERS)
    monkeypatch.setattr(links_router, "is_allowed_target", check)
    monkeypatch.setattr(signing, "is_allowed_target", check)


@pytest.fixture
def approved(monkeypatch: pytest.MonkeyPatch) -> None:
    _approve(monkeypatch)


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


@pytest.fixture
def links(provider: Provider) -> PartnerLinks:
    return registry(provider, FakeLinksBudget(), sources=(MINIAPP,))


def build(settings: Settings, users: UsersService, **kwargs: Any) -> FastAPI:
    return create_app(settings, users=users, clock=lambda: NOW, **kwargs)


def auth(db: FakeDatabase) -> dict[str, str]:
    token = tokens.issue(db.users[USER].id, USER, now=NOW).token
    return {"Authorization": f"Bearer {token}"}


def available(client: TestClient, db: FakeDatabase) -> bool:
    response = client.get(ME, headers=auth(db))
    assert response.status_code == 200
    body = response.json()
    assert set(body) == ME_FIELDS
    value = body["partner_links_available"]
    assert type(value) is bool
    return value


def link_refused(client: TestClient, db: FakeDatabase) -> bool:
    return client.post(LINK, json=LINK_BODY, headers=auth(db)).status_code == 503


@pytest.fixture
def ready_client(approved: None, users: UsersService, links: PartnerLinks) -> Iterator[TestClient]:
    with TestClient(build(settings_with(), users, partner_links=links)) as client:
        yield client


# --- false: switched off, incomplete, not approved -------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"partner_links_miniapp_enabled": False},
        {"flights_enabled": False},
        {"miniapp_url": None},  # no /out origin: no signed link can be built
    ],
    ids=["partner-links-off", "flights-off", "no-miniapp-url"],
)
def test_a_switch_or_setting_off_is_false(
    approved: None,
    users: UsersService,
    db: FakeDatabase,
    links: PartnerLinks,
    provider: Provider,
    change: dict[str, Any],
) -> None:
    with TestClient(build(settings_with(**change), users, partner_links=links)) as client:
        assert available(client, db) is False
        assert link_refused(client, db)
    assert provider.bodies == []


@pytest.mark.parametrize("missing", ["travelpayouts_miniapp_trs", "travelpayouts_miniapp_marker"])
def test_without_trs_or_marker_it_is_false(
    approved: None, users: UsersService, db: FakeDatabase, missing: str
) -> None:
    # Switched on without them the start stops (unchanged); off, the app starts
    # and nothing is offered.
    with pytest.raises(ConfigurationError):
        settings_with(**{missing: None})
    settings = settings_with(**{missing: None, "partner_links_miniapp_enabled": False})
    with TestClient(build(settings, users)) as client:
        assert client.app.state.partner_links is None  # type: ignore[attr-defined]
        assert available(client, db) is False
        assert link_refused(client, db)


def test_without_a_registry_it_is_false(
    approved: None, users: UsersService, db: FakeDatabase
) -> None:
    class NoDatabase:  # not a Database: create_app builds no registry over it
        async def ping(self, timeout: float) -> None:
            return None

    app = create_app(settings_with(), NoDatabase(), users=users, clock=lambda: NOW)
    with TestClient(app) as client:
        assert client.app.state.partner_links is None  # type: ignore[attr-defined]
        assert available(client, db) is False
        assert link_refused(client, db)


def test_only_the_bot_project_is_false(
    approved: None, users: UsersService, db: FakeDatabase, provider: Provider
) -> None:
    bot_only = registry(provider, FakeLinksBudget(), sources=(BOT,))
    with TestClient(build(settings_with(), users, partner_links=bot_only)) as client:
        assert available(client, db) is False
        assert link_refused(client, db)


def test_a_partner_host_outside_the_real_lists_is_false(
    users: UsersService, db: FakeDatabase, links: PartnerLinks, provider: Provider
) -> None:
    """No monkeypatch: the test partner host is on none of the code's own lists."""
    assert links_service.MINIAPP_SOURCE_HOSTS == SOURCES
    with TestClient(build(settings_with(), users, partner_links=links)) as client:
        assert available(client, db) is False
        assert link_refused(client, db)
    assert provider.bodies == []


@pytest.mark.parametrize("problem", ["two_source_hosts", "partner_not_out_target", "no_partner"])
def test_an_unapproved_host_list_is_false(
    monkeypatch: pytest.MonkeyPatch,
    users: UsersService,
    db: FakeDatabase,
    provider: Provider,
    problem: str,
) -> None:
    monkeypatch.setattr(links_service, "MINIAPP_SOURCE_HOSTS", SOURCES)
    check = partial(targets.is_allowed_target, allowed_hosts=targets.ALLOWED_HOSTS | PARTNERS)
    links = registry(provider, FakeLinksBudget(), sources=(MINIAPP,))
    if problem == "two_source_hosts":
        monkeypatch.setattr(links_service, "MINIAPP_SOURCE_HOSTS", SOURCES | {"www.aviasales.ch"})
        monkeypatch.setattr(links_router, "is_allowed_target", check)
    elif problem == "no_partner":
        monkeypatch.setattr(links_router, "is_allowed_target", check)
        links._services[MINIAPP]._cache._partner_hosts = frozenset()
    # partner_not_out_target: /out keeps its own list (www.sbb.ch only).
    with TestClient(build(settings_with(), users, partner_links=links)) as client:
        assert available(client, db) is False
        assert link_refused(client, db)
    assert provider.bodies == []


def test_by_default_it_is_false(users: UsersService, db: FakeDatabase) -> None:
    settings = load_settings(_env_file=None, app_env="test", **FAKE_SECRETS)
    with TestClient(build(settings, users)) as client:
        assert available(client, db) is False


# --- true: everything ready ----------------------------------------------------------------


def test_everything_ready_is_true_and_the_endpoint_answers(
    ready_client: TestClient, db: FakeDatabase
) -> None:
    assert available(ready_client, db) is True
    assert not link_refused(ready_client, db)


def test_the_readiness_is_read_on_each_request(
    monkeypatch: pytest.MonkeyPatch, ready_client: TestClient, db: FakeDatabase
) -> None:
    assert available(ready_client, db) is True
    monkeypatch.setattr(links_service, "MINIAPP_SOURCE_HOSTS", frozenset())
    assert available(ready_client, db) is False
    assert link_refused(ready_client, db)


def test_patch_answers_the_same_value(ready_client: TestClient, db: FakeDatabase) -> None:
    response = ready_client.patch(ME, json={"language": "it"}, headers=auth(db))
    assert response.status_code == 200
    assert response.json()["partner_links_available"] is True
    assert response.json()["language"] == "it"


# --- nothing else is told ---------------------------------------------------------------------


def test_me_tells_a_bool_only_never_a_configuration_value(
    ready_client: TestClient, db: FakeDatabase
) -> None:
    response = ready_client.get(ME, headers=auth(db))
    text = response.text
    for value in (
        str(TRS[MINIAPP]),
        str(MARKER[MINIAPP]),
        FAKE_MARKER,
        SOURCE_HOST,
        PARTNER_HOST,
        "app.example.test",
        *(str(v) for v in FAKE_SECRETS.values()),
    ):
        assert value not in text, value
    assert response.json() == {
        "guest": False,
        "language": "de",
        "home_airport": None,
        "home_airport_place": None,
        "partner_links_available": True,
        "search_links_available": False,
        "flights_available": True,
        "trains_available": False,
    }


def test_the_other_fields_are_unchanged(
    approved: None, users: UsersService, db: FakeDatabase, links: PartnerLinks
) -> None:
    bodies = []
    for settings in (settings_with(), settings_with(partner_links_miniapp_enabled=False)):
        with TestClient(build(settings, users, partner_links=links)) as client:
            ok = client.patch(ME, json={"home_airport": "GVA"}, headers=auth(db))
            assert ok.status_code == 200
            bodies.append(client.get(ME, headers=auth(db)).json())
    on, off = bodies
    assert on.pop("partner_links_available") is True
    assert off.pop("partner_links_available") is False
    assert on == off
    assert on["home_airport"] == "GVA" and on["home_airport_place"]["code"] == "GVA"


def test_the_readiness_function_never_raises_on_a_bare_state() -> None:
    class State:
        pass

    assert links_router.partner_links_ready(State()) is None
    assert links_router.partner_links_available(State()) is False
    assert links_router.partner_links_available(object()) is False


def test_the_check_is_shared_not_copied() -> None:
    """``/me`` asks the endpoint's own check, it does not repeat the conditions."""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "app/modules/users/router.py").read_text(
        "utf-8"
    )
    assert "from app.modules.flights.links_router import partner_links_available" in source
    for name in ("SOURCE_HOSTS", "PARTNER_URL_HOSTS", "partner_links_on", "is_allowed_target"):
        assert name not in source, name


def test_httpx_is_never_used_by_me(
    monkeypatch: pytest.MonkeyPatch, ready_client: TestClient, db: FakeDatabase
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no request")

    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    assert available(ready_client, db) is True
