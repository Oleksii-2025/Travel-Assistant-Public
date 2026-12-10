"""In-memory cache of OJP search results (step 1): TTL, size limit with LRU
eviction, one shared load for identical concurrent requests, cancellation and failures.

Deterministic: time comes from ``FakeClock``; concurrency is driven by events, not sleeps.
The eager-task-factory test runs in a separate interpreter with a timeout, so a deadlock
regression fails the test instead of hanging the run.
"""

from __future__ import annotations

import asyncio
import gc
import inspect
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core.errors import ProviderUnavailable
from app.modules.trains.cache import (
    CONNECTIONS_MAX,
    CONNECTIONS_TTL,
    STATIONS_MAX,
    STATIONS_TTL,
    ConnectionKey,
    TrainsCache,
    TtlCache,
)
from app.modules.trains.models import ZURICH, StationSearchResult, TripSearchResult


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Loader:
    """Counts calls; returns ``value`` or raises ``error``."""

    def __init__(self, value: object = "result", error: BaseException | None = None) -> None:
        self.value = value
        self.error = error
        self.calls = 0

    def __call__(self) -> Awaitable[object]:
        self.calls += 1
        return self._run()

    async def _run(self) -> object:
        if self.error is not None:
            raise self.error
        return self.value


class GatedLoader(Loader):
    """A loader that waits for ``release`` (an ``asyncio.Event`` of the running loop)."""

    def __init__(self, value: object = "result", error: BaseException | None = None) -> None:
        super().__init__(value, error)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def _run(self) -> object:
        self.started.set()
        await self.release.wait()
        return await super()._run()


def cache(clock: FakeClock, *, ttl: float = 10.0, max_entries: int = 10) -> TtlCache[str, object]:
    return TtlCache(ttl=ttl, max_entries=max_entries, clock=clock)


def run[T](main: Callable[[], Awaitable[T]]) -> T:
    async def wrapper() -> T:
        return await main()

    return asyncio.run(wrapper())


# --- configuration ------------------------------------------------------------------------


def test_project_lifetimes_and_sizes() -> None:
    assert STATIONS_TTL == 600.0
    assert STATIONS_MAX == 1000
    assert CONNECTIONS_TTL == 60.0
    assert CONNECTIONS_MAX == 300
    trains = TrainsCache(clock=FakeClock())
    assert repr(trains.stations) == "TtlCache(ttl=600, max_entries=1000, size=0)"
    assert repr(trains.connections) == "TtlCache(ttl=60, max_entries=300, size=0)"


@pytest.mark.parametrize("ttl", [0, -1, 0.0, True, "10", None, float("nan")])
def test_ttl_must_be_positive(ttl: object) -> None:
    with pytest.raises(ValueError, match="ttl"):
        TtlCache(ttl=ttl, max_entries=1)  # type: ignore[arg-type]


@pytest.mark.parametrize("max_entries", [0, -1, 1.0, True, "1", None])
def test_max_entries_must_be_positive_int(max_entries: object) -> None:
    with pytest.raises(ValueError, match="max_entries"):
        TtlCache(ttl=1, max_entries=max_entries)  # type: ignore[arg-type]


def test_each_trains_cache_is_separate() -> None:
    """No hidden module-level store: two instances (two processes) share nothing."""
    clock = FakeClock()
    first, second = TrainsCache(clock=clock), TrainsCache(clock=clock)
    result = StationSearchResult(stations=(), other_places=0, skipped=0)
    loader = Loader(result)

    async def main() -> None:
        await first.stations.get_or_load(("stations", "Bern"), loader)
        await second.stations.get_or_load(("stations", "Bern"), loader)

    run(main)
    assert loader.calls == 2
    assert len(first.stations) == len(second.stations) == 1
    assert len(first.connections) == len(second.connections) == 0


def test_repr_shows_no_keys_or_values() -> None:
    clock = FakeClock()
    store = cache(clock)
    run(lambda: store.get_or_load("secret-search-text", Loader("secret-value")))
    text = repr(store) + repr(TrainsCache(clock=clock))
    assert "secret" not in text
    assert "size=1" in repr(store)


# --- connection keys ----------------------------------------------------------------------


def connection_key(departure: object, **changes: object) -> ConnectionKey:
    fields: dict[str, object] = {
        "origin_ref": "8507000",
        "origin_name": "Bern",
        "destination_ref": "8503000",
        "destination_name": "Zürich HB",
        "departure": departure,
        "language": "de",
        "number_of_results": 5,
    }
    fields.update(changes)
    return ConnectionKey(**fields)  # type: ignore[arg-type]


