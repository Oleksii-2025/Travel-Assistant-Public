"""Short-lived in-memory cache of OJP search results (used by ``TrainsService``). **Memory
of one process**, no table and no migration. Every process builds its own cache: the API
(each uvicorn worker) and the bot are separate processes, so they never share entries;
neither do several workers or replicas. The shared request budget stays in PostgreSQL
(``budget.py``) and is what keeps the OJP key within its limits — this cache only avoids
spending it twice on the same question. **Lifetime and size:** stations ``STATIONS_TTL`` (10
min), at most ``STATIONS_MAX`` (1000) entries; connections ``CONNECTIONS_TTL`` (60 s), at
most ``CONNECTIONS_MAX`` (300). An entry is valid while its age (time since the result was
received) is strictly below the TTL; then it is never served again, also not when OJP fails
afterwards. A full cache first drops expired entries, then the least recently used ones.
**What is kept** is decided by the caller (``cacheable``): only successful results it
accepts — the service will refuse results with ``problem_codes``. Exceptions are never
stored: a failure (provider error, refused or unavailable budget, cancellation) reaches the
callers of that one request and the next call asks again. Short internal storage only:
nothing is archived, persisted or published from here. The opentransportdata.swiss terms do
not state a caching right explicitly; that check is open. **Identical concurrent requests**
(single flight). The application runs coroutines on one asyncio event loop per process
(uvicorn worker, or ``asyncio.run`` in the bot); blocking work goes to worker threads
(``anyio.to_thread``) that do not touch this cache. Callers on the same loop asking for the
same key while a load is running share it: one load, one budget slot. The load runs in its
own task and every caller awaits it through ``asyncio.shield``: a caller that is cancelled
stops waiting, but the load goes on for the others (and its result is still stored), so the
first caller cannot take the result away from the rest; when the load fails, every waiting
caller gets that exception and nothing is stored; if the load task itself is cancelled (for
example the loop is shutting down), waiting callers get ``CancelledError``. A load in
progress is shared only within its own event loop: asyncio tasks belong to one loop, so a
caller on another loop (another thread, or a new ``asyncio.run`` in tests) does its own
load. Stored results are plain immutable values and are served to any loop. A
``threading.Lock`` guards the tables, so concurrent use from several threads is safe; it is
never held while a load runs or a task is created, so an eager task factory
(``asyncio.eager_task_factory``, where a load may finish inside ``create_task``) cannot
deadlock it, and a load that finished that early is never registered as in progress. Keys
are compared, never logged; ``repr`` shows only sizes. Time comes from ``clock``
(``time.monotonic`` by default; tests pass their own), never from the wall clock.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from app.modules.trains.models import StationSearchResult, TripSearchResult

STATIONS_TTL: Final = 600.0  # seconds
STATIONS_MAX: Final = 1000
CONNECTIONS_TTL: Final = 60.0  # seconds
CONNECTIONS_MAX: Final = 300


@dataclass(frozen=True, slots=True)
class _Entry[V]:
    value: V
    received_at: float  # ``clock()`` when the load finished; only for the TTL


@dataclass(frozen=True, slots=True)
class StationKey:
    """Key of a station search: exactly the parameters ``OjpClient.search_stations`` sends.

    ``query`` is the validated text (trimmed) and is compared as it is: whether OJP treats
    case or accents alike is not confirmed, so different spellings are different keys.
    """

    query: str
    language: str  # the OJP language, not the interface language ("ru" searches in "en")
    number_of_results: int


@dataclass(frozen=True, slots=True)
class ConnectionKey:
    """Key of a connection search: exactly the parameters ``OjpClient.search_trips`` sends
    (the request timestamp and the requestor reference are the same for every search and
    are left out).

    ``departure`` is stored as the UTC instant, the form in which it is sent to OJP
    (``DepArrTime``). Aware datetimes that share a ``tzinfo`` compare by wall time and
    ignore ``fold``: in the autumn hour that exists twice, 02:30 Europe/Zurich with
    ``fold=0`` (CEST, 00:30 UTC) and with ``fold=1`` (CET, 01:30 UTC) are equal and hash
    alike although they are an hour apart. Converted to UTC they differ, and one instant
    given in different time zones gives one key. A naive datetime is refused.

    ``DepArrTime`` carries whole seconds (``ojp_requests._utc``: ``%H:%M:%S``, fractions
    dropped), so the key does too: departures that differ only below a second are one
    request to OJP and one key.
    """

    origin_ref: str
    origin_name: str
    destination_ref: str
    destination_name: str
    departure: datetime  # UTC
    language: str  # the OJP language, not the interface language ("ru" searches in "en")
    number_of_results: int

    def __post_init__(self) -> None:
        moment = self.departure
        if not isinstance(moment, datetime) or moment.utcoffset() is None:
            raise ValueError("departure must be a timezone-aware datetime")
        object.__setattr__(self, "departure", moment.astimezone(UTC).replace(microsecond=0))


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


class TrainsCache:
    """The two caches of the train search: station lookups and connection searches.

    One instance per process (built where the ``TrainsService`` is built); keys are made by
    the service from validated parameters.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.stations: TtlCache[StationKey, StationSearchResult] = TtlCache(
            ttl=STATIONS_TTL, max_entries=STATIONS_MAX, clock=clock
        )
        self.connections: TtlCache[ConnectionKey, TripSearchResult] = TtlCache(
            ttl=CONNECTIONS_TTL, max_entries=CONNECTIONS_MAX, clock=clock
        )

    def __repr__(self) -> str:
        return f"TrainsCache(stations={self.stations!r}, connections={self.connections!r})"
