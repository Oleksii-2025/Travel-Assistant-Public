"""Train search service: the ONE entry point to OJP for
the Mini App API and the bot.

* **One service, one budget.** ``TrainsService.from_settings`` is the only factory: it
  builds an ``OjpClient`` charged against the shared PostgreSQL budget
  (``PostgresOjpBudget``: 45 requests in any 60 s, 20 000 in any 24 h, all processes).
  Each process (API, bot) gets its instance from its own dependency wiring; the budget is
  common because it lives in the database, and ``OjpClient`` cannot send without it.
  Without trains settings or a database the factory returns ``None`` (trains disabled).
* **Input.** A station query is 1–``MAX_QUERY`` printable characters after trimming;
  station references and names are 1–``MAX_REF`` printable characters (opaque, never
  interpreted); counts are 1..``MAX_RESULTS``; the interface language is mapped to an OJP
  language (``ru`` → ``en``, project decision). Invalid input raises
  ``TrainSearchInputError`` with a fixed ``reason`` **before** any budget is used or any
  request is sent.
* **Time**. Date and time are local Europe/Zurich wall time
  and are never changed silently:
  - a time that does not exist (spring forward, 02:00–02:59) is refused with
    ``nonexistent_local_time`` and ``suggested_local_time`` = the first existing minute
    after the gap (03:00);
  - a time that exists twice (fall back, 02:00–02:59) is the earlier instant (summer
    time), and ``RequestedDeparture`` reports ``ambiguous_time=True`` with the chosen UTC
    offset, next to the time the user entered;
  - any other time is used as entered.
* **Errors** of ``OjpClient`` and of the budget (``ProviderError`` subclasses) pass through
  unchanged.

* **Cache** (project decisions; ``cache.py``). ``from_settings``
  gives the service a ``TrainsCache`` of its own process: identical station searches are
  answered from memory for 10 minutes, identical connection searches for 60 seconds, and
  identical concurrent searches share one request. The key is built from the validated
  parameters that are sent to OJP (``StationKey``, ``ConnectionKey``: departure as the UTC
  instant), so it is checked after the input and before the budget. A cached answer uses
  no budget slot — also while PostgreSQL is down; on a miss the budget is asked as before
  and ``budget_unavailable`` still stops the request. Results with ``problem_codes`` and
  failures are not kept. ``TrainsService(client)`` without ``cache`` does not cache.

Search by arrival time is not offered: the request form is not verified (``ojp_requests``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from typing import Final, Self

import httpx

from app.core.config import ConfigurationError, Feature, Settings
from app.db.session import Database
from app.modules.trains.budget import PostgresOjpBudget
from app.modules.trains.cache import ConnectionKey, StationKey, TrainsCache
from app.modules.trains.models import ZURICH, StationSearchResult, TripSearchResult
from app.modules.trains.providers.ojp import OjpClient
from app.modules.trains.providers.ojp_requests import MAX_RESULTS, OjpRequestError

logger = logging.getLogger(__name__)

MAX_QUERY: Final = 64
MAX_REF: Final = 256
DEFAULT_STATIONS: Final = 10
DEFAULT_CONNECTIONS: Final = 5
# Interface language → OJP text language (OJP has no Russian texts here).
OJP_LANGUAGE: Final = {"de": "de", "fr": "fr", "it": "it", "en": "en", "ru": "en"}


class TrainSearchInputError(ValueError):
    """Invalid search input; ``reason`` is a fixed code, the input is never echoed.

    For ``nonexistent_local_time`` ``suggested_local_time`` is the first existing local
    time after the gap (same date), for the interface to offer.
    """

    def __init__(self, reason: str, *, suggested_local_time: clock_time | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.suggested_local_time = suggested_local_time


@dataclass(frozen=True, slots=True)
class RequestedDeparture:
    """How the user's local date and time were understood (for the API and interface)."""

    local_date: date  # as entered
    local_time: clock_time  # as entered
    departure: datetime  # the instant searched, aware, Europe/Zurich
    utc_offset: timedelta  # offset of ``departure`` (+01:00 CET / +02:00 CEST)
    ambiguous_time: bool  # the wall time exists twice; the earlier instant was chosen