def test_one_instant_in_different_time_zones_gives_one_key() -> None:
    utc = datetime(2026, 7, 1, 6, 30, tzinfo=UTC)
    same_instant = [
        utc,
        datetime(2026, 7, 1, 8, 30, tzinfo=ZURICH),  # CEST, +02:00
        datetime(2026, 7, 1, 8, 30, tzinfo=timezone(timedelta(hours=2))),
        datetime(2026, 7, 1, 2, 30, tzinfo=timezone(timedelta(hours=-4))),
    ]
    keys = [connection_key(moment) for moment in same_instant]
    assert all(key.departure == utc and key.departure.tzinfo is UTC for key in keys)
    assert len(set(keys)) == 1
    assert len({hash(key) for key in keys}) == 1


def test_ambiguous_autumn_time_fold_0_and_fold_1_are_different_keys() -> None:
    """25.10.2026 02:30 exists twice in Europe/Zurich. As aware datetimes with one tzinfo
    the two are equal (Python ignores ``fold`` there); as keys they must not be."""
    earlier = datetime(2026, 10, 25, 2, 30, tzinfo=ZURICH, fold=0)  # CEST
    later = datetime(2026, 10, 25, 2, 30, tzinfo=ZURICH, fold=1)  # CET
    assert earlier == later  # the trap the UTC form avoids
    first, second = connection_key(earlier), connection_key(later)
    assert first.departure == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert second.departure == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)
    assert first != second


def test_fold_0_and_fold_1_get_separate_cache_entries() -> None:
    clock = FakeClock()
    connections = TrainsCache(clock=clock).connections
    earlier = connection_key(datetime(2026, 10, 25, 2, 30, tzinfo=ZURICH, fold=0))
    later = connection_key(datetime(2026, 10, 25, 2, 30, tzinfo=ZURICH, fold=1))
    results = {
        key: TripSearchResult(connections=(), skipped=index)
        for index, key in enumerate((earlier, later))
    }
    loaders = {key: Loader(result) for key, result in results.items()}

    async def main() -> list[object]:
        values = [await connections.get_or_load(key, loader) for key, loader in loaders.items()]
        values.append(await connections.get_or_load(earlier, Loader("must not be loaded")))
        values.append(await connections.get_or_load(later, Loader("must not be loaded")))
        return values

    assert run(main) == [results[earlier], results[later], results[earlier], results[later]]
    assert [loader.calls for loader in loaders.values()] == [1, 1]
    assert len(connections) == 2


@pytest.mark.parametrize(
    "changes",
    [
        {"origin_ref": "8500010"},
        {"origin_name": "Bern Wankdorf"},
        {"destination_ref": "8503003"},
        {"destination_name": "Zürich Stadelhofen"},
        {"departure": datetime(2026, 7, 1, 6, 31, tzinfo=UTC)},
        {"language": "fr"},
        {"number_of_results": 6},
    ],
)
def test_every_sent_parameter_is_part_of_the_key(changes: dict[str, object]) -> None:
    departure = datetime(2026, 7, 1, 6, 30, tzinfo=UTC)
    base = connection_key(departure)
    changed = {"departure": departure, **changes}
    assert connection_key(**changed) != base


def test_the_key_has_the_whole_seconds_sent_to_ojp() -> None:
    # ojp_requests._utc writes DepArrTime as %H:%M:%S: fractions of a second are not sent.
    sent = connection_key(datetime(2026, 7, 1, 6, 30, 15, tzinfo=UTC))
    for micro in (1, 500_000, 999_999):
        assert connection_key(datetime(2026, 7, 1, 8, 30, 15, micro, tzinfo=ZURICH)) == sent
    assert sent.departure.microsecond == 0
    assert connection_key(datetime(2026, 7, 1, 6, 30, 16, tzinfo=UTC)) != sent
    assert connection_key(datetime(2026, 7, 1, 6, 30, 14, 999_999, tzinfo=UTC)) != sent


@pytest.mark.parametrize("departure", [datetime(2026, 7, 1, 8, 30), "2026-07-01T06:30Z", None])
def test_a_departure_without_time_zone_is_refused(departure: object) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        connection_key(departure)


def test_a_connection_key_cannot_be_changed() -> None:
    key = connection_key(datetime(2026, 7, 1, 6, 30, tzinfo=UTC))
    with pytest.raises(FrozenInstanceError):
        key.departure = datetime(2026, 7, 1, 8, 30, tzinfo=ZURICH)  # type: ignore[misc]


