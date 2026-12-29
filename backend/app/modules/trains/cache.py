"""Short-lived in-memory cache of OJP search results (used by
``TrainsService``).

Project decisions:

* **Memory of one process**, no table and no migration. Every process builds its own
  cache: the API (each uvicorn worker) and the bot are separate processes, so they never
  share entries; neither do several workers or replicas. The shared request budget stays
  in PostgreSQL (``budget.py``) and is what keeps the OJP key within its limits — this
  cache only avoids spending it twice on the same question.
* **Lifetime and size:** stations ``STATIONS_TTL`` (10 min), at most ``STATIONS_MAX`` (1000)
  entries; connections ``CONNECTIONS_TTL`` (60 s), at most ``CONNECTIONS_MAX`` (300).
  An entry is valid while its age (time since the result was received) is strictly below
  the TTL; then it is never served again, also not when OJP fails afterwards. A full cache
  first drops expired entries, then the least recently used ones.
* **What is kept** is decided by the caller (``cacheable``): only successful results it
  accepts — the service will refuse results with ``problem_codes``. Exceptions are never
  stored: a failure (provider error, refused or unavailable budget, cancellation) reaches
  the callers of that one request and the next call asks again.
* Short internal storage only: nothing is archived, persisted or published from here. The
  opentransportdata.swiss terms (read on 2026-12-29) allow the data to be processed and
  published, ask for regular updates (5.2) and do not mention caching.

**Identical concurrent requests** (single flight). The application runs coroutines on one
asyncio event loop per process (uvicorn worker, or ``asyncio.run`` in the bot); blocking
work goes to worker threads (``anyio.to_thread``) that do not touch this cache. Callers on
the same loop asking for the same key while a load is running share it: one load, one
budget slot. The load runs in its own task and every caller awaits it through
``asyncio.shield``:

* a caller that is cancelled stops waiting, but the load goes on for the others (and its
  result is still stored), so the first caller cannot take the result away from the rest;
* when the load fails, every waiting caller gets that exception and nothing is stored;
* if the load task itself is cancelled (for example the loop is shutting down), waiting
  callers get ``CancelledError``.

A load in progress is shared only within its own event loop: asyncio tasks belong to one
loop, so a caller on another loop (another thread, or a new ``asyncio.run`` in tests) does
its own load. Stored results are plain immutable values and are served to any loop. A
``threading.Lock`` guards the tables, so concurrent use from several threads is safe; it is
never held while a load runs or a task is created, so an eager task factory
(``asyncio.eager_task_factory``, where a load may finish inside ``create_task``) cannot
deadlock it, and a load that finished that early is never registered as in progress.

The generic ``TtlCache`` lives in ``app.core.ttl_cache`` (moved there unchanged,
shared with the flight estimates cache) and stays importable from here.

Keys are compared, never logged; ``repr`` shows only sizes. Time comes from ``clock``
(``time.monotonic`` by default; tests pass their own), never from the wall clock.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from app.core.ttl_cache import TtlCache
from app.modules.trains.models import StationSearchResult, TripSearchResult

__all__ = ["ConnectionKey", "StationKey", "TrainsCache", "TtlCache"]  # TtlCache: kept here

STATIONS_TTL: Final = 600.0  # seconds
STATIONS_MAX: Final = 1000
CONNECTIONS_TTL: Final = 60.0  # seconds
CONNECTIONS_MAX: Final = 300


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
