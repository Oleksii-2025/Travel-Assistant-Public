"""Two Partner Links projects: Telegram bot and Mini App.

Each traffic source is its own Travelpayouts project with its own ``trs``, marker, cache,
``sub_id`` and request budget (counted per marker); ``PartnerLinks`` is the application's
one entry point and takes the source only as a ``TrafficSource`` member named by server
code. No network and no database: the provider is an ``httpx.MockTransport`` and the
budget is the in-test ``FakeLinksBudget`` (per marker, one process — not evidence of a
limit shared by several processes; that is ``PostgresLinksBudget``'s own test). Hosts,
``trs``, markers and the token are test values. Partner Links stays off in production and
is not wired into the application: these tests do not connect anything.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import re
from collections.abc import Coroutine
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import PARTNER_LINKS_PROJECTS, ConfigurationError, load_settings
from app.core.errors import ProviderRateLimited
from app.db.session import Database
from app.modules.flights import links_service
from app.modules.flights.links_budget import EXHAUSTED, PAUSED
from app.modules.flights.links_client import CreatedLink, LinksRateLimited, PartnerLinksClient
from app.modules.flights.links_service import PartnerLinks, PartnerLinksService
from app.modules.flights.partner_links import (
    CONFIG_PROJECT,
    SUB_ID_OF,
    SUB_IDS,
    PartnerLinkCache,
    PartnerLinkError,
    TrafficSource,
    checked_source,
    sub_id_for,
)
from app.modules.flights.search_url import SearchRequest
from tests.fakes import FAKE_SECRETS
from tests.test_flights_links_service import Clock, FakeLinksBudget

TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
BOT = TrafficSource.TELEGRAM_BOT
MINIAPP = TrafficSource.TELEGRAM_MINIAPP
WEBSITE = TrafficSource.WEBSITE
# Test values only: every project has its own trs and marker.
TRS = {BOT: 4242, MINIAPP: 4343, WEBSITE: 4444}
MARKER = {BOT: "777001", MINIAPP: "777002", WEBSITE: "777003"}
SOURCE_HOST = "www.aviasales.com"  # test value only; not an approved host
PARTNER_HOST = "partner.example"  # test value only
SOURCES = frozenset({SOURCE_HOST})
PARTNERS = frozenset({PARTNER_HOST})
TODAY = date(2026, 12, 19)
ROUTE = SearchRequest("ZRH", "PAR", date(2027, 1, 16))
ROUTE_URL = f"https://{SOURCE_HOST}/search/ZRH1601PAR1"
# SubID characters: Latin letters, digits and "_", up to 4096.
S6_SUB_ID = re.compile(r"[A-Za-z0-9_]{1,4096}")
APP_DIR = Path(__file__).resolve().parents[1] / "app"


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def partner_for(url: str, marker: int) -> str:
    return f"https://{PARTNER_HOST}/click?m={marker}&u={url.rsplit('/', 1)[1]}"


class Provider:
    """MockTransport handler: answers every link with a partner URL that carries the
    marker it was sent; records every request body (as JSON) and header set."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.headers: list[httpx.Headers] = []
        self.status = 200
        self.failed = False
        self.partner_host = PARTNER_HOST

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        self.headers.append(request.headers)
        if self.status != 200:
            return httpx.Response(self.status, json={})
        links = [
            {
                "url": link["url"],
                "code": "failed" if self.failed else "success",
                "partner_url": ""
                if self.failed
                else partner_for(link["url"], body["marker"]).replace(
                    PARTNER_HOST, self.partner_host
                ),
            }
            for link in body["links"]
        ]
        return httpx.Response(200, json={"result": {"links": links}, "code": "success"})

    def by_marker(self) -> dict[int, int]:
        counts: dict[int, int] = {}
        for body in self.bodies:
            counts[body["marker"]] = counts.get(body["marker"], 0) + 1
        return counts


def service_for(
    source: TrafficSource, provider: Provider, budget: FakeLinksBudget
) -> PartnerLinksService:
    client = PartnerLinksClient(
        SecretStr(TOKEN),
        trs=TRS[source],
        marker=MARKER[source],
        source_hosts=SOURCES,
        partner_hosts=PARTNERS,
        transport=httpx.MockTransport(provider),
    )
    cache = PartnerLinkCache(source_hosts=SOURCES, partner_hosts=PARTNERS, clock=Clock())
    return PartnerLinksService(client, budget, cache)


