"""``POST /api/v1/flights/partner-link`` — the Mini App's Aviasales link.

The whole stack runs: session middleware and per-user limit, ``links_router``, the
``PartnerLinks`` registry with the Mini App's ``PartnerLinksService`` (cache, single-flight,
``FakeLinksBudget``) and its ``PartnerLinksClient`` on ``httpx.MockTransport``, and the
signed ``/out`` link. Users come from the in-memory database of ``tests/test_users.py``.
No network (the root conftest also blocks real requests), no PostgreSQL.

The approved host lists are empty in the code. Tests that need a link pretend, with
``monkeypatch`` and test values only, that one source host (``www.aviasales.com``), one
partner host (``partner.example``) and that partner host as a ``/out`` target are approved;
every other test runs on the real, empty lists.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from datetime import datetime
from functools import partial
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import Settings, load_settings
from app.db.session import Database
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

URL = "/api/v1/flights/partner-link"
ZURICH = ZoneInfo("Europe/Zurich")
NOW = int(datetime(2026, 12, 19, 12, 0, tzinfo=ZURICH).timestamp())  # today: 2026-12-19
TTL = 43_200
USER = 3101
TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
APP_ORIGIN = "https://app.example.test"
BODY: dict[str, Any] = {
    "origin": "ZRH",
    "destination": "PAR",
    "depart_date": "2027-01-16",
    "return_date": None,
    "cabin": "economy",
    "adults": 1,
    "children": 0,
    "infants": 0,
}
SOURCE_URL = f"https://{SOURCE_HOST}/search/ZRH1601PAR1"

tokens = SessionTokenService(FAKE_SECRETS["session_signing_key"], TTL)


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
        "miniapp_url": f"{APP_ORIGIN}/",
        **FAKE_SECRETS,
    }
    values.update(changes)
    return load_settings(**{k: v for k, v in values.items() if v is not None})


def _out_hosts() -> frozenset[str]:
    return targets.ALLOWED_HOSTS | PARTNERS


@pytest.fixture
def approved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test values only: one approved source host, the test partner host accepted by the
    Mini App project's cache (``registry``) and by ``/out``."""
    monkeypatch.setattr(links_service, "MINIAPP_SOURCE_HOSTS", SOURCES)
    check = partial(targets.is_allowed_target, allowed_hosts=_out_hosts())
    monkeypatch.setattr(links_router, "is_allowed_target", check)
    monkeypatch.setattr(signing, "is_allowed_target", check)


@pytest.fixture
def db() -> FakeDatabase:
    database = FakeDatabase(Clock())
    with database.unit_of_work() as repo:
        repo.get_or_create(USER, "fr")
    return database


@pytest.fixture
def users(db: FakeDatabase) -> UsersService:
    return UsersService(db.unit_of_work)


@pytest.fixture
def provider() -> Provider:
    return Provider()


@pytest.fixture
def budget() -> FakeLinksBudget:
    return FakeLinksBudget()


def build(settings: Settings, users: UsersService, **kwargs: Any) -> FastAPI:
    return create_app(settings, users=users, clock=lambda: NOW, **kwargs)


@pytest.fixture
def links(provider: Provider, budget: FakeLinksBudget) -> PartnerLinks:
    return registry(provider, budget, sources=(MINIAPP,))


@pytest.fixture
def client(users: UsersService, links: PartnerLinks) -> Iterator[TestClient]:
    app = build(settings_with(), users, partner_links=links)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def auth(db: FakeDatabase) -> dict[str, str]:
    token = tokens.issue(db.users[USER].id, USER, now=NOW).token
    return {"Authorization": f"Bearer {token}"}


def post(client: TestClient, db: FakeDatabase, **changes: Any) -> httpx.Response:
    return client.post(URL, json=BODY | changes, headers=auth(db))


def error(response: httpx.Response) -> dict[str, Any]:
    return response.json()["error"]  # type: ignore[no-any-return]


def assert_off(response: httpx.Response) -> None:
    assert response.status_code == 503
    assert error(response) == {
        "code": "service_unavailable",
        "message_key": "errors.service_unavailable",
        "retryable": False,
    }
    assert response.headers["cache-control"] == "no-store"