# --- lifetime -----------------------------------------------------------------------------


def test_value_is_reused_until_the_ttl_and_reloaded_from_it() -> None:
    clock = FakeClock()
    store = cache(clock, ttl=10.0)
    loader = Loader()

    async def main() -> list[object]:
        values = [await store.get_or_load("k", loader)]
        clock.advance(9.999)
        values.append(await store.get_or_load("k", loader))
        assert loader.calls == 1
        clock.advance(0.001)  # age == ttl: expired
        values.append(await store.get_or_load("k", loader))
        return values

    assert run(main) == ["result"] * 3
    assert loader.calls == 2


def test_the_same_object_is_served_from_the_cache() -> None:
    clock = FakeClock()
    store = cache(clock)
    value = StationSearchResult(stations=(), other_places=0, skipped=0)

    async def main() -> tuple[object, object]:
        return await store.get_or_load("k", Loader(value)), await store.get_or_load("k", Loader())

    first, second = run(main)
    assert first is value and second is value


def test_ttl_counts_from_when_the_result_was_received() -> None:
    clock = FakeClock()
    store = cache(clock, ttl=10.0)

    async def slow() -> object:
        clock.advance(8.0)  # the request took 8 s
        return "slow"

    loader = Loader()

    async def main() -> None:
        await store.get_or_load("k", slow)
        clock.advance(9.0)  # 17 s after the start, 9 s after receiving
        assert await store.get_or_load("k", loader) == "slow"

    run(main)
    assert loader.calls == 0


def test_an_expired_entry_is_removed_on_access() -> None:
    clock = FakeClock()
    store = cache(clock, ttl=10.0)
    run(lambda: store.get_or_load("k", Loader()))
    clock.advance(10.0)
    failing = Loader(error=ProviderUnavailable("ojp", "network"))
    with pytest.raises(ProviderUnavailable):
        run(lambda: store.get_or_load("k", failing))
    assert len(store) == 0  # no stale value is kept or served after a failure


def test_a_clock_that_goes_back_expires_the_entry() -> None:
    clock = FakeClock()
    store = cache(clock)
    loader = Loader()
    run(lambda: store.get_or_load("k", loader))
    clock.advance(-1.0)
    run(lambda: store.get_or_load("k", loader))
    assert loader.calls == 2


def test_different_keys_are_separate_entries() -> None:
    clock = FakeClock()
    store = cache(clock)

    loaders = {key: Loader(f"value of {key!r}") for key in ("a", "b", ("a",))}
    again = Loader("must not be loaded")

    async def main() -> list[object]:
        values = [await store.get_or_load(key, loader) for key, loader in loaders.items()]
        values.append(await store.get_or_load("a", again))  # read from the cache
        values.append(await store.get_or_load(("a",), again))
        return values

    assert run(main) == [
        "value of 'a'",
        "value of 'b'",
        "value of ('a',)",
        "value of 'a'",
        "value of ('a',)",
    ]
    assert [loader.calls for loader in loaders.values()] == [1, 1, 1]
    assert again.calls == 0
    assert len(store) == 3


def test_clear_forgets_every_entry() -> None:
    clock = FakeClock()
    store = cache(clock)
    loader = Loader()
    run(lambda: store.get_or_load("k", loader))
    store.clear()
    assert len(store) == 0
    run(lambda: store.get_or_load("k", loader))
    assert loader.calls == 2


def test_clear_during_a_load_lets_the_load_store_its_result() -> None:
    """As documented: ``clear`` forgets stored entries; a load in progress still finishes
    and stores its result."""
    clock = FakeClock()
    store = cache(clock)

    async def main() -> tuple[object, int]:
        await store.get_or_load("other", Loader("other"))
        loader = GatedLoader("loaded")
        waiting = asyncio.create_task(store.get_or_load("k", loader))
        await loader.started.wait()
        store.clear()
        assert len(store) == 0
        loader.release.set()
        value = await waiting
        assert await store.get_or_load("k", Loader("must not be loaded")) == "loaded"
        return value, loader.calls

    assert run(main) == ("loaded", 1)
    assert len(store) == 1  # "k" only: "other" was cleared


def test_the_default_clock_is_monotonic() -> None:
    """Lifetimes are measured on ``time.monotonic``, never on the wall clock."""
    for factory in (TtlCache.__init__, TrainsCache.__init__):
        assert inspect.signature(factory).parameters["clock"].default is time.monotonic