def registry(
    provider: Provider,
    budget: FakeLinksBudget | None = None,
    sources: tuple[TrafficSource, ...] = (BOT, MINIAPP),
) -> PartnerLinks:
    shared = budget or FakeLinksBudget()
    return PartnerLinks({source: service_for(source, provider, shared) for source in sources})


@pytest.fixture
def approved_source_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretends one source host is approved, for ``search_link`` only (test value)."""
    monkeypatch.setattr(links_service, "SOURCE_HOSTS", SOURCES)
    monkeypatch.setattr(links_service, "MINIAPP_SOURCE_HOSTS", SOURCES)


# --- 1. traffic sources, sub_id and configuration names -----------------------------------


def test_each_source_has_its_own_project_and_sub_id() -> None:
    assert set(TrafficSource) == {BOT, MINIAPP, WEBSITE}
    assert dict(SUB_ID_OF) == {
        BOT: "telegram_bot",
        MINIAPP: "telegram_miniapp",
        WEBSITE: "travel_assistant_web",
    }
    assert dict(CONFIG_PROJECT) == {BOT: "bot", MINIAPP: "miniapp", WEBSITE: "web"}
    assert sorted(CONFIG_PROJECT.values()) == sorted(PARTNER_LINKS_PROJECTS)
    assert SUB_IDS == frozenset(SUB_ID_OF.values())
    assert len(set(SUB_ID_OF.values())) == len(SUB_ID_OF)


def test_every_sub_id_has_the_documented_form_and_no_personal_data() -> None:
    for label in SUB_IDS:
        assert S6_SUB_ID.fullmatch(label)
        assert not any(char.isdigit() for char in label)  # no id of any kind


@pytest.mark.parametrize(
    "spoofed",
    ["telegram_bot", "telegram_miniapp", "TELEGRAM_BOT", "bot", "miniapp", "", None, 1, b"x"],
)
def test_text_is_never_taken_as_a_source(spoofed: object) -> None:
    """A client's value (even one equal to a member's text) is refused, never converted."""
    with pytest.raises(PartnerLinkError, match="unknown_source"):
        checked_source(spoofed)
    with pytest.raises(PartnerLinkError, match="unknown_source"):
        sub_id_for(spoofed)


# --- 2. one implementation, separate projects ---------------------------------------------


def test_each_source_sends_its_own_trs_marker_and_sub_id() -> None:
    provider = Provider()

    async def main() -> None:
        async with registry(provider) as links:
            bot = await links.get_links(BOT, [ROUTE_URL])
            miniapp = await links.get_links(MINIAPP, [ROUTE_URL])
            assert bot == (CreatedLink(ROUTE_URL, partner_for(ROUTE_URL, 777001)),)
            assert miniapp == (CreatedLink(ROUTE_URL, partner_for(ROUTE_URL, 777002)),)

    run(main())
    assert [(b["trs"], b["marker"], b["links"][0]["sub_id"]) for b in provider.bodies] == [
        (4242, 777001, "telegram_bot"),
        (4343, 777002, "telegram_miniapp"),
    ]
    assert all(body["shorten"] is False for body in provider.bodies)


def test_the_caches_are_separate_per_project() -> None:
    """The same URL is created once per project (never one project's link for the other)
    and then answered from that project's own cache."""
    provider = Provider()

    async def main() -> None:
        async with registry(provider) as links:
            for _ in range(3):
                for source in (BOT, MINIAPP):
                    (outcome,) = await links.get_links(source, [ROUTE_URL])
                    marker = int(MARKER[source])
                    assert outcome == CreatedLink(ROUTE_URL, partner_for(ROUTE_URL, marker))

    run(main())
    assert provider.by_marker() == {777001: 1, 777002: 1}


def test_concurrent_identical_requests_are_single_flight_per_project() -> None:
    provider = Provider()

    async def main() -> None:
        async with registry(provider) as links:
            calls = [links.get_links(source, [ROUTE_URL]) for source in (BOT, MINIAPP) * 5]
            results = await asyncio.gather(*calls)
        assert {r[0].partner_url for r in results} == {
            partner_for(ROUTE_URL, 777001),
            partner_for(ROUTE_URL, 777002),
        }

    run(main())
    assert provider.by_marker() == {777001: 1, 777002: 1}


def test_the_budgets_are_independent_per_marker() -> None:
    """The bot's window is full: the bot gets nothing and sends nothing, the Mini App's
    own marker still has room."""
    provider = Provider()
    budget = FakeLinksBudget()
    budget.log[777001] = [budget.now] * 80

    async def main() -> None:
        async with registry(provider, budget) as links:
            with pytest.raises(ProviderRateLimited) as caught:
                await links.get_links(BOT, [ROUTE_URL])
            assert caught.value.reason == EXHAUSTED
            assert (await links.get_links(MINIAPP, [ROUTE_URL]))[0].partner_url

    run(main())
    assert budget.calls == [777001, 777002]
    assert provider.by_marker() == {777002: 1}


def test_a_429_pauses_only_its_own_marker() -> None:
    provider = Provider()
    provider.status = 429
    budget = FakeLinksBudget()

    async def main() -> None:
        async with registry(provider, budget) as links:
            with pytest.raises(LinksRateLimited):
                await links.get_links(MINIAPP, [ROUTE_URL])
            assert budget.pauses == [(777002, None)]
            with pytest.raises(ProviderRateLimited) as caught:  # the pause, no POST
                await links.get_links(MINIAPP, [ROUTE_URL])
            assert caught.value.reason == PAUSED
            provider.status = 200
            assert (await links.get_links(BOT, [ROUTE_URL]))[0].partner_url

    run(main())
    assert provider.by_marker() == {777002: 1, 777001: 1}


# --- 3. no fallback: a project that is off, an unknown source -----------------------------


@pytest.mark.parametrize("on", [BOT, MINIAPP])
def test_a_project_that_is_off_gets_nothing_and_never_uses_the_other(on: TrafficSource) -> None:
    provider = Provider()
    off = MINIAPP if on is BOT else BOT

    async def main() -> None:
        async with registry(provider, sources=(on,)) as links:
            assert links.is_on(on) and not links.is_on(off)
            with pytest.raises(PartnerLinkError, match="project_off"):
                await links.get_links(off, [ROUTE_URL])

    run(main())
    assert provider.bodies == []


@pytest.mark.parametrize("spoofed", ["telegram_bot", "telegram_miniapp", "miniapp", None])
def test_an_unknown_or_spoofed_source_sends_nothing(spoofed: object) -> None:
    provider = Provider()

    async def main() -> None:
        async with registry(provider) as links:
            with pytest.raises(PartnerLinkError, match="unknown_source"):
                await links.get_links(spoofed, [ROUTE_URL])  # type: ignore[arg-type]
            with pytest.raises(PartnerLinkError, match="unknown_source"):
                await links.search_link(spoofed, ROUTE, today=TODAY)  # type: ignore[arg-type]
            with pytest.raises(PartnerLinkError, match="unknown_source"):
                links.is_on(spoofed)  # type: ignore[arg-type]

    run(main())
    assert provider.bodies == []


def test_the_registry_refuses_shared_projects_and_foreign_objects() -> None:
    provider = Provider()
    budget = FakeLinksBudget()

    async def main() -> None:
        bot = service_for(BOT, provider, budget)
        same_marker = PartnerLinksService(
            PartnerLinksClient(SecretStr(TOKEN), trs=TRS[MINIAPP], marker=MARKER[BOT]), budget
        )
        same_trs = PartnerLinksService(
            PartnerLinksClient(SecretStr(TOKEN), trs=TRS[BOT], marker=MARKER[MINIAPP]), budget
        )
        try:
            both = PartnerLinks({BOT: bot, MINIAPP: same_marker})  # one account: fine
            assert both.is_on(BOT) and both.is_on(MINIAPP)
            with pytest.raises(ConfigurationError, match="share one trs"):
                PartnerLinks({BOT: bot, MINIAPP: same_trs})
            with pytest.raises(ConfigurationError, match="share one"):
                PartnerLinks({BOT: bot, MINIAPP: bot})
            with pytest.raises(PartnerLinkError, match="unknown_source"):
                PartnerLinks({"telegram_bot": bot})  # type: ignore[dict-item]
            with pytest.raises(TypeError):
                PartnerLinks({BOT: object()})  # type: ignore[dict-item]
        finally:
            for service in (bot, same_marker, same_trs):
                await service.aclose()

    run(main())
    assert provider.bodies == []


# --- 4. search_link: the button is shown only for a verified full link ---------------------


@pytest.mark.usefixtures("approved_source_host")
@pytest.mark.parametrize("source", [BOT, MINIAPP])
def test_search_link_returns_the_full_link_of_the_sources_project(source: TrafficSource) -> None:
    provider = Provider()

    async def main() -> str | None:
        async with registry(provider) as links:
            return await links.search_link(source, ROUTE, today=TODAY)

    marker = int(MARKER[source])
    assert run(main()) == partner_for(ROUTE_URL, marker)
    (body,) = provider.bodies
    assert body["marker"] == marker and body["trs"] == TRS[source]
    assert body["links"] == [{"url": ROUTE_URL, "sub_id": SUB_ID_OF[source]}]


def test_search_link_without_an_approved_source_host_is_none() -> None:
    """The bot's project: no source host is approved, so nothing is sent."""
    provider = Provider()

    async def main() -> str | None:
        async with registry(provider) as links:
            return await links.search_link(BOT, ROUTE, today=TODAY)

    assert run(main()) is None
    assert provider.bodies == []


@pytest.mark.usefixtures("approved_source_host")
@pytest.mark.parametrize(
    "request_",
    [
        SearchRequest("ZRH", "ZRH", date(2027, 1, 16)),  # same place
        SearchRequest("ZRH", "PAR", date(2026, 12, 18)),  # in the past
        SearchRequest("ZRH", "PAR", date(2028, 1, 16)),  # beyond the window
        SearchRequest("ZRH", "PAR", date(2027, 1, 16), date(2027, 1, 10)),  # return first
        SearchRequest("zrh", "PAR", date(2027, 1, 16)),  # not a code
        SearchRequest("ZRH", "PAR", date(2027, 1, 16), adults=0),
        SearchRequest("ZRH", "PAR", date(2027, 1, 16), adults=10),
    ],
)
def test_search_link_for_an_invalid_search_is_none_and_sends_nothing(
    request_: SearchRequest,
) -> None:
    provider = Provider()

    async def main() -> str | None:
        async with registry(provider) as links:
            return await links.search_link(MINIAPP, request_, today=TODAY)

    assert run(main()) is None
    assert provider.bodies == []


@pytest.mark.usefixtures("approved_source_host")
def test_search_link_for_a_project_that_is_off_is_none() -> None:
    provider = Provider()

    async def main() -> str | None:
        async with registry(provider, sources=(BOT,)) as links:
            return await links.search_link(MINIAPP, ROUTE, today=TODAY)

    assert run(main()) is None
    assert provider.bodies == []


@pytest.mark.usefixtures("approved_source_host")
@pytest.mark.parametrize("failure", ["http_500", "http_429", "http_401", "failed", "bad_host"])
def test_search_link_after_a_provider_failure_is_none(failure: str) -> None:
    provider = Provider()
    if failure.startswith("http_"):
        provider.status = int(failure[5:])
    elif failure == "failed":
        provider.failed = True
    else:
        provider.partner_host = "evil.example"  # not an approved partner host
    budget = FakeLinksBudget()

    async def main() -> str | None:
        async with registry(provider, budget) as links:
            return await links.search_link(MINIAPP, ROUTE, today=TODAY)

    assert run(main()) is None
    assert len(provider.bodies) == 1  # one attempt, never retried
    assert budget.pauses == ([(777002, None)] if failure == "http_429" else [])


@pytest.mark.usefixtures("approved_source_host")
def test_search_link_with_a_refusing_budget_is_none_and_sends_nothing() -> None:
    provider = Provider()
    budget = FakeLinksBudget(error=RuntimeError("database down"))

    async def main() -> str | None:
        async with registry(provider, budget) as links:
            return await links.search_link(BOT, ROUTE, today=TODAY)

    assert run(main()) is None
    assert provider.bodies == []


@pytest.mark.usefixtures("approved_source_host")
def test_search_link_logs_reason_codes_only(caplog: pytest.LogCaptureFixture) -> None:
    provider = Provider()
    provider.status = 500
    caplog.set_level(logging.DEBUG)

    async def main() -> None:
        async with registry(provider) as links:
            await links.search_link(MINIAPP, ROUTE, today=TODAY)
            await links.search_link(BOT, SearchRequest("ZRH", "ZRH", TODAY), today=TODAY)
            assert repr(links) == "PartnerLinks()"

    run(main())
    text = caplog.text
    for value in (TOKEN, "777001", "777002", "4242", "4343", "ZRH1601PAR1", SOURCE_HOST):
        assert value not in text
    assert "telegram_" not in text


# --- 5. the factory: settings of each project, no fallback ---------------------------------


def _settings(**values: Any) -> Any:
    base: dict[str, Any] = {
        "partner_links_bot_enabled": True,
        "partner_links_miniapp_enabled": True,
        "travelpayouts_api_token": TOKEN,
        "travelpayouts_bot_trs": TRS[BOT],
        "travelpayouts_bot_marker": MARKER[BOT],
        "travelpayouts_miniapp_trs": TRS[MINIAPP],
        "travelpayouts_miniapp_marker": MARKER[MINIAPP],
        "travelpayouts_marker": "777009",  # the Data API / /out marker: never used here
        "database_url": FAKE_SECRETS["database_url"],
    }
    base.update(values)
    return load_settings(_env_file=None, **{k: v for k, v in base.items() if v is not None})


@pytest.fixture
def database() -> Any:
    """An engine that is never used: creating it opens no connection."""
    db = Database.from_settings(_settings())
    try:
        yield db
    finally:
        db.dispose()


@pytest.mark.parametrize(
    ("switches", "built"),
    [
        ({}, {BOT, MINIAPP}),
        ({"partner_links_bot_enabled": None}, {MINIAPP}),
        ({"partner_links_miniapp_enabled": None}, {BOT}),
        ({"partner_links_bot_enabled": None, "partner_links_miniapp_enabled": None}, set()),
    ],
)
def test_the_factory_builds_one_service_per_project_that_is_on(
    database: Database, switches: dict[str, Any], built: set[TrafficSource]
) -> None:
    requests: list[httpx.Request] = []
    transport = httpx.MockTransport(lambda r: requests.append(r) or httpx.Response(500))

    async def main() -> None:
        links = PartnerLinks.from_settings(_settings(**switches), database, transport=transport)
        async with links:
            assert {source for source in TrafficSource if links.is_on(source)} == built
            for source in built:
                client = links._services[source]._client
                assert (client.trs, client.marker) == (TRS[source], int(MARKER[source]))
                assert client.marker != 777009
            caches = [id(links._services[source]._cache) for source in built]
            assert len(set(caches)) == len(caches)

    run(main())
    assert requests == []  # building sends nothing


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        ({"travelpayouts_miniapp_trs": str(TRS[BOT])}, "must differ"),  # as loaded: text
        ({"travelpayouts_bot_marker": None}, "TRAVELPAYOUTS_BOT_MARKER"),
        ({"travelpayouts_miniapp_trs": None}, "TRAVELPAYOUTS_MINIAPP_TRS"),
        ({"partner_links_enabled": True}, "PARTNER_LINKS_ENABLED is no longer read"),
        ({"travelpayouts_trs": "4242"}, "TRAVELPAYOUTS_TRS is no longer read"),
    ],
)
def test_the_factory_refuses_an_unsafe_configuration_before_building(
    database: Database, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], fragment: str
) -> None:
    built: list[str] = []
    monkeypatch.setattr(
        PartnerLinksService, "from_settings", classmethod(lambda *a, **k: built.append("x"))
    )
    unchecked = _settings().model_copy(update=change)  # as if made without validation
    with pytest.raises(ConfigurationError, match=fragment) as caught:
        PartnerLinks.from_settings(unchecked, database)
    assert built == []
    for value in (TOKEN, "777001", "777002", "4242", "4343"):
        assert value not in str(caught.value)