def signed_target(url: str) -> str:
    """The partner URL inside a signed /out link (checked to be one)."""
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "app.example.test", "/out")
    query = parse_qs(parts.query, strict_parsing=True)
    assert sorted(query) == ["exp", "sig", "u"]
    assert all(len(values) == 1 for values in query.values())
    return query["u"][0]


# --- registration and protection --------------------------------------------------------


def test_only_post_is_registered(approved: None, client: TestClient, db: FakeDatabase) -> None:
    assert post(client, db).status_code == 200
    for method in ("GET", "PUT", "PATCH", "DELETE"):
        assert client.request(method, URL, headers=auth(db)).status_code == 405


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer v1.fake.fake"}, {"Authorization": "Basic x"}],
)
def test_a_request_without_a_valid_session_is_refused_before_anything_is_sent(
    approved: None, client: TestClient, provider: Provider, headers: dict[str, str]
) -> None:
    response = client.post(URL, json=BODY, headers=headers)
    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"
    assert provider.bodies == []


# --- the link: the Mini App's project only ------------------------------------------------


def test_a_link_is_the_signed_out_link_of_the_mini_app_projects_partner_link(
    approved: None,
    client: TestClient,
    db: FakeDatabase,
    provider: Provider,
    budget: FakeLinksBudget,
) -> None:
    response = post(client, db)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert list(response.json()) == ["url"]
    target = signed_target(response.json()["url"])
    assert urlsplit(target).netloc == PARTNER_HOST
    # One POST, of the Mini App's project, with its fixed sub_id, built by search_url.
    assert len(provider.bodies) == 1
    sent = provider.bodies[0]
    assert sent["trs"] == TRS[MINIAPP] and sent["marker"] == int(MARKER[MINIAPP])
    assert sent["shorten"] is False
    assert sent["links"] == [{"url": SOURCE_URL, "sub_id": "telegram_miniapp"}]
    assert budget.calls == [int(MARKER[MINIAPP])]
    # /out itself accepts the link and sends the browser to the partner link.
    redirect = client.get(response.json()["url"].removeprefix(APP_ORIGIN), follow_redirects=False)
    assert redirect.status_code in (302, 303, 307)
    assert redirect.headers["location"] == target


def test_the_route_dates_class_and_passengers_come_from_the_validated_search(
    approved: None, client: TestClient, db: FakeDatabase, provider: Provider
) -> None:
    response = post(
        client,
        db,
        origin="GVA",
        destination="LON",
        return_date="2027-01-20",
        cabin="business",
        adults=2,
        children=1,
        infants=1,
    )
    assert response.status_code == 200 and response.json()["url"] is not None
    assert provider.bodies[0]["links"] == [
        {"url": f"https://{SOURCE_HOST}/search/GVA1601LON2001c211", "sub_id": "telegram_miniapp"}
    ]


def test_with_both_projects_built_only_the_mini_app_project_is_used(
    approved: None, users: UsersService, db: FakeDatabase, provider: Provider
) -> None:
    both = registry(provider, FakeLinksBudget(), sources=(BOT, MINIAPP))
    with TestClient(build(settings_with(), users, partner_links=both)) as client:
        assert post(client, db).json()["url"] is not None
    assert provider.by_marker() == {int(MARKER[MINIAPP]): 1}
    assert [link["sub_id"] for body in provider.bodies for link in body["links"]] == [
        "telegram_miniapp"
    ]


