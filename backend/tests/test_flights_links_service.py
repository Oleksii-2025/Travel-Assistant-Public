"""Partner links service: cache + budget + client.

No network, no database: the provider is an ``httpx.MockTransport`` and the budget is
``FakeLinksBudget`` below. **The budget tests check the interface contract and the pure
decision (``links_decision``) with an in-test fake; they do NOT prove a limit shared by
several processes** — that needs the PostgreSQL implementation (migration ``0004``,
not approved). Hosts, ``trs`` and the marker are test values.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import pathlib
from collections import defaultdict
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.core.errors import ProviderError, ProviderRateLimited, ProviderUnavailable
from app.modules.flights import partner_links
from app.modules.flights.links_budget import (
    EXHAUSTED,
    MINUTE_LIMIT,
    PAUSE_UNAVAILABLE,
    PAUSED,
    UNAVAILABLE,
    links_budget_exhausted,
    links_decision,
    links_pause_seconds,
)
from app.modules.flights.links_client import (
    CreatedLink,
    FailedLink,
    LinksRateLimited,
    LinksServerError,
    LinksTimeout,
    LinksUnexpectedStatus,
    PartnerLinksClient,
)
from app.modules.flights.links_cooldown import AUTH_COOLDOWN, OUTAGE_COOLDOWN, LinksCooldown
from app.modules.flights.links_service import PartnerLinksService
from app.modules.flights.partner_links import (
    LINK_CACHE_MAX,
    LINK_CACHE_TTL,
    MISSING_RESULT,
    PARTNER_URL_REJECTED,
    PartnerLinkCache,
    PartnerLinkError,
)
from tests.fakes import FAKE_SECRETS

TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
TRS = 4242  # test value
MARKER = "777001"  # test value
SOURCE_HOST = "www.aviasales.com"  # test value only; not an approved host
PARTNER_HOST = "partner.example"  # test value only
SOURCES = frozenset({SOURCE_HOST})
PARTNERS = frozenset({PARTNER_HOST})
SUB_ID = "telegram_miniapp"
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


def src(n: int) -> str:
    return f"https://{SOURCE_HOST}/search/ZRH{n % 28 + 1:02d}{n // 28 % 12 + 1:02d}PAR1"


def partner_for(url: str) -> str:
    return f"https://{PARTNER_HOST}/click?u={url.rsplit('/', 1)[1]}"


# --- test doubles ------------------------------------------------------------------------


class FakeLinksBudget:
    """INTERFACE FAKE (one process, one event loop): ``links_decision`` over per-marker
    lists, under an ``asyncio.Lock`` — the atomic step a PostgreSQL implementation does
    in one transaction. Not evidence of a cross-process limit."""

    def __init__(self, error: Exception | None = None) -> None:
        self.now = NOW
        self.error = error
        self.log: dict[int, list[datetime]] = defaultdict(list)
        self.calls: list[int] = []
        self.paused_until: dict[int, datetime] = {}
        self.pauses: list[tuple[int, object]] = []
        self.pause_error: Exception | None = None
        self._lock = asyncio.Lock()

    async def acquire(self, marker: int) -> None:
        self.calls.append(marker)
        if self.error is not None:
            raise self.error
        async with self._lock:
            await asyncio.sleep(0)  # a real store awaits I/O here
            refused = links_decision(
                self.now, self.log[marker], paused_until=self.paused_until.get(marker)
            )
            if refused is not None:
                raise ProviderRateLimited("travelpayouts_links", *refused)
            self.log[marker].append(self.now)

    async def pause(self, marker: int, retry_after: object) -> int:
        self.pauses.append((marker, retry_after))
        if self.pause_error is not None:
            raise self.pause_error
        async with self._lock:
            until = self.now + timedelta(seconds=links_pause_seconds(retry_after, self.now))
            until = max(until, self.paused_until.get(marker, until))
            self.paused_until[marker] = until
            return max(1, int((until - self.now).total_seconds()))


class Provider:
    """``httpx.MockTransport`` handler answering per URL; counts POSTs."""

    def __init__(self) -> None:
        self.posts: list[list[str]] = []
        self.fail_urls: set[str] = set()
        self.bad_host_urls: set[str] = set()
        self.status = 200
        self.raise_error: Exception | None = None
        self.gate: asyncio.Event | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        urls = [link["url"] for link in json.loads(request.content)["links"]]
        self.posts.append(urls)
        if self.gate is not None:
            await self.gate.wait()
        if self.raise_error is not None:
            raise self.raise_error
        if self.status != 200:
            return httpx.Response(self.status, json={})
        links = []
        for url in urls:
            if url in self.fail_urls:
                links.append({"url": url, "code": "failed", "partner_url": ""})
            elif url in self.bad_host_urls:
                links.append(
                    {"url": url, "code": "success", "partner_url": "https://evil.example/x"}
                )
            else:
                links.append({"url": url, "code": "success", "partner_url": partner_for(url)})
        body = {"result": {"links": links}, "code": "success", "status": 200}
        return httpx.Response(200, json=body)

    @property
    def sent(self) -> int:
        return sum(len(urls) for urls in self.posts)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(
    provider: Provider,
    budget: FakeLinksBudget | None = None,
    *,
    marker: str = MARKER,
    trs: int = TRS,
    cache: PartnerLinkCache | None = None,
    clock: Clock | None = None,
    **cache_changes: Any,
) -> PartnerLinksService:
    client = PartnerLinksClient(
        SecretStr(TOKEN),
        trs=trs,
        marker=marker,
        source_hosts=SOURCES,
        partner_hosts=PARTNERS,
        transport=httpx.MockTransport(provider),
    )
    if cache is None:
        values: dict[str, Any] = {"source_hosts": SOURCES, "partner_hosts": PARTNERS}
        values["clock"] = clock or Clock()
        values.update(cache_changes)
        cache = PartnerLinkCache(**values)
    return PartnerLinksService(client, budget or FakeLinksBudget(), cache)


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


async def links(service: PartnerLinksService, urls: list[str], sub_id: str = SUB_ID) -> Any:
    return await service.get_links(urls, sub_id=sub_id)


def created(*urls: str) -> tuple[CreatedLink, ...]:
    return tuple(CreatedLink(url, partner_for(url)) for url in urls)


def allow_a_second_label(monkeypatch: pytest.MonkeyPatch) -> None:
    """Key separation by ``sub_id`` needs two labels; production has one. Test only."""
    monkeypatch.setattr(partner_links, "SUB_IDS", frozenset({SUB_ID, "telegram_bot"}))


# --- cache integration -------------------------------------------------------------------


def test_cache_defaults_are_unchanged() -> None:
    assert LINK_CACHE_TTL == 86_400.0 and LINK_CACHE_MAX == 1_000


def test_a_miss_sends_one_post_and_a_repeat_is_a_cache_hit() -> None:
    provider, budget = Provider(), FakeLinksBudget()
    service = make(provider, budget)

    async def main() -> None:
        assert await links(service, [src(1)]) == created(src(1))
        assert await links(service, [src(1)]) == created(src(1))
        await service.aclose()

    run(main())
    assert provider.posts == [[src(1)]]
    assert len(budget.calls) == 1  # the hit took no budget


def test_only_missing_links_are_requested_and_order_is_kept() -> None:
    provider, budget = Provider(), FakeLinksBudget()
    service = make(provider, budget)

    async def main() -> Any:
        await links(service, [src(2)])
        return await links(service, [src(1), src(2), src(3), src(1)])

    assert run(main()) == created(src(1), src(2), src(3), src(1))
    assert provider.posts == [[src(2)], [src(1), src(3)]]
    assert len(budget.calls) == 2


def test_all_cached_means_no_post_and_no_budget() -> None:
    provider, budget = Provider(), FakeLinksBudget()
    service = make(provider, budget)

    async def main() -> None:
        await links(service, [src(1), src(2)])
        provider.posts.clear()
        budget.calls.clear()
        assert await links(service, [src(2), src(1)]) == created(src(2), src(1))

    run(main())
    assert provider.posts == [] and budget.calls == []


def test_an_entry_expires_after_the_ttl() -> None:
    provider, clock = Provider(), Clock()
    service = make(provider, clock=clock, ttl=60)

    async def main() -> None:
        await links(service, [src(1)])
        clock.now += 59.9
        await links(service, [src(1)])
        clock.now += 0.1
        await links(service, [src(1)])

    run(main())
    assert len(provider.posts) == 2


def test_a_full_cache_evicts_and_the_evicted_link_is_requested_again() -> None:
    provider = Provider()
    service = make(provider, max_entries=2)

    async def main() -> None:
        for n in (1, 2, 3):
            await links(service, [src(n)])
        await links(service, [src(1)])  # evicted (least recently used)

    run(main())
    assert [urls for urls in provider.posts] == [[src(1)], [src(2)], [src(3)], [src(1)]]


@pytest.mark.parametrize("kind", ["failed", "bad_host"])
def test_failed_links_and_unknown_domains_are_not_cached(kind: str) -> None:
    provider = Provider()
    (provider.fail_urls if kind == "failed" else provider.bad_host_urls).add(src(1))
    service = make(provider)
    reason = "link_failed" if kind == "failed" else PARTNER_URL_REJECTED

    async def main() -> None:
        assert await links(service, [src(1)]) == (FailedLink(src(1), reason),)
        assert await links(service, [src(1)]) == (FailedLink(src(1), reason),)

    run(main())
    assert len(provider.posts) == 2
    assert len(service._cache) == 0


def test_the_cache_checks_partner_urls_again_with_its_own_list() -> None:
    """Defence in depth: even if the client accepted a host, the cache stores only hosts
    of its own list (empty in production)."""
    provider = Provider()
    service = make(provider, partner_hosts=frozenset())

    assert run(links(service, [src(1)])) == (FailedLink(src(1), PARTNER_URL_REJECTED),)
    assert len(service._cache) == 0


@pytest.mark.parametrize(
    "second",
    [
        {"sub_id": "telegram_bot"},
        {"marker": "777002"},
        {"trs": TRS + 1},
    ],
)
def test_sub_id_marker_and_trs_are_separate_keys(
    second: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    allow_a_second_label(monkeypatch)
    provider = Provider()
    cache = PartnerLinkCache(source_hosts=SOURCES, partner_hosts=PARTNERS)
    first = make(provider, cache=cache)
    other = make(
        provider,
        cache=cache,
        marker=second.get("marker", MARKER),
        trs=second.get("trs", TRS),
    )

    async def main() -> None:
        await links(first, [src(1)])
        await links(other, [src(1)], second.get("sub_id", SUB_ID))
        await links(first, [src(1)])

    run(main())
    assert len(provider.posts) == 2
    assert len(cache) == 2


@pytest.mark.parametrize("count", [11, 15, 100])
def test_more_than_ten_links_per_call_are_refused_before_cache_budget_or_post(
    count: int,
) -> None:
    """One call is at most one request (one slot of 80), so no call can
    drain the shared budget or run for many requests; the cache sees nothing."""
    provider, budget = Provider(), FakeLinksBudget()
    service = make(provider, budget)
    with pytest.raises(PartnerLinkError, match="too_many_links"):
        run(links(service, [src(n) for n in range(count)]))
    assert provider.posts == [] and budget.calls == [] and service._cache.in_flight == 0


def test_ten_distinct_links_with_repeats_are_one_call() -> None:
    provider, budget = Provider(), FakeLinksBudget()
    urls = [src(n) for n in range(10)]
    assert run(links(make(provider, budget), urls + urls[:5])) == created(*urls, *urls[:5])
    assert [len(posted) for posted in provider.posts] == [10] and len(budget.calls) == 1


def test_a_batch_of_ten_takes_one_budget_slot() -> None:
    provider, budget = Provider(), FakeLinksBudget()
    run(links(make(provider, budget), [src(n) for n in range(10)]))
    assert len(provider.posts) == 1 and budget.log[int(MARKER)] == [NOW]


@pytest.mark.parametrize(
    ("urls", "sub_id", "reason"),
    [
        ([], SUB_ID, "empty_batch"),
        (["https://evil.example/search/ZRH0103PAR1"], SUB_ID, "source_host_not_approved"),
        ([f"http://{SOURCE_HOST}/search/ZRH0103PAR1"], SUB_ID, "source_host_not_approved"),
        ([src(1)], "123456", "invalid_sub_id"),
        ([src(1)], "a&b", "invalid_sub_id"),
        ([src(1)], "telegram_web", "invalid_sub_id"),  # well-formed, not on the list
        ([src(1)], "u123456789", "invalid_sub_id"),
        ([src(1)], "john_doe", "invalid_sub_id"),
    ],
)
def test_invalid_input_is_refused_before_cache_budget_or_post(
    urls: list[str], sub_id: str, reason: str
) -> None:
    provider, budget = Provider(), FakeLinksBudget()
    with pytest.raises(PartnerLinkError, match=reason):
        run(links(make(provider, budget), urls, sub_id))
    assert provider.posts == [] and budget.calls == []


def test_arbitrary_sub_ids_cannot_split_the_cache() -> None:
    """Only allowlisted labels become part of a key: 50 user-shaped values add nothing."""
    provider, budget = Provider(), FakeLinksBudget()
    service = make(provider, budget)

    async def main() -> None:
        await links(service, [src(1)])
        for n in range(50):
            with pytest.raises(PartnerLinkError, match="invalid_sub_id"):
                await links(service, [src(1)], f"user_{n}")
        await links(service, [src(1)])

    run(main())
    assert len(service._cache) == 1 and len(provider.posts) == 1 and len(budget.calls) == 1


def test_the_cache_itself_refuses_a_label_outside_the_allowlist() -> None:
    cache = PartnerLinkCache(source_hosts=SOURCES, partner_hosts=PARTNERS)

    async def batch(urls: tuple[str, ...]) -> dict[str, Any]:
        raise AssertionError("must not be called")

    with pytest.raises(PartnerLinkError, match="invalid_sub_id"):
        run(
            cache.get_or_create_many(
                trs="1", marker="2", source_urls=[src(1)], create_batch=batch, sub_id="john_doe"
            )
        )
    assert len(cache) == 0 and cache.in_flight == 0


def test_with_the_production_lists_nothing_is_ever_sent() -> None:
    provider, budget = Provider(), FakeLinksBudget()
    client = PartnerLinksClient(
        SecretStr(TOKEN), trs=TRS, marker=MARKER, transport=httpx.MockTransport(provider)
    )
    service = PartnerLinksService(client, budget)  # default cache: empty host lists
    with pytest.raises(PartnerLinkError, match="source_host_not_approved"):
        run(links(service, [src(1)]))
    assert provider.posts == [] and budget.calls == []


def test_a_service_needs_a_budget() -> None:
    client = PartnerLinksClient(SecretStr(TOKEN), trs=TRS, marker=MARKER)
    with pytest.raises(TypeError, match="budget"):
        PartnerLinksService(client, object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="client"):
        PartnerLinksService(object(), FakeLinksBudget())  # type: ignore[arg-type]
    run(client.aclose())


# --- single flight -----------------------------------------------------------------------


def test_identical_concurrent_requests_share_one_post() -> None:
    provider, budget = Provider(), FakeLinksBudget()
    service = make(provider, budget)

    async def main() -> list[Any]:
        provider.gate = asyncio.Event()
        callers = [asyncio.create_task(links(service, [src(1)])) for _ in range(20)]
        await asyncio.sleep(0.01)
        provider.gate.set()
        return await asyncio.gather(*callers)

    assert run(main()) == [created(src(1))] * 20
    assert provider.posts == [[src(1)]] and len(budget.calls) == 1
    assert service._cache.in_flight == 0


def test_overlapping_requests_wait_for_the_shared_keys_and_send_only_the_rest() -> None:
    provider = Provider()
    service = make(provider)

    async def main() -> tuple[Any, Any]:
        provider.gate = asyncio.Event()
        first = asyncio.create_task(links(service, [src(1), src(2)]))
        await asyncio.sleep(0.01)
        second = asyncio.create_task(links(service, [src(2), src(3)]))
        await asyncio.sleep(0.01)
        provider.gate.set()
        return await first, await second

    assert run(main()) == (created(src(1), src(2)), created(src(2), src(3)))
    assert provider.posts == [[src(1), src(2)], [src(3)]]


@pytest.mark.parametrize(
    "second",
    [{"url": 2}, {"sub_id": "telegram_bot"}, {"marker": "777002"}],
)
def test_different_url_sub_id_or_marker_are_not_merged(
    second: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    allow_a_second_label(monkeypatch)
    provider = Provider()
    cache = PartnerLinkCache(source_hosts=SOURCES, partner_hosts=PARTNERS)
    a = make(provider, cache=cache)
    b = make(provider, cache=cache, marker=second.get("marker", MARKER))

    async def main() -> None:
        provider.gate = asyncio.Event()
        tasks = [
            asyncio.create_task(links(a, [src(1)])),
            asyncio.create_task(
                links(b, [src(second.get("url", 1))], second.get("sub_id", SUB_ID))
            ),
        ]
        await asyncio.sleep(0.01)
        provider.gate.set()
        await asyncio.gather(*tasks)

    run(main())
    assert len(provider.posts) == 2


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ConnectError("down"), ProviderUnavailable),
        (httpx.ReadTimeout("slow"), LinksTimeout),
    ],
)
def test_a_provider_error_reaches_every_waiter_and_is_not_cached(
    error: Exception, expected: type[ProviderError]
) -> None:
    provider = Provider()
    service = make(provider)
    now = [0.0]
    service._cooldown = LinksCooldown(lambda: now[0])

    async def main() -> list[Any]:
        provider.gate = asyncio.Event()
        provider.raise_error = error
        callers = [asyncio.create_task(links(service, [src(1)])) for _ in range(5)]
        await asyncio.sleep(0.01)
        provider.gate.set()
        results = await asyncio.gather(*callers, return_exceptions=True)
        provider.raise_error, provider.gate = None, None
        now[0] = OUTAGE_COOLDOWN
        results.append(await links(service, [src(1)]))  # nothing was stored; sent again
        return results

    results = run(main())
    assert all(isinstance(r, expected) for r in results[:5])
    assert results[5] == created(src(1))
    assert len(provider.posts) == 2  # one failed POST (not retried) + the later one
    assert service._cache.in_flight == 0


@pytest.mark.parametrize(
    ("status", "seconds"),
    [(401, AUTH_COOLDOWN), (403, AUTH_COOLDOWN), (500, OUTAGE_COOLDOWN), (503, OUTAGE_COOLDOWN)],
)
def test_nothing_is_sent_while_a_failure_would_only_repeat(status: int, seconds: float) -> None:
    provider, budget = Provider(), FakeLinksBudget()
    service = make(provider, budget)
    now = [0.0]
    service._cooldown = LinksCooldown(lambda: now[0])

    async def main() -> None:
        assert await links(service, [src(1)]) == created(src(1))
        provider.status = status
        with pytest.raises(ProviderError):
            await links(service, [src(2)])
        provider.status = 200
        posts, slots = len(provider.posts), len(budget.calls)
        now[0] = seconds - 1
        with pytest.raises(ProviderUnavailable) as caught:
            await links(service, [src(3)])
        assert caught.value.reason == "links_cooldown"
        assert await links(service, [src(1)]) == created(src(1))  # cached: still answered
        assert (len(provider.posts), len(budget.calls)) == (posts, slots)
        now[0] = seconds
        assert await links(service, [src(3)]) == created(src(3))

    run(main())


@pytest.mark.parametrize("status", [400, 404, 429])
def test_other_failures_start_no_quiet_time(status: int) -> None:
    """A 429 has its own pause in PostgreSQL; a refused request says nothing of the next."""
    cooldown = LinksCooldown(lambda: 0.0)
    cooldown.after(LinksRateLimited() if status == 429 else LinksUnexpectedStatus(status))
    cooldown.check()


def test_an_http_error_is_not_retried_and_releases_the_keys() -> None:
    provider = Provider()
    provider.status = 503
    service = make(provider)
    with pytest.raises(LinksServerError):
        run(links(service, [src(1), src(2)]))
    assert len(provider.posts) == 1
    assert service._cache.in_flight == 0 and len(service._cache) == 0


def test_a_failing_request_is_not_stored_and_leaves_nothing_in_flight() -> None:
    """(Stopping the later requests of one cache call: tests/test_flights_links_security.py,
    at cache level; a service call is one request.)"""
    provider = Provider()
    provider.status = 500
    service = make(provider)
    with pytest.raises(LinksServerError):
        run(links(service, [src(n) for n in range(10)]))
    assert len(provider.posts) == 1
    assert service._cache.in_flight == 0 and len(service._cache) == 0


def test_a_cancelled_waiter_does_not_cancel_the_shared_creation() -> None:
    provider = Provider()
    service = make(provider)

    async def main() -> Any:
        provider.gate = asyncio.Event()
        first = asyncio.create_task(links(service, [src(1)]))
        second = asyncio.create_task(links(service, [src(1)]))
        await asyncio.sleep(0.01)
        first.cancel()
        await asyncio.sleep(0)
        provider.gate.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        return await second

    assert run(main()) == created(src(1))
    assert len(provider.posts) == 1
    assert service._cache.in_flight == 0 and len(service._cache) == 1


def test_all_waiters_cancelled_still_finish_and_store_without_leaks() -> None:
    provider = Provider()
    service = make(provider)

    async def main() -> None:
        provider.gate = asyncio.Event()
        task = asyncio.create_task(links(service, [src(1)]))
        await asyncio.sleep(0.01)
        task.cancel()
        provider.gate.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(20):  # let the background creation end
            await asyncio.sleep(0)
            if not service._cache._tasks:
                break
        assert not service._cache._tasks

    run(main())
    assert service._cache.in_flight == 0 and len(service._cache) == 1


def test_a_cancelled_creation_task_releases_every_waiter() -> None:
    provider = Provider()
    service = make(provider)

    async def main() -> None:
        provider.gate = asyncio.Event()
        waiter = asyncio.create_task(links(service, [src(1)]))
        await asyncio.sleep(0.01)
        (creation,) = service._cache._tasks
        creation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiter, 1)

    run(main())
    assert service._cache.in_flight == 0 and len(service._cache) == 0


def test_partial_success_is_visible_and_only_successes_are_cached() -> None:
    provider = Provider()
    provider.fail_urls.add(src(2))
    provider.bad_host_urls.add(src(3))
    service = make(provider)

    async def main() -> tuple[Any, Any]:
        first = await links(service, [src(1), src(2), src(3)])
        provider.fail_urls.clear()
        provider.bad_host_urls.clear()
        return first, await links(service, [src(1), src(2), src(3)])

    first, second = run(main())
    assert first == (
        CreatedLink(src(1), partner_for(src(1))),
        FailedLink(src(2), "link_failed"),
        FailedLink(src(3), PARTNER_URL_REJECTED),
    )
    assert second == created(src(1), src(2), src(3))
    assert provider.posts == [[src(1), src(2), src(3)], [src(2), src(3)]]


def test_a_result_missing_from_the_batch_mapping_is_a_refusal() -> None:
    cache = PartnerLinkCache(source_hosts=SOURCES, partner_hosts=PARTNERS)

    async def batch(urls: tuple[str, ...]) -> dict[str, Any]:
        return {urls[0]: partner_for(urls[0])}  # the second URL is missing

    async def main() -> Any:
        return await cache.get_or_create_many(
            trs="1", marker="2", source_urls=[src(1), src(2)], create_batch=batch
        )

    result = run(main())
    assert result[0] == partner_for(src(1))
    assert result[1].reason == MISSING_RESULT


# --- budget: decision and interface contract (NOT cross-process proof) -------------------


def test_decision_allows_80_and_refuses_the_81st_in_one_minute() -> None:
    log = [NOW - timedelta(seconds=59.5) + timedelta(milliseconds=i) for i in range(79)]
    assert links_decision(NOW, log) is None
    log.append(NOW)
    assert links_decision(NOW, log) == (EXHAUSTED, 1)


def test_decision_retry_after_is_when_the_oldest_leaves_the_window() -> None:
    log = [NOW - timedelta(seconds=30)] + [NOW] * 79
    assert links_decision(NOW, log) == (EXHAUSTED, 30)
    assert links_decision(NOW + timedelta(seconds=30), log) is None


def test_decision_ignores_requests_older_than_a_minute() -> None:
    log = [NOW - timedelta(seconds=60)] * 80
    assert links_decision(NOW, log) is None


def test_budget_contract_80_pass_and_the_81st_sends_nothing() -> None:
    provider, budget = Provider(), FakeLinksBudget()
    service = make(provider, budget)

    async def main() -> None:
        for n in range(MINUTE_LIMIT):
            await links(service, [src(n)])
        with pytest.raises(ProviderRateLimited) as caught:
            await links(service, [src(MINUTE_LIMIT)])
        assert caught.value.reason == EXHAUSTED and caught.value.retry_after == 60

    run(main())
    assert len(provider.posts) == MINUTE_LIMIT


def test_budget_contract_markers_are_counted_separately() -> None:
    provider, budget = Provider(), FakeLinksBudget()
    a, b = make(provider, budget), make(provider, budget, marker="777002")

    async def main() -> None:
        for n in range(MINUTE_LIMIT):
            await links(a, [src(n)])
        await links(b, [src(1)])  # another marker still has room
        with pytest.raises(ProviderRateLimited):
            await links(a, [src(MINUTE_LIMIT)])

    run(main())
    assert len(budget.log[777001]) == MINUTE_LIMIT and len(budget.log[777002]) == 1


def test_budget_contract_parallel_attempts_do_not_pass_the_limit() -> None:
    provider, budget = Provider(), FakeLinksBudget()
    service = make(provider, budget)

    async def main() -> list[Any]:
        return await asyncio.gather(
            *(links(service, [src(n)]) for n in range(150)), return_exceptions=True
        )

    results = run(main())
    refused = [r for r in results if isinstance(r, ProviderRateLimited)]
    assert len(refused) == 150 - MINUTE_LIMIT and len(provider.posts) == MINUTE_LIMIT


@pytest.mark.parametrize("error", [RuntimeError("db down"), OSError("socket"), KeyError("x")])
def test_an_unavailable_budget_fails_closed_without_a_post(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    provider = Provider()
    service = make(provider, FakeLinksBudget(error=error))
    with pytest.raises(ProviderUnavailable) as caught:
        run(links(service, [src(1)]))
    assert caught.value.reason == UNAVAILABLE and caught.value.__cause__ is None
    assert provider.posts == [] and service._cache.in_flight == 0
    assert "db down" not in caplog.text and "socket" not in caplog.text


def test_a_budget_provider_error_is_passed_on_without_a_post() -> None:
    provider = Provider()
    service = make(provider, FakeLinksBudget(error=links_budget_exhausted(12)))
    with pytest.raises(ProviderRateLimited) as caught:
        run(links(service, [src(1)]))
    assert caught.value.retry_after == 12 and provider.posts == []


# --- logs ------------------------------------------------------------------------------


def test_logs_carry_no_token_url_sub_id_or_marker(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    provider = Provider()
    provider.fail_urls.add(src(2))
    service = make(provider, FakeLinksBudget(error=None))

    async def main() -> None:
        await links(service, [src(1), src(2)])
        provider.status = 500
        with pytest.raises(LinksServerError):
            await links(service, [src(3)])

    run(main())
    for secret in (TOKEN, src(1), src(2), src(3), SUB_ID, MARKER, SOURCE_HOST, PARTNER_HOST):
        assert secret not in caplog.text
    assert "Partner Links" in caplog.text
    assert repr(service) == "PartnerLinksService()"
    assert "777001" not in repr(service._cache) and SUB_ID not in repr(service._cache)


def test_the_budget_is_injected_and_only_the_factory_builds_one() -> None:
    """``PartnerLinksService.from_settings`` is the one place that builds a
    ``PostgresLinksBudget`` (no default budget in the constructor, no global instance, no
    factory on the budget itself; see ``test_flights_links_architecture.py``)."""
    from app.modules.flights import links_budget, links_service

    assert hasattr(links_service.PartnerLinksService, "from_settings")
    assert not hasattr(links_budget.PostgresLinksBudget, "from_settings")
    for module in (links_budget, links_service):
        instances = [
            name
            for name, value in vars(module).items()
            if isinstance(value, links_budget.PostgresLinksBudget)
        ]
        assert instances == []
    tree = ast.parse(pathlib.Path(links_service.__file__).read_text("utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "PostgresLinksBudget"
    ]
    assert len(calls) == 1
    factory = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "from_settings"
    )
    assert calls[0] in list(ast.walk(factory))


# --- 429 → the shared pause (interface contract, one process) --------------


def test_a_429_records_the_pause_once_and_never_retries() -> None:
    provider, budget = Provider(), FakeLinksBudget()
    provider.status = 429
    service = make(provider, budget)
    with pytest.raises(LinksRateLimited) as caught:
        run(links(service, [src(1)]))
    assert caught.value.retry_after == 60  # no Retry-After → the safe default
    assert budget.pauses == [(777001, None)] and len(provider.posts) == 1
    provider.status = 200
    with pytest.raises(ProviderRateLimited) as blocked:
        run(links(service, [src(2)]))
    assert blocked.value.reason == PAUSED and len(provider.posts) == 1


@pytest.mark.parametrize("answer", [0, -1, None, "60", 1.5, True])
def test_a_pause_answer_that_is_not_positive_seconds_fails_closed(answer: Any) -> None:
    provider, budget = Provider(), FakeLinksBudget()
    provider.status = 429

    async def odd_pause(marker: int, retry_after: object) -> Any:
        return answer

    budget.pause = odd_pause  # type: ignore[method-assign]
    with pytest.raises(ProviderUnavailable) as caught:
        run(links(make(provider, budget), [src(1)]))
    assert caught.value.reason == PAUSE_UNAVAILABLE and len(provider.posts) == 1


@pytest.mark.parametrize("error", [RuntimeError("db down"), OSError("socket"), TimeoutError()])
def test_a_failing_pause_fails_closed_and_keeps_the_429_as_cause(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    provider, budget = Provider(), FakeLinksBudget()
    provider.status = 429
    budget.pause_error = error
    with pytest.raises(ProviderUnavailable) as caught:
        run(links(make(provider, budget), [src(1)]))
    assert caught.value.reason == PAUSE_UNAVAILABLE
    assert type(caught.value.__cause__) is LinksRateLimited
    assert len(provider.posts) == 1 and len(budget.log[777001]) == 1  # one POST, one slot
    assert "db down" not in caplog.text and "socket" not in caplog.text
    assert type(error).__name__ in caplog.text