@pytest.mark.parametrize("source", [BOT, MINIAPP])
def test_the_service_factory_reads_only_its_own_project(
    database: Database, source: TrafficSource
) -> None:
    other = MINIAPP if source is BOT else BOT
    other_project = CONFIG_PROJECT[other]
    broken_other = {
        f"travelpayouts_{other_project}_trs": None,
        f"travelpayouts_{other_project}_marker": None,
        f"partner_links_{other_project}_enabled": None,
    }

    async def main() -> None:
        service = PartnerLinksService.from_settings(
            _settings(**broken_other), database, source=source
        )
        assert service is not None
        async with service:
            assert service._client.marker == int(MARKER[source])
        assert (
            PartnerLinksService.from_settings(_settings(**broken_other), database, source=other)
            is None
        )

    run(main())


@pytest.mark.parametrize("spoofed", ["telegram_bot", "miniapp", None])
def test_the_factories_refuse_text_as_a_source(database: Database, spoofed: object) -> None:
    with pytest.raises(PartnerLinkError, match="unknown_source"):
        PartnerLinksService.from_settings(_settings(), database, source=spoofed)  # type: ignore[arg-type]
    with pytest.raises(PartnerLinkError, match="unknown_source"):
        PartnerLinksClient.from_settings(_settings(), source=spoofed)  # type: ignore[arg-type]