@dataclass(frozen=True, slots=True)
class ConnectionSearch:
    """A connection search result together with the departure it was made for."""

    requested: RequestedDeparture
    result: TripSearchResult


class TrainsService:
    """Station and connection search through ``OjpClient`` (and so the shared budget)."""

    def __init__(self, client: OjpClient, *, cache: TrainsCache | None = None) -> None:
        self._client = client
        self._cache = cache

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        database: Database | None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> TrainsService | None:
        """The service with the PostgreSQL budget, or ``None`` if trains are unavailable."""
        if database is None:
            logger.warning("Train search is disabled: the request budget needs DATABASE_URL")
            return None
        try:
            settings.require(Feature.TRAINS)
        except ConfigurationError as exc:  # names variables, never values
            logger.warning("Train search is disabled: %s", exc)
            return None
        client = OjpClient.from_settings(
            settings, budget=PostgresOjpBudget(database), transport=transport
        )
        return cls(client, cache=TrainsCache()) if client is not None else None

    def __repr__(self) -> str:
        return "TrainsService()"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def search_stations(
        self, query: str, *, language: str, limit: int = DEFAULT_STATIONS
    ) -> StationSearchResult:
        text = _text(query, MAX_QUERY, "invalid_query")
        ojp_language = _language(language)
        count = _count(limit)
        key = StationKey(query=text, language=ojp_language, number_of_results=count)

        async def load() -> StationSearchResult:
            found = await self._client.search_stations(
                key.query, language=key.language, number_of_results=key.number_of_results
            )
            return _first_stations(found, key.number_of_results)

        try:
            if self._cache is None:
                return await load()
            return await self._cache.stations.get_or_load(key, load, cacheable=_complete)
        except OjpRequestError:  # pragma: no cover - the checks above are stricter
            raise TrainSearchInputError("invalid_parameters") from None

    async def search_connections(
        self,
        *,
        origin_ref: str,
        origin_name: str,
        destination_ref: str,
        destination_name: str,
        local_date: date,
        local_time: clock_time,
        language: str,
        limit: int = DEFAULT_CONNECTIONS,
    ) -> ConnectionSearch:
        origin = _text(origin_ref, MAX_REF, "invalid_station")
        destination = _text(destination_ref, MAX_REF, "invalid_station")
        if origin == destination:
            raise TrainSearchInputError("same_station")
        origin_label = _text(origin_name, MAX_REF, "invalid_station")
        destination_label = _text(destination_name, MAX_REF, "invalid_station")
        requested = zurich_departure(local_date, local_time)
        ojp_language = _language(language)
        count = _count(limit)
        key = ConnectionKey(
            origin_ref=origin,
            origin_name=origin_label,
            destination_ref=destination,
            destination_name=destination_label,
            departure=requested.departure,
            language=ojp_language,
            number_of_results=count,
        )

        async def load() -> TripSearchResult:
            found = await self._client.search_trips(
                origin_ref=key.origin_ref,
                origin_name=key.origin_name,
                destination_ref=key.destination_ref,
                destination_name=key.destination_name,
                departure=requested.departure,
                language=key.language,
                number_of_results=key.number_of_results,
            )
            return _first_connections(found, key.number_of_results, requested.departure)

        try:
            if self._cache is None:
                result = await load()
            else:
                result = await self._cache.connections.get_or_load(key, load, cacheable=_complete)
        except OjpRequestError:  # pragma: no cover - the checks above are stricter
            raise TrainSearchInputError("invalid_parameters") from None
        return ConnectionSearch(requested=requested, result=result)


