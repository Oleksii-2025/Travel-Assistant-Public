"""Partner link checks and cache (``app.modules.flights.partner_links``).

No network, no database, no Links API: ``create`` is a local coroutine. Hosts below are
test values injected into the functions; the production lists are empty.
"""

from __future__ import annotations

import ast
import asyncio
import functools
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core.request_budget import refusal
from app.modules.flights import partner_links
from app.modules.flights.partner_links import (
    LINK_CACHE_MAX,
    LINK_CACHE_TTL,
    MAX_LINKS_PER_REQUEST,
    PARTNER_URL_HOSTS,
    REQUESTS_PER_MINUTE_PER_MARKER,
    SUB_ID_MAX_LENGTH,
    SUB_IDS,
    WEBSITE_PARTNER_URL_HOSTS,
    PartnerLinkCache,
    PartnerLinkError,
    acceptable_partner_url,
    check_link_batch,
    is_safe_label,
    is_valid_sub_id,
    links_windows,
    split_into_batches,
)
from app.modules.flights.search_url import SOURCE_HOSTS
from app.modules.outbound.targets import ALLOWED_HOSTS, is_allowed_target

APP_DIR = Path(__file__).resolve().parents[1] / "app"
SOURCE_HOST = "www.aviasales.com"  # test value only
PARTNER_HOST = "partner.example"  # test value only
SOURCES = frozenset({SOURCE_HOST})
PARTNERS = frozenset({PARTNER_HOST})
SOURCE = f"https://{SOURCE_HOST}/search/ZRH1402PAR1"
PARTNER = (
    f"https://{PARTNER_HOST}/click?p=1&u=https%3A%2F%2Fwww.aviasales.com%2Fsearch%2FZRH1402PAR1"
)


# --- lists and the /out allowlist ------------------------------------------------------


def test_only_the_website_has_an_approved_partner_host() -> None:
    assert frozenset() == PARTNER_URL_HOSTS == SOURCE_HOSTS  # the Telegram projects
    assert frozenset({"tp.media"}) == WEBSITE_PARTNER_URL_HOSTS  # project decision
    assert frozenset({"www.sbb.ch", "www.aviasales.com", "tp.media"}) == ALLOWED_HOSTS
    assert is_allowed_target("https://www.sbb.ch/en")
    # /out knows the host of the website's plain search link;
    # that approves nothing here: a partner_url on it is still refused.
    assert is_allowed_target(SOURCE)
    assert not acceptable_partner_url(SOURCE)
    assert not is_allowed_target(PARTNER)


def test_today_every_partner_url_is_refused() -> None:
    assert not acceptable_partner_url(PARTNER)
    assert not acceptable_partner_url("https://www.sbb.ch/en")  # /out's list is not used


# --- partner_url checks ----------------------------------------------------------------


def test_a_full_https_link_on_an_approved_host_is_accepted() -> None:
    assert acceptable_partner_url(PARTNER, PARTNERS)


@pytest.mark.parametrize(
    "url",
    [
        f"http://{PARTNER_HOST}/click",  # not https
        f"https://{PARTNER_HOST}:443/click",  # port
        f"https://{PARTNER_HOST}:8443/click",
        f"https://user@{PARTNER_HOST}/click",  # userinfo
        f"https://user:pw@{PARTNER_HOST}/click",
        f"https://{PARTNER_HOST}./click",  # trailing dot
        "https://PARTNER.EXAMPLE/click",  # not canonical
        f"https://sub.{PARTNER_HOST}/click",  # sub-domain
        f"https://{PARTNER_HOST}.evil.com/click",  # look-alike
        "https://evil.com/click",  # unknown host
        f"https://evil.com/?r=https://{PARTNER_HOST}/",  # open redirect attempt
        "https://127.0.0.1/click",
        f"//{PARTNER_HOST}/click",
        f"javascript://{PARTNER_HOST}/%0aalert(1)",
        f"https://{PARTNER_HOST}/a b",
        f"https://{PARTNER_HOST}/\\evil",
        "",
        None,
        42,
        "https://" + PARTNER_HOST + "/" + "a" * 2100,
    ],
)
def test_unsafe_or_unknown_partner_urls_are_refused(url: object) -> None:
    assert not acceptable_partner_url(url, PARTNERS)


@pytest.mark.parametrize("host", ["tp.st", "aviasales.tp.st", "yesim.tp.st"])
def test_short_links_are_refused_even_if_their_host_were_listed(host: str) -> None:
    assert not acceptable_partner_url(f"https://{host}/AbC123", frozenset({host}))


def test_a_host_merely_ending_in_tp_st_letters_is_not_a_short_link() -> None:
    assert acceptable_partner_url("https://atp.st/x", frozenset({"atp.st"}))


# --- sub_id: fixed allowlist (project rule; Travelpayouts sets no format) -----------------