def test_no_secret_in_errors_reprs_or_headers(database: Database) -> None:
    provider = Provider()

    async def main() -> None:
        links = PartnerLinks.from_settings(
            _settings(), database, transport=httpx.MockTransport(provider)
        )
        async with links:
            for source in (BOT, MINIAPP):
                service = links._services[source]
                assert TOKEN not in repr(service) and TOKEN not in repr(service._client)
            assert repr(links) == "PartnerLinks()"

    run(main())


def test_the_website_project_sends_only_the_approved_search_page(database: Database) -> None:
    """The website's and the Mini App's own lists (project decision); the bot's stay
    empty."""
    values = {
        "partner_links_bot_enabled": None,
        "partner_links_web_enabled": True,
        "travelpayouts_web_trs": TRS[WEBSITE],
        "travelpayouts_web_marker": MARKER[WEBSITE],
    }

    async def main() -> None:
        async with PartnerLinks.from_settings(_settings(**values), database) as links:
            assert links.is_on(WEBSITE) and links.is_on(MINIAPP) and not links.is_on(BOT)
            for source, hosts, partners in (
                (WEBSITE, SOURCES, frozenset({"tp.media"})),
                (MINIAPP, SOURCES, frozenset({"tp.media"})),
            ):
                service = links._services[source]
                assert service._client._source_hosts == hosts
                assert service._cache._source_hosts == hosts
                assert service._client._partner_hosts == partners
                assert links.partner_hosts(source) == partners
            assert links_service.source_hosts(BOT) == frozenset()
            assert links_service.accepted_partner_hosts(BOT) == frozenset()
            client = links._services[WEBSITE]._client
            assert (client.trs, client.marker) == (4444, 777003)

    run(main())