# --- what is stored -----------------------------------------------------------------------


def test_a_value_refused_by_cacheable_is_returned_but_not_stored() -> None:
    clock = FakeClock()
    store = cache(clock)
    loader = Loader("with-problem-codes")

    async def main() -> None:
        for _ in range(2):
            value = await store.get_or_load("k", loader, cacheable=lambda v: v == "clean")
            assert value == "with-problem-codes"

    run(main)
    assert loader.calls == 2
    assert len(store) == 0


@pytest.mark.parametrize(
    "error",
    [ProviderUnavailable("ojp", "budget_unavailable"), ValueError("bad")],
)
def test_failures_are_not_stored(error: BaseException) -> None:
    clock = FakeClock()
    store = cache(clock)
    failing = Loader(error=error)
    with pytest.raises(type(error)):
        run(lambda: store.get_or_load("k", failing))
    assert len(store) == 0
    ok = Loader()
    assert run(lambda: store.get_or_load("k", ok)) == "result"
    assert ok.calls == 1


def test_an_error_in_cacheable_is_raised_and_nothing_is_stored() -> None:
    clock = FakeClock()
    store = cache(clock)

    def broken(_: object) -> bool:
        raise RuntimeError("predicate")

    with pytest.raises(RuntimeError, match="predicate"):
        run(lambda: store.get_or_load("k", Loader(), cacheable=broken))
    assert len(store) == 0


# --- size and eviction --------------------------------------------------------------------


def test_the_least_recently_used_entry_is_evicted() -> None:
    clock = FakeClock()
    store = cache(clock, max_entries=2)
    calls: list[str] = []

    def loader(key: str) -> Callable[[], Awaitable[object]]:
        async def load() -> object:
            calls.append(key)
            return key

        return load

    async def main() -> None:
        await store.get_or_load("a", loader("a"))
        await store.get_or_load("b", loader("b"))
        await store.get_or_load("a", loader("a"))  # hit: "a" is now the most recent
        await store.get_or_load("c", loader("c"))  # evicts "b"
        await store.get_or_load("a", loader("a"))  # still there
        await store.get_or_load("b", loader("b"))  # reloaded

    run(main)
    assert calls == ["a", "b", "c", "b"]
    assert len(store) == 2


def test_a_full_cache_drops_expired_entries_before_valid_ones() -> None:
    clock = FakeClock()
    store = cache(clock, ttl=10.0, max_entries=2)
    calls: list[str] = []

    def loader(key: str) -> Callable[[], Awaitable[object]]:
        async def load() -> object:
            calls.append(key)
            return key

        return load

    async def main() -> None:
        await store.get_or_load("old", loader("old"))  # t = 0
        clock.advance(9.0)
        await store.get_or_load("new", loader("new"))  # t = 9
        await store.get_or_load("old", loader("old"))  # hit, most recent; "new" is LRU
        clock.advance(2.0)  # t = 11: "old" expired, "new" valid
        await store.get_or_load("third", loader("third"))
        await store.get_or_load("new", loader("new"))  # kept although least recent

    run(main)
    assert calls == ["old", "new", "third"]
    assert len(store) == 2


def test_size_never_exceeds_the_limit() -> None:
    clock = FakeClock()
    store = cache(clock, max_entries=3)

    async def main() -> None:
        for number in range(20):
            await store.get_or_load(number, Loader(number))  # type: ignore[arg-type]
            assert len(store) <= 3

    run(main)
    assert len(store) == 3


# --- identical concurrent requests --------------------------------------------------------


def test_identical_concurrent_requests_share_one_load() -> None:
    clock = FakeClock()
    store = cache(clock)

    async def main() -> tuple[list[object], int]:
        loader = GatedLoader()
        waiting = [asyncio.create_task(store.get_or_load("k", loader)) for _ in range(5)]
        await loader.started.wait()
        await asyncio.sleep(0)
        loader.release.set()
        return list(await asyncio.gather(*waiting)), loader.calls

    values, calls = run(main)
    assert values == ["result"] * 5
    assert calls == 1


def test_concurrent_requests_after_expiry_share_one_reload() -> None:
    clock = FakeClock()
    store = cache(clock, ttl=10.0)

    async def main() -> tuple[list[object], int, int]:
        first = Loader("old")
        await store.get_or_load("k", first)
        clock.advance(10.0)  # expired
        reload = GatedLoader("new")
        waiting = [asyncio.create_task(store.get_or_load("k", reload)) for _ in range(5)]
        await reload.started.wait()
        await asyncio.sleep(0)
        reload.release.set()
        values = list(await asyncio.gather(*waiting))
        assert await store.get_or_load("k", Loader("must not be loaded")) == "new"
        return values, first.calls, reload.calls

    assert run(main) == (["new"] * 5, 1, 1)