@pytest.mark.parametrize(
    "field",
    [
        "source",
        "traffic_source",
        "sub_id",
        "trs",
        "marker",
        "url",
        "source_url",
        "partner_url",
        "host",
        "project",
        "token",
        "selected_date",
    ],
)
def test_the_client_cannot_name_a_source_label_project_or_url(
    approved: None, client: TestClient, db: FakeDatabase, provider: Provider, field: str
) -> None:
    for value in ("telegram_bot", "https://evil.example/search/ZRH1601PAR1", 4242, None):
        response = post(client, db, **{field: value})
        assert response.status_code == 422, field
        assert error(response)["fields"] == [f"body.{field}"]
        assert "evil.example" not in response.text and "telegram_bot" not in response.text
    assert provider.bodies == []


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"origin": "zrh"}, "origin"),
        ({"origin": "ZRHX"}, "origin"),
        ({"origin": "https://evil.example"}, "origin"),
        ({"destination": "ZRH"}, "destination"),
        ({"destination": 123}, "destination"),
        ({"depart_date": "16.01.2027"}, "depart_date"),
        ({"depart_date": "2027-01-16T10:00:00"}, "depart_date"),
        ({"depart_date": "2027-02-30"}, "depart_date"),
        ({"return_date": "2027-01-16"}, "return_date"),
        ({"return_date": "2027-01-15"}, "return_date"),
        ({"cabin": "first"}, "cabin"),
        ({"cabin": "ECONOMY"}, "cabin"),
        ({"adults": 0}, "adults"),
        ({"adults": 10}, "adults"),
        ({"adults": True}, "adults"),
        ({"adults": "1"}, "adults"),
        ({"adults": 1.0}, "adults"),
        ({"children": -1}, "children"),
        ({"infants": 10}, "infants"),
    ],
)
def test_an_invalid_search_is_refused_with_field_names_only(
    approved: None,
    client: TestClient,
    db: FakeDatabase,
    provider: Provider,
    change: dict[str, Any],
    field: str,
) -> None:
    response = post(client, db, **change)
    assert response.status_code == 422
    assert error(response)["code"] == "validation_error"
    assert error(response)["fields"] == [f"body.{field}"]
    assert "evil.example" not in response.text
    assert provider.bodies == []


@pytest.mark.parametrize("missing", sorted(BODY))
def test_every_field_is_required(
    approved: None, client: TestClient, db: FakeDatabase, missing: str
) -> None:
    body = {k: v for k, v in BODY.items() if k != missing}
    response = client.post(URL, json=body, headers=auth(db))
    assert response.status_code == 422
    assert error(response)["fields"] == [f"body.{missing}"]


@pytest.mark.parametrize(
    "change",
    [
        {"depart_date": "2026-12-18"},  # yesterday in Zurich
        {"depart_date": "2027-12-19"},  # today + 365: same DDMM as today, refused
        {"return_date": "2027-12-19"},
    ],
)
def test_a_search_outside_the_link_window_gets_no_link_and_sends_nothing(
    approved: None,
    client: TestClient,
    db: FakeDatabase,
    provider: Provider,
    change: dict[str, Any],
) -> None:
    response = post(client, db, **change)
    assert (response.status_code, response.json()) == (200, {"url": None})
    assert provider.bodies == []


# --- off, not configured or not approved: 503, nothing sent ----------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"flights_enabled": None},
        {
            "partner_links_miniapp_enabled": None,
            "travelpayouts_miniapp_trs": None,
            "travelpayouts_miniapp_marker": None,
        },
        {"miniapp_url": None},
    ],
)
def test_a_switch_or_setting_off_answers_503_even_with_a_registry(
    approved: None,
    users: UsersService,
    db: FakeDatabase,
    links: PartnerLinks,
    provider: Provider,
    budget: FakeLinksBudget,
    change: dict[str, Any],
) -> None:
    with TestClient(build(settings_with(**change), users, partner_links=links)) as client:
        assert_off(post(client, db))
    assert provider.bodies == [] and budget.calls == []


class NoDatabase:
    """A probe that is not ``Database``: ``create_app`` builds no registry over it."""

    async def ping(self, timeout: float) -> None:
        return None


def test_no_registry_answers_503(approved: None, users: UsersService, db: FakeDatabase) -> None:
    app = create_app(settings_with(), NoDatabase(), users=users, clock=lambda: NOW)
    with TestClient(app) as client:
        assert client.app.state.partner_links is None  # type: ignore[attr-defined]
        assert_off(post(client, db))


def test_the_bot_project_is_never_a_fallback(
    approved: None, users: UsersService, db: FakeDatabase, provider: Provider
) -> None:
    bot_only = registry(provider, FakeLinksBudget(), sources=(BOT,))
    with TestClient(build(settings_with(), users, partner_links=bot_only)) as client:
        assert_off(post(client, db))
    assert provider.bodies == []


def test_a_partner_host_outside_the_real_lists_answers_503_and_send_nothing(
    client: TestClient, db: FakeDatabase, provider: Provider, budget: FakeLinksBudget
) -> None:
    """No monkeypatch: the test partner host is on none of the code's own lists."""
    assert links_service.MINIAPP_SOURCE_HOSTS == SOURCES
    assert_off(post(client, db))
    assert provider.bodies == [] and budget.calls == []