# --- 6. architecture: the source is always named by server code ----------------------------


def _app_trees() -> dict[str, ast.Module]:
    return {
        ".".join(path.relative_to(APP_DIR.parent).with_suffix("").parts): ast.parse(
            path.read_text(encoding="utf-8")
        )
        for path in sorted(APP_DIR.rglob("*.py"))
    }


def _scoped_calls(tree: ast.Module) -> list[tuple[ast.Call, tuple[str, ...]]]:
    found: list[tuple[ast.Call, tuple[str, ...]]] = []

    def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = (*scope, node.name)
        if isinstance(node, ast.Call):
            found.append((node, scope))
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, ())
    return found


SERVICE_MODULE = "app.modules.flights.links_service"


def test_no_application_code_turns_text_into_a_source() -> None:
    """``TrafficSource(value)`` would let a client's text choose a project: nowhere."""
    found = [
        f"{module}:{call.lineno}"
        for module, tree in _app_trees().items()
        for call, _ in _scoped_calls(tree)
        if (isinstance(call.func, ast.Name) and call.func.id == "TrafficSource")
        or (isinstance(call.func, ast.Attribute) and call.func.attr == "TrafficSource")
    ]
    assert found == []


def test_services_are_built_and_asked_only_through_the_registry() -> None:
    """In the application, ``PartnerLinksService.from_settings`` is called only by
    ``PartnerLinks.from_settings`` and ``get_links`` with a ``sub_id`` only by
    ``PartnerLinks.get_links`` — so every request carries a source and its own sub_id."""
    factory_calls: list[tuple[str, tuple[str, ...]]] = []
    get_links_calls: list[tuple[str, tuple[str, ...]]] = []
    for module, tree in _app_trees().items():
        for call, scope in _scoped_calls(tree):
            func = call.func
            if not isinstance(func, ast.Attribute):
                continue
            if (
                func.attr == "from_settings"
                and isinstance(func.value, ast.Name)
                and func.value.id == "PartnerLinksService"
            ):
                factory_calls.append((module, scope))
            if func.attr == "get_links":
                get_links_calls.append((module, scope))
    assert factory_calls == [(SERVICE_MODULE, ("PartnerLinks", "from_settings"))]
    assert sorted(set(get_links_calls)) == [
        (SERVICE_MODULE, ("PartnerLinks", "get_links")),
        (SERVICE_MODULE, ("PartnerLinks", "search_link")),
    ]
    # PartnerLinks.get_links passes the source's own sub_id, never one from its caller.
    tree = _app_trees()[SERVICE_MODULE]
    inner = [
        call
        for call, scope in _scoped_calls(tree)
        if scope == ("PartnerLinks", "get_links")
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "get_links"
    ]
    assert [ast.unparse(k.value) for c in inner for k in c.keywords] == ["sub_id_for(source)"]