def test_a_result_refused_by_cacheable_reaches_all_waiting_callers_but_is_not_stored() -> None:
    clock = FakeClock()
    store = cache(clock)

    async def main() -> tuple[list[object], int]:
        loader = GatedLoader("with-problem-codes")
        waiting = [
            asyncio.create_task(store.get_or_load("k", loader, cacheable=lambda _: False))
            for _ in range(3)
        ]
        await loader.started.wait()
        await asyncio.sleep(0)
        loader.release.set()
        return list(await asyncio.gather(*waiting)), loader.calls

    assert run(main) == (["with-problem-codes"] * 3, 1)  # one load shared by all three
    assert len(store) == 0
    later = Loader("later")
    assert run(lambda: store.get_or_load("k", later)) == "later"
    assert later.calls == 1


def test_different_keys_load_concurrently() -> None:
    clock = FakeClock()
    store = cache(clock)

    async def main() -> tuple[list[object], int, int]:
        first, second = GatedLoader("a"), GatedLoader("b")
        tasks = [
            asyncio.create_task(store.get_or_load("a", first)),
            asyncio.create_task(store.get_or_load("b", second)),
        ]
        await first.started.wait()
        await second.started.wait()  # both run at the same time
        first.release.set()
        second.release.set()
        return list(await asyncio.gather(*tasks)), first.calls, second.calls

    assert run(main) == (["a", "b"], 1, 1)


def test_a_failed_shared_load_reaches_every_caller_and_is_not_stored() -> None:
    clock = FakeClock()
    store = cache(clock)

    async def main() -> tuple[list[object], int]:
        loader = GatedLoader(error=ProviderUnavailable("ojp", "timeout"))
        waiting = [asyncio.create_task(store.get_or_load("k", loader)) for _ in range(3)]
        await loader.started.wait()
        loader.release.set()
        outcomes = await asyncio.gather(*waiting, return_exceptions=True)
        return list(outcomes), loader.calls

    outcomes, calls = run(main)
    assert calls == 1
    assert all(isinstance(o, ProviderUnavailable) and o.reason == "timeout" for o in outcomes)
    assert len(store) == 0
    retry = Loader()
    assert run(lambda: store.get_or_load("k", retry)) == "result"
    assert retry.calls == 1


def test_cancelling_the_first_caller_does_not_stop_the_shared_load() -> None:
    clock = FakeClock()
    store = cache(clock)

    async def main() -> tuple[bool, object, int]:
        loader = GatedLoader()
        first = asyncio.create_task(store.get_or_load("k", loader))
        await loader.started.wait()
        second = asyncio.create_task(store.get_or_load("k", loader))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        loader.release.set()
        value = await second
        return first.cancelled(), value, loader.calls

    first_cancelled, value, calls = run(main)
    assert first_cancelled
    assert value == "result"
    assert calls == 1
    assert len(store) == 1  # the result was still stored


def test_a_load_whose_callers_all_left_still_completes_and_is_stored() -> None:
    clock = FakeClock()
    store = cache(clock)

    async def main() -> int:
        loader = GatedLoader()
        caller = asyncio.create_task(store.get_or_load("k", loader))
        await loader.started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        loader.release.set()
        for _ in range(5):
            await asyncio.sleep(0)
        assert await store.get_or_load("k", loader) == "result"
        return loader.calls

    assert run(main) == 1


def test_a_failure_nobody_waits_for_is_not_reported_as_unretrieved() -> None:
    clock = FakeClock()
    store = cache(clock)
    reported: list[dict[str, object]] = []

    async def main() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda _, ctx: reported.append(ctx))
        loader = GatedLoader(error=ProviderUnavailable("ojp", "network"))
        caller = asyncio.create_task(store.get_or_load("k", loader))
        await loader.started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        loader.release.set()
        for _ in range(5):
            await asyncio.sleep(0)
        gc.collect()

    run(main)
    gc.collect()
    assert reported == []
    assert len(store) == 0