@pytest.mark.parametrize("problem", ["two_source_hosts", "partner_not_out_target", "no_partner"])
def test_an_unapproved_host_list_answers_503_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
    users: UsersService,
    db: FakeDatabase,
    provider: Provider,
    problem: str,
) -> None:
    monkeypatch.setattr(links_service, "MINIAPP_SOURCE_HOSTS", SOURCES)
    check = partial(targets.is_allowed_target, allowed_hosts=_out_hosts())
    links = registry(provider, FakeLinksBudget(), sources=(MINIAPP,))
    if problem == "two_source_hosts":
        monkeypatch.setattr(links_service, "MINIAPP_SOURCE_HOSTS", SOURCES | {"www.aviasales.ch"})
        monkeypatch.setattr(links_router, "is_allowed_target", check)
    elif problem == "no_partner":
        monkeypatch.setattr(links_router, "is_allowed_target", check)
        links._services[MINIAPP]._cache._partner_hosts = frozenset()
    # partner_not_out_target: /out keeps its own list (www.sbb.ch only).
    with TestClient(build(settings_with(), users, partner_links=links)) as client:
        assert_off(post(client, db))
    assert provider.bodies == []


def test_by_default_nothing_is_built_and_the_endpoint_answers_503(
    users: UsersService, db: FakeDatabase
) -> None:
    settings = load_settings(_env_file=None, app_env="test", **FAKE_SECRETS)
    assert settings.partner_links_on("miniapp") is False
    assert settings.partner_links_on("bot") is False
    with TestClient(build(settings, users)) as client:
        assert client.app.state.partner_links is None  # type: ignore[attr-defined]
        assert_off(post(client, db))


def test_create_app_builds_the_mini_app_project_only_and_closes_it(
    users: UsersService,
) -> None:
    settings = settings_with(
        partner_links_bot_enabled=True,
        travelpayouts_bot_trs=TRS[BOT],
        travelpayouts_bot_marker=MARKER[BOT],
    )
    app = create_app(settings, users=users, clock=lambda: NOW)  # an engine, never connected
    assert isinstance(app.state.database, Database)
    links = app.state.partner_links
    assert isinstance(links, PartnerLinks)
    assert links.is_on(MINIAPP) and not links.is_on(BOT)
    client = links._services[MINIAPP]._client
    assert client.marker == int(MARKER[MINIAPP]) and client.trs == TRS[MINIAPP]
    with TestClient(app):
        assert not client.is_closed
    assert client.is_closed


# --- failures: no link, no error detail, nothing retried ----------------------------------