def _first_stations(result: StationSearchResult, count: int) -> StationSearchResult:
    """At most ``count`` stations, in the order OJP sent them.

    OJP may return more than ``NumberOfResults`` (seen live: 6 for 5); the
    other fields describe the whole response and stay as they are.
    """
    if len(result.stations) <= count:
        return result
    return replace(result, stations=result.stations[:count])


def _first_connections(
    result: TripSearchResult, count: int, departure: datetime
) -> TripSearchResult:
    """At most ``count`` connections, in the order OJP sent them.

    ``NumberOfResults`` is the number of connections, not of changes, and not a strict
    limit: OJP returns more when its search ranks them equally (seen:
    4, 6 and 11 for 3, 5 and 10). Those leaving before the asked ``departure`` are the first
    to go, then the last ones. The other fields describe the whole response.
    """
    found = result.connections
    if len(found) <= count:
        return result
    on_time = [index for index, item in enumerate(found) if item.start_time >= departure]
    early = [index for index, item in enumerate(found) if item.start_time < departure]
    kept = sorted((on_time + early[::-1])[:count])
    return replace(result, connections=tuple(found[index] for index in kept))


def _complete(result: StationSearchResult | TripSearchResult) -> bool:
    """Only answers OJP gave without reporting a problem are kept."""
    return not result.problem_codes


def zurich_departure(local_date: date, local_time: clock_time) -> RequestedDeparture:
    """Understand a local Europe/Zurich date and time (see the module notes)."""
    if type(local_date) is not date or not isinstance(local_time, clock_time):
        raise TrainSearchInputError("invalid_datetime")
    if local_time.tzinfo is not None:
        raise TrainSearchInputError("invalid_datetime")
    wall = datetime.combine(local_date, local_time)
    earlier = wall.replace(tzinfo=ZURICH, fold=0)
    try:
        exists = _exists(wall, earlier)
    except OverflowError:
        # The instant lies outside the range datetime can hold in UTC (the first minutes of
        # 0001-01-01, local mean time +00:34:08): it cannot be searched or sent to OJP.
        raise TrainSearchInputError("invalid_datetime") from None
    if not exists:
        raise TrainSearchInputError("nonexistent_local_time", suggested_local_time=_after_gap(wall))
    later = wall.replace(tzinfo=ZURICH, fold=1)
    offset = earlier.utcoffset()
    if offset is None:  # pragma: no cover - ZoneInfo always gives an offset
        raise TrainSearchInputError("invalid_datetime")
    return RequestedDeparture(
        local_date=local_date,
        local_time=local_time,
        departure=earlier,
        utc_offset=offset,
        ambiguous_time=later.utcoffset() != offset,
    )


def _exists(wall: datetime, moment: datetime) -> bool:
    return moment.astimezone(UTC).astimezone(ZURICH).replace(tzinfo=None) == wall


def _after_gap(wall: datetime) -> clock_time | None:
    """The first existing whole minute after ``wall`` on the same date (gaps last < 24 h)."""
    start = wall.replace(second=0, microsecond=0)
    for minutes in range(1, 24 * 60):
        candidate = start + timedelta(minutes=minutes)
        if candidate.date() != wall.date():
            return None  # pragma: no cover - no gap reaches midnight in Europe/Zurich
        if _exists(candidate, candidate.replace(tzinfo=ZURICH, fold=0)):
            return candidate.time()
    return None  # pragma: no cover


def _text(value: object, max_length: int, reason: str) -> str:
    if not isinstance(value, str):
        raise TrainSearchInputError(reason)
    value = value.strip()
    if not value or len(value) > max_length or not value.isprintable():
        raise TrainSearchInputError(reason)
    return value


def _language(value: object) -> str:
    if not isinstance(value, str) or value not in OJP_LANGUAGE:
        raise TrainSearchInputError("invalid_language")
    return OJP_LANGUAGE[value]


def _count(value: object) -> int:
    if type(value) is not int or not 1 <= value <= MAX_RESULTS:
        raise TrainSearchInputError("invalid_limit")
    return value
