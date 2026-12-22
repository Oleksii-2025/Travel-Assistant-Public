"""Bounded in-memory TTL + LRU cache with one shared load per key and event loop.

Shared, so that the train search and the flight estimates use ONE cache mechanism. ``peek`` and
``put`` serve the partner-link batches. Its semantics (lifetime, size, single flight,
cancellation, threads, eager task
factories) are described in ``app.modules.trains.cache``; in short:

* an entry is valid while its age is strictly below ``ttl`` (``clock``, monotonic by
  default; a clock that went back counts as expired) and is then never served again;
* a full cache drops expired entries first, then the least recently used ones;
* only values accepted by ``cacheable`` are stored; exceptions never are;
* identical concurrent callers on one event loop share one load (``asyncio.shield``: a
  cancelled caller does not cancel it for the others).

Keys are compared, never logged; ``repr`` shows only sizes.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class _Entry[V]:
    value: V
    received_at: float  # ``clock()`` when the load finished; only for the TTL


def _always(_: object) -> bool:
    return True


class TtlCache[K: Hashable, V]:
    """Bounded TTL + LRU cache with one shared load per key and event loop."""

    def __init__(
        self,
        *,
        ttl: float,
        max_entries: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(ttl, bool) or not isinstance(ttl, int | float) or not ttl > 0:
            raise ValueError("ttl must be a positive number of seconds")
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        self._ttl = float(ttl)
        self._max = max_entries
        self._clock = clock
        self._entries: OrderedDict[K, _Entry[V]] = OrderedDict()
        self._loads: dict[tuple[asyncio.AbstractEventLoop, K], asyncio.Task[V]] = {}
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"TtlCache(ttl={self._ttl:g}, max_entries={self._max}, size={len(self)})"

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def clear(self) -> None:
        """Forget every stored entry (loads in progress finish and may store again)."""
        with self._lock:
            self._entries.clear()

    def peek(self, key: K) -> V | None:
        """The valid stored value for ``key`` (marked as recently used), else ``None``.

        No load is started; an expired entry is dropped. Callers that store ``None`` as a
        value cannot tell it from a miss (partner links never store ``None``).
        """
        with self._lock:
            entry = self._valid(key)
            return None if entry is None else entry.value

    def put(self, key: K, value: V) -> None:
        """Store ``value`` under ``key`` now (same TTL and size rules as a finished load)."""
        self._store(key, value)

    async def get_or_load(
        self,
        key: K,
        load: Callable[[], Awaitable[V]],
        *,
        cacheable: Callable[[V], bool] = _always,
    ) -> V:
        """The valid stored value for ``key``, or the result of ``load()`` (shared by
        identical concurrent callers on this event loop, stored when ``cacheable``)."""
        flight = (asyncio.get_running_loop(), key)
        with self._lock:
            entry = self._valid(key)
            if entry is not None:
                return entry.value
            task = self._loads.get(flight)
        if task is None:
            # Created outside the lock: with an eager task factory (Python 3.12+) the load
            # starts inside ``create_task`` and may finish there, taking the lock itself.
            # No other caller can register this flight meanwhile: the key includes this
            # loop, and nothing awaits between the check above and the registration below.
            task = flight[0].create_task(self._load(flight, load, cacheable))
            task.add_done_callback(_consume_outcome)
            if not task.done():  # a finished load is never registered (it cannot go stale)
                with self._lock:
                    self._loads[flight] = task
        return await asyncio.shield(task)

    async def _load(
        self,
        flight: tuple[asyncio.AbstractEventLoop, K],
        load: Callable[[], Awaitable[V]],
        cacheable: Callable[[V], bool],
    ) -> V:
        try:
            value = await load()
            if cacheable(value):
                self._store(flight[1], value)
            return value
        finally:
            this = asyncio.current_task()
            with self._lock:
                # Only this load's own registration (none if it finished before it).
                if self._loads.get(flight) is this:
                    del self._loads[flight]

    def _valid(self, key: K) -> _Entry[V] | None:
        """The entry if still valid (marked as recently used); drops an expired one.
        Call with the lock held."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        if not self._fresh(entry, self._clock()):
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return entry

    def _fresh(self, entry: _Entry[V], now: float) -> bool:
        age = now - entry.received_at
        return 0 <= age < self._ttl  # a clock that went back counts as expired

    def _store(self, key: K, value: V) -> None:
        with self._lock:
            now = self._clock()
            self._entries[key] = _Entry(value, now)
            self._entries.move_to_end(key)
            if len(self._entries) > self._max:
                for stale in [k for k, e in self._entries.items() if not self._fresh(e, now)]:
                    del self._entries[stale]
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)  # least recently used


def _consume_outcome(task: asyncio.Task[object]) -> None:
    """Mark the load's exception as retrieved: when every caller stopped waiting, asyncio
    would otherwise log "exception was never retrieved" (with the error's text)."""
    if not task.cancelled():
        task.exception()