def _raise(error: type[Exception]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error("fake failure", request=request)  # type: ignore[call-arg]

    return handler


@pytest.mark.parametrize(
    "failure",
    ["400", "403", "500", "invalid_json", "timeout", "connect", "link_failed", "other_host"],
)
def test_a_provider_failure_gives_no_link_and_one_post_only(
    approved: None,
    users: UsersService,
    db: FakeDatabase,
    budget: FakeLinksBudget,
    failure: str,
) -> None:
    provider = Provider()
    handler: Any = provider
    if failure.isdigit():
        provider.status = int(failure)
    elif failure == "invalid_json":

        def handler(request: httpx.Request) -> httpx.Response:
            provider.bodies.append({})
            return httpx.Response(200, content=b"{not json")

    elif failure in ("timeout", "connect"):
        raising = _raise(httpx.ReadTimeout if failure == "timeout" else httpx.ConnectError)

        def handler(request: httpx.Request) -> httpx.Response:
            provider.bodies.append({})
            return raising(request)  # type: ignore[no-any-return]

    elif failure == "link_failed":
        provider.failed = True
    else:
        provider.partner_host = "evil.example"
    links = registry(provider, budget, sources=(MINIAPP,))
    links._services[MINIAPP]._client._http._transport = httpx.MockTransport(handler)
    with TestClient(build(settings_with(), users, partner_links=links)) as client:
        response = post(client, db)
        assert (response.status_code, response.json()) == (200, {"url": None})
        assert response.headers["cache-control"] == "no-store"
        # A failure is never cached: the next search sends again (one POST each, no retry),
        # unless it would only fail the same way (``links_cooldown``).
        post(client, db)
    quiet = failure in ("403", "500", "timeout", "connect")
    assert len(provider.bodies) == (1 if quiet else 2)
    assert "evil.example" not in response.text


def test_a_429_pauses_the_marker_and_the_next_search_sends_nothing(
    approved: None, users: UsersService, db: FakeDatabase
) -> None:
    provider = Provider()
    provider.status = 429
    budget = FakeLinksBudget()
    links = registry(provider, budget, sources=(MINIAPP,))
    with TestClient(build(settings_with(), users, partner_links=links)) as client:
        first = post(client, db)
        second = post(client, db)
    assert first.json() == second.json() == {"url": None}
    assert first.status_code == second.status_code == 200
    assert len(provider.bodies) == 1
    assert [marker for marker, _ in budget.pauses] == [int(MARKER[MINIAPP])]


def test_a_refused_budget_sends_nothing(
    approved: None, users: UsersService, db: FakeDatabase, provider: Provider
) -> None:
    links = registry(provider, FakeLinksBudget(error=RuntimeError("db down")), sources=(MINIAPP,))
    with TestClient(build(settings_with(), users, partner_links=links)) as client:
        assert post(client, db).json() == {"url": None}
    assert provider.bodies == []


# --- cache and single-flight ------------------------------------------------------------


def test_the_same_search_is_answered_from_the_cache(
    approved: None,
    client: TestClient,
    db: FakeDatabase,
    provider: Provider,
    budget: FakeLinksBudget,
) -> None:
    first = signed_target(post(client, db).json()["url"])
    for _ in range(3):
        assert signed_target(post(client, db).json()["url"]) == first
    assert len(provider.bodies) == 1 and len(budget.calls) == 1
    # Another search is another link: one more POST.
    post(client, db, adults=2)
    assert len(provider.bodies) == 2


def test_identical_concurrent_searches_send_one_post(
    approved: None,
    users: UsersService,
    db: FakeDatabase,
    links: PartnerLinks,
    provider: Provider,
    budget: FakeLinksBudget,
) -> None:
    app = build(settings_with(), users, partner_links=links)

    async def main() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
            return await asyncio.gather(
                *(http.post(URL, json=BODY, headers=auth(db)) for _ in range(6))
            )

    answers = asyncio.run(main())
    targets_seen = {signed_target(answer.json()["url"]) for answer in answers}
    assert len(targets_seen) == 1
    assert len(provider.bodies) == 1 and len(budget.calls) == 1


# --- no secret in answers or logs ---------------------------------------------------------


def test_no_secret_reaches_an_answer_or_the_log(
    approved: None,
    caplog: pytest.LogCaptureFixture,
    users: UsersService,
    db: FakeDatabase,
) -> None:
    provider = Provider()
    links = registry(provider, FakeLinksBudget(), sources=(MINIAPP,))
    texts: list[str] = []
    session = auth(db)["Authorization"].removeprefix("Bearer ")
    with caplog.at_level(logging.DEBUG):
        with TestClient(build(settings_with(), users, partner_links=links)) as client:
            ok = post(client, db)
            texts.append(ok.text)
            provider.status = 500
            texts.append(post(client, db, adults=3).text)
            texts.append(post(client, db, marker=MARKER[MINIAPP]).text)
            texts.append(client.post(URL, json=BODY).text)
    link = ok.json()["url"]
    target = signed_target(link)
    encoded_target = link.split("?u=", 1)[1].split("&", 1)[0]
    for text in texts:
        for secret in (TOKEN, str(TRS[MINIAPP]), session, SOURCE_URL, "telegram_miniapp"):
            assert secret not in text
    # The marker is never a field of its own: at most inside the partner link the Links
    # API made (an affiliate link carries its attribution), signed into ``u``.
    assert MARKER[MINIAPP] in target
    assert MARKER[MINIAPP] not in texts[0].replace(encoded_target, "")
    for secret in (TOKEN, str(TRS[MINIAPP]), MARKER[MINIAPP], session, target, SOURCE_URL):
        assert secret not in caplog.text
    assert "ZRH1601PAR" not in caplog.text