def test_the_allowlist_is_the_minimal_fixed_set() -> None:
    """One internal label per traffic source (bot, Mini App, website)."""
    assert SUB_IDS == frozenset({"telegram_bot", "telegram_miniapp", "travel_assistant_web"})
    assert all(is_safe_label(label) for label in SUB_IDS)


@pytest.mark.parametrize("value", sorted(SUB_IDS))
def test_allowlisted_sub_ids_are_accepted(value: str) -> None:
    assert is_valid_sub_id(value)


@pytest.mark.parametrize(
    "value",
    [
        # well-formed but not on the list
        "miniapp",
        "bot",
        "telegram_web",
        "tg_miniapp-v1",
        "A",
        "a" * SUB_ID_MAX_LENGTH,
        # near misses of the label
        "Telegram_Miniapp",
        "TELEGRAM_MINIAPP",
        "telegram_miniapp2",
        "telegram-miniapp",
        "telegram_miniap",
        # user data in label shape
        "u123456789",
        "tg123456789",
        "john_doe",
        "John-Doe",
        "user_example_com",
    ],
)
def test_sub_ids_outside_the_allowlist_are_refused(value: str) -> None:
    assert is_safe_label(value)  # the format alone would have let them through
    assert not is_valid_sub_id(value)


@pytest.mark.parametrize(
    "value",
    [
        "user@example.com",
        "telegram_miniapp\n",
        "telegram_miniapp ",
        " telegram_miniapp",
        "@johndoe",
        "+41791234567",
    ],
)
def test_user_data_sub_ids_are_refused(value: str) -> None:
    assert not is_valid_sub_id(value)


def test_a_str_subclass_equal_to_a_label_is_refused() -> None:
    class Label(str):
        pass

    assert not is_valid_sub_id(Label("telegram_miniapp"))


@pytest.mark.parametrize("value", ["miniapp", "bot", "tg_miniapp-v1", "A", "a" * SUB_ID_MAX_LENGTH])
def test_safe_label_format(value: str) -> None:
    assert is_safe_label(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "a" * (SUB_ID_MAX_LENGTH + 1),
        "123456789",  # all digits: could be a Telegram user id
        "0",
        "mini app",
        "mini\tapp",
        "mini\napp",
        "mini\x00app",
        "mini\x7fapp",
        "a&b=c",
        "a?b",
        "a#b",
        "a/b",
        "a%20b",
        "a.b",
        "a'b",
        'a"b',
        "a<b>",
        "mïniapp",
        "miniapp\u200b",
        None,
        42,
        b"miniapp",
    ],
)
def test_unsafe_sub_ids_are_refused(value: object) -> None:
    assert not is_valid_sub_id(value)
    assert not is_safe_label(value)


# --- 10 links per request --------------------------------------------------------------


def urls(n: int) -> list[str]:
    return [f"https://{SOURCE_HOST}/search/ZRH{d:02d}03PAR1" for d in range(1, n + 1)]


def test_a_batch_holds_one_to_ten_approved_source_urls() -> None:
    assert MAX_LINKS_PER_REQUEST == 10
    assert len(check_link_batch(urls(1), SOURCES)) == 1
    assert len(check_link_batch(urls(10), SOURCES)) == 10


@pytest.mark.parametrize(
    ("batch", "reason"),
    [
        ([], "empty_batch"),
        (urls(11), "too_many_links"),
        ([SOURCE, SOURCE], "duplicate_links"),
        ([SOURCE, f"http://{SOURCE_HOST}/search/x"], "source_host_not_approved"),
        (["https://evil.com/search/ZRH1402PAR1"], "source_host_not_approved"),
    ],
)
def test_invalid_batches_are_refused(batch: list[str], reason: str) -> None:
    with pytest.raises(PartnerLinkError, match=reason):
        check_link_batch(batch, SOURCES)


def test_no_batch_without_an_approved_source_host() -> None:
    with pytest.raises(PartnerLinkError, match="source_host_not_approved"):
        check_link_batch([SOURCE])


def test_many_urls_are_split_into_requests_of_at_most_ten() -> None:
    batches = split_into_batches(urls(23) + urls(3), SOURCES)  # duplicates dropped
    assert [len(b) for b in batches] == [10, 10, 3]
    assert [u for b in batches for u in b] == urls(23)
    with pytest.raises(PartnerLinkError, match="empty_batch"):
        split_into_batches([], SOURCES)


# --- 100 requests per minute per marker (decision only) --------------------------------

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def test_the_links_window_is_100_per_60_seconds() -> None:
    (window,) = links_windows()
    assert REQUESTS_PER_MINUTE_PER_MARKER == window.limit == 100
    assert window.length == timedelta(seconds=60)
    assert window.reason == "links_rate_limited"