def test_a_cancelled_load_cancels_its_callers_and_is_not_stored() -> None:
    clock = FakeClock()
    store = cache(clock)

    async def main() -> list[object]:
        loader = GatedLoader(error=asyncio.CancelledError())
        waiting = [asyncio.create_task(store.get_or_load("k", loader)) for _ in range(2)]
        await loader.started.wait()
        loader.release.set()
        return list(await asyncio.gather(*waiting, return_exceptions=True))

    outcomes = run(main)
    assert all(isinstance(o, asyncio.CancelledError) for o in outcomes)
    assert len(store) == 0
    retry = Loader()
    assert run(lambda: store.get_or_load("k", retry)) == "result"


def test_a_new_request_after_the_shared_load_finished_starts_a_new_one() -> None:
    """A refused (not cacheable) result is not handed to callers that come later."""
    clock = FakeClock()
    store = cache(clock)
    loader = Loader("refused")

    async def main() -> None:
        await store.get_or_load("k", loader, cacheable=lambda _: False)
        await store.get_or_load("k", loader, cacheable=lambda _: False)

    run(main)
    assert loader.calls == 2


# --- event loops and threads --------------------------------------------------------------


def test_stored_values_are_served_to_another_event_loop() -> None:
    clock = FakeClock()
    store = cache(clock)
    loader = Loader()
    run(lambda: store.get_or_load("k", loader))  # first asyncio.run
    run(lambda: store.get_or_load("k", loader))  # a new loop
    assert loader.calls == 1


def test_a_load_in_progress_is_not_shared_across_event_loops() -> None:
    """asyncio tasks belong to one loop: callers on two loops (two threads) load separately,
    and the shared tables stay consistent."""
    clock = FakeClock()
    store = cache(clock)
    calls = 0
    calls_lock = threading.Lock()
    both_started = threading.Barrier(2, timeout=10)

    async def load() -> object:
        nonlocal calls
        with calls_lock:
            calls += 1
        await asyncio.to_thread(both_started.wait)  # both loads are in progress together
        return "result"

    results: list[object] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            results.append(asyncio.run(_call(store, load)))
        except BaseException as exc:  # reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert errors == []
    assert results == ["result", "result"]
    assert calls == 2
    assert len(store) == 1


async def _call(store: TtlCache[str, object], load: Callable[[], Awaitable[object]]) -> object:
    return await store.get_or_load("k", load)


BACKEND_DIR = Path(__file__).resolve().parents[1]

# Runs in a separate interpreter, so a deadlock regression ends in a killed process and a
# failed test instead of hanging the test run. Argument: the directory holding ``app``.
EAGER_FACTORY_SCRIPT = """
import asyncio
import sys

sys.path.insert(0, sys.argv[1])
from app.modules.trains.cache import TtlCache

calls = []


async def ok():
    calls.append("ok")
    return "value"


async def boom():
    calls.append("boom")
    raise LookupError("load failed")


async def gated(event):
    calls.append("gated")
    await event.wait()
    return "shared"


async def main():
    asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
    store = TtlCache(ttl=10, max_entries=10)

    # A load that finishes inside create_task, then a hit.
    assert await store.get_or_load("ok", ok) == "value"
    assert await store.get_or_load("ok", boom) == "value"

    # A load that fails inside create_task: raised, not stored, not left registered.
    for _ in range(2):
        try:
            await store.get_or_load("boom", boom)
        except LookupError:
            pass
        else:
            raise AssertionError("no error")
    assert await store.get_or_load("boom", ok) == "value"  # a new load, no stale failure

    # A load that suspends is still shared by identical concurrent callers.
    event = asyncio.Event()
    waiting = [asyncio.ensure_future(store.get_or_load("gated", lambda: gated(event)))
               for _ in range(3)]
    await asyncio.sleep(0)
    event.set()
    assert await asyncio.gather(*waiting) == ["shared"] * 3

    assert calls == ["ok", "boom", "boom", "ok", "gated"], calls
    assert len(store) == 3
    print("eager-factory-ok")


asyncio.run(main())
"""


def test_an_eager_task_factory_neither_deadlocks_nor_leaves_stale_loads() -> None:
    try:
        completed = subprocess.run(  # noqa: S603 - fixed script, current interpreter
            [sys.executable, "-I", "-B", "-c", EAGER_FACTORY_SCRIPT, str(BACKEND_DIR)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("the cache deadlocked under asyncio.eager_task_factory (killed after 30 s)")
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert completed.stdout.strip() == "eager-factory-ok"


def test_get_or_load_needs_a_running_event_loop() -> None:
    clock = FakeClock()
    store = cache(clock)
    coroutine = store.get_or_load("k", Loader())
    with pytest.raises(RuntimeError):
        coroutine.send(None)
    coroutine.close()