def test_partner_links_stay_off_and_are_wired_for_the_mini_app_and_the_website() -> None:
    """Off by default; wired for the Mini App and the website
    only: outside the flights modules ``app.main`` alone names the registry or the sources,
    and only these two; the bot never does."""
    settings = load_settings(_env_file=None)
    assert settings.partner_links_errors() == []
    for project in PARTNER_LINKS_PROJECTS:
        assert settings.partner_links_on(project) is False
    trees = _app_trees()
    users = sorted(
        module
        for module, tree in trees.items()
        if module.startswith("app.")
        and not module.startswith("app.modules.flights.")
        and any(
            isinstance(node, ast.Name) and node.id in ("PartnerLinks", "TrafficSource")
            for node in ast.walk(tree)
        )
    )
    assert users == ["app.main"]
    members = {
        ast.unparse(node)
        for node in ast.walk(trees["app.main"])
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "TrafficSource"
    }
    assert members == {"TrafficSource.TELEGRAM_MINIAPP", "TrafficSource.WEBSITE"}
    calls = [
        node
        for node in ast.walk(trees["app.main"])
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "from_settings"
        and ast.unparse(node.func.value) == "PartnerLinks"
    ]
    assert len(calls) == 1
    assert [ast.unparse(k.value) for k in calls[0].keywords if k.arg == "sources"] == [
        "(TrafficSource.TELEGRAM_MINIAPP, TrafficSource.WEBSITE)"
    ]
    # The server alone chooses the source: ``/partner-link`` names the Mini App's constant,
    # ``/search-link`` one of the two constants by the kind of session (a guest is the
    # website); ``links.search_link`` is called in one place with the source it was given.
    router = trees["app.modules.flights.links_router"]
    assert "TELEGRAM_BOT" not in ast.unparse(router)
    searches = [
        node
        for node in ast.walk(router)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "search_link"
    ]
    assert [ast.unparse(node.args[0]) for node in searches] == ["source"]
    assert "SOURCE: Final = TrafficSource.TELEGRAM_MINIAPP" in ast.unparse(router)
    assert "WEBSITE: Final = TrafficSource.WEBSITE" in ast.unparse(router)
    for module, constant in (("links_router", "SOURCE"), ("search_link_router", "source")):
        named = [
            ast.unparse(node.args[0])
            for node in ast.walk(trees[f"app.modules.flights.{module}"])
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "signed_partner_link"
        ]
        assert named == [constant], module
    choices = {
        ast.unparse(node.value)
        for node in ast.walk(trees["app.modules.flights.search_link_router"])
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "source"
    }
    assert choices == {"WEBSITE if guest else SOURCE"}
    assert not [module for module in users if module.startswith("app.bot")]


def test_the_registry_entry_points_are_typed_with_the_enum() -> None:
    signature = PartnerLinks.get_links.__annotations__
    assert signature["source"] == "TrafficSource"
    assert PartnerLinks.search_link.__annotations__["source"] == "TrafficSource"
    assert "source" in PartnerLinksService.from_settings.__annotations__
    assert "source" in PartnerLinksClient.from_settings.__annotations__