def test_room_while_below_the_limit_and_retry_after_when_full() -> None:
    windows = links_windows()
    assert refusal(NOW, windows, [None]) is None
    oldest_blocking = NOW - timedelta(seconds=45.2)
    assert refusal(NOW, windows, [oldest_blocking]) == ("links_rate_limited", 15)


@pytest.mark.parametrize("value", [0, 101, -1, True, 1.5])
def test_the_window_never_exceeds_the_provider_limit(value: object) -> None:
    with pytest.raises(ValueError):
        links_windows(value)  # type: ignore[arg-type]


def test_the_links_window_is_not_the_month_matrix_budget() -> None:
    from app.modules.flights.budget import minute_windows

    assert links_windows()[0].reason not in {w.reason for w in minute_windows(240)}


def run[**P](test: Callable[P, Coroutine[object, object, None]]) -> Callable[P, None]:
    """Run an async test with ``asyncio.run`` (the project's convention, no plugin)."""

    @functools.wraps(test)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> None:
        asyncio.run(test(*args, **kwargs))

    return wrapper


# --- cache -----------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_cache(clock: Clock | None = None, **changes: object) -> PartnerLinkCache:
    values: dict[str, object] = {
        "source_hosts": SOURCES,
        "partner_hosts": PARTNERS,
        "clock": clock or Clock(),
    }
    values.update(changes)
    return PartnerLinkCache(**values)  # type: ignore[arg-type]


class Creator:
    def __init__(self, result: object = PARTNER, *, delay: float = 0) -> None:
        self.result = result
        self.delay = delay
        self.calls = 0

    async def __call__(self) -> str | None:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result  # type: ignore[return-value]


async def get(cache: PartnerLinkCache, create: Creator, **changes: str | None) -> str | None:
    values: dict[str, str | None] = {"trs": "1", "marker": "m1", "source_url": SOURCE}
    values.update(changes)
    return await cache.get_or_create(create=create, **values)  # type: ignore[arg-type]


def test_cache_defaults_are_bounded() -> None:
    assert LINK_CACHE_TTL == 86_400.0
    assert LINK_CACHE_MAX == 1_000
    assert "m1" not in repr(make_cache())


@run
async def test_a_repeated_request_is_answered_from_the_cache() -> None:
    cache, create = make_cache(), Creator()
    assert await get(cache, create) == PARTNER
    assert await get(cache, create) == PARTNER
    assert create.calls == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"marker": "m2"},
        {"trs": "2"},
        {"sub_id": "telegram_miniapp"},
        {"source_url": f"https://{SOURCE_HOST}/search/ZRH1402PAR2"},
        {"source_url": f"https://{SOURCE_HOST}/search/ZRH1402PARc1"},
        {"source_url": f"https://{SOURCE_HOST}/search/ZRH1402PAR21021"},
    ],
)
@run
async def test_the_key_holds_the_marker_and_every_search_parameter(
    changes: dict[str, str],
) -> None:
    cache, create = make_cache(), Creator()
    await get(cache, create)
    await get(cache, create, **changes)
    assert create.calls == 2


@run
async def test_an_entry_expires_after_the_ttl() -> None:
    clock = Clock()
    cache, create = make_cache(clock, ttl=60), Creator()
    await get(cache, create)
    clock.now += 59.9
    await get(cache, create)
    assert create.calls == 1
    clock.now += 0.1
    await get(cache, create)
    assert create.calls == 2


@run
async def test_the_cache_is_bounded() -> None:
    cache, create = make_cache(max_entries=2), Creator()
    for n in range(3):
        await get(cache, create, marker=f"m{n}")
    assert len(cache) == 2


@pytest.mark.parametrize(
    "result",
    [None, "https://evil.com/x", f"http://{PARTNER_HOST}/x", "https://tp.st/AbC", 42],
)
@run
async def test_a_refused_partner_url_gives_no_link_and_is_not_stored(result: object) -> None:
    cache, create = make_cache(), Creator(result)
    assert await get(cache, create) is None
    assert await get(cache, create) is None
    assert create.calls == 2
    assert len(cache) == 0


@run
async def test_an_error_reaches_the_caller_and_is_not_stored() -> None:
    cache = make_cache()
    failing = Creator(RuntimeError("provider down"))
    with pytest.raises(RuntimeError):
        await get(cache, failing)
    working = Creator()
    assert await get(cache, working) == PARTNER
    assert working.calls == 1


@run
async def test_identical_concurrent_requests_share_one_creation() -> None:
    cache, create = make_cache(), Creator(delay=0.01)
    results = await asyncio.gather(*(get(cache, create) for _ in range(20)))
    assert results == [PARTNER] * 20
    assert create.calls == 1


@run
async def test_different_concurrent_requests_do_not_share() -> None:
    cache, create = make_cache(), Creator(delay=0.01)
    await asyncio.gather(get(cache, create, marker="a"), get(cache, create, marker="b"))
    assert create.calls == 2


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"source_url": "https://evil.com/search/ZRH1402PAR1"}, "source_host_not_approved"),
        ({"source_url": f"http://{SOURCE_HOST}/search/ZRH1402PAR1"}, "source_host_not_approved"),
        ({"sub_id": "123456789"}, "invalid_sub_id"),
        ({"sub_id": "a&marker=1"}, "invalid_sub_id"),
        ({"sub_id": ""}, "invalid_sub_id"),
        ({"marker": ""}, "invalid_partner_ids"),
        ({"trs": ""}, "invalid_partner_ids"),
        ({"marker": "mä"}, "invalid_partner_ids"),
    ],
)
@run
async def test_invalid_requests_never_reach_create(changes: dict[str, str], reason: str) -> None:
    cache, create = make_cache(), Creator()
    with pytest.raises(PartnerLinkError, match=reason):
        await get(cache, create, **changes)
    assert create.calls == 0


@run
async def test_with_the_production_lists_nothing_is_ever_created() -> None:
    cache, create = PartnerLinkCache(), Creator()
    with pytest.raises(PartnerLinkError, match="source_host_not_approved"):
        await get(cache, create)
    assert create.calls == 0


# --- not wired, no client --------------------------------------------------------------


# The only imports of the partner-link modules outside them, name by name.
WIRED_IMPORTS = {
    "main.py": [
        ("app.modules.flights.links_service", ["PartnerLinks"]),
        ("app.modules.flights.partner_links", ["TrafficSource"]),
    ],
    "links_router.py": [
        ("app.modules.flights", ["links_service"]),
        ("app.modules.flights.links_service", ["PartnerLinks"]),
        (
            "app.modules.flights.partner_links",
            ["CONFIG_PROJECT", "TrafficSource", "acceptable_partner_url"],
        ),
        ("app.modules.flights.search_url", ["SearchCabin", "SearchRequest"]),
    ],
}


def test_partner_links_are_wired_only_for_the_mini_app() -> None:
    """The Mini App endpoint is wired, the bot is not. Only
    ``links_client.py`` names the Links API endpoint, and no app module outside the
    partner-link modules imports any of them except ``app/main.py`` and
    ``links_router.py``, exactly the names of ``WIRED_IMPORTS`` (no bot). The other
    exception is ``app/db/models.py``, which registers the budget's ORM models for Alembic
    (as for the other budgets; the pause table) and imports nothing else
    from these modules."""
    own = {
        "partner_links.py",
        "search_url.py",
        "links_client.py",
        "links_budget.py",
        "links_cooldown.py",
        "links_service.py",
    }
    modules = tuple(name.removesuffix(".py") for name in sorted(own))
    for path in APP_DIR.rglob("*.py"):
        source = path.read_text("utf-8")
        if path.name != "links_client.py":
            assert "links/v1" not in source, path
        if path.name in own:
            continue
        tree = ast.parse(source)
        if path == APP_DIR / "db" / "models.py":
            registered = [
                (node.module, [alias.name for alias in node.names])
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.endswith(modules)
            ]
            assert registered == [
                (
                    "app.modules.flights.links_budget",
                    ["TravelpayoutsLinksPause", "TravelpayoutsLinksRequestLog"],
                )
            ]
            continue
        wired = WIRED_IMPORTS.get(path.name) if path.parent.name in ("app", "flights") else None
        if wired is not None:
            assert path.parts[-2:] in (("app", "main.py"), ("flights", "links_router.py"))
            found = [
                (node.module, [alias.name for alias in node.names])
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom)
                and node.module
                and (
                    node.module.endswith(modules)
                    or (
                        node.module == "app.modules.flights"
                        and {alias.name for alias in node.names} & set(modules)
                    )
                )
            ]
            assert sorted(found) == sorted(wired), path
            assert not any(
                isinstance(node, ast.Import) and any(a.name.endswith(modules) for a in node.names)
                for node in ast.walk(tree)
            ), path
            continue
        # The website's endpoint builds the plain documented URL itself; its partner links
        # come through ``links_router`` only.
        plain_link = path.parts[-2:] == ("flights", "search_link_router.py")
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if plain_link and node.module == "app.modules.flights.search_url":
                    assert "SOURCE_HOSTS" not in {alias.name for alias in node.names}
                    continue
                assert not node.module.endswith(modules), path
                if node.module == "app.modules.flights":
                    names = {alias.name for alias in node.names}
                    assert not names & set(modules), path
            if isinstance(node, ast.Import):
                assert not any(a.name.endswith(modules) for a in node.names), path
    assert "search-link" not in (APP_DIR / "modules" / "flights" / "router.py").read_text("utf-8")
    assert not hasattr(partner_links, "httpx")
