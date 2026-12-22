"""Flights service: the ONE entry point to Travelpayouts.

* **One factory.** ``FlightsService.from_settings`` is the only place in the application
  where a ``TravelpayoutsClient`` is created (``tests/test_flights_architecture.py``). It
  takes everything from the given ``Settings``; it never reads ``.env`` or the environment
  itself, sends no request and retries nothing.
* **Shared budget.** The client is built with the PostgreSQL request budget
  (``PostgresTravelpayoutsBudget``: 240 requests in any 60 s for every process, a shared
  pause after a 429). Without a database there is no service (flights unavailable): no
  client can send outside the budget. Tests pass their own ``budget``.
* **Single flight.** Identical concurrent ``month-matrix`` requests of one
  process (same query, same event loop) share ONE provider request: the first caller
  starts it, the others wait for the same result or the same error. The entry is removed
  as soon as the request ends, so nothing is kept afterwards (this is not a cache); a
  later identical request asks again (and takes a budget slot again). Requests for
  different days of the same month have the same query and are shared too: the
  normalization of each caller is its own. Not a replacement for the shared budget.
* **Estimates cache (in memory).** A successful ``month-matrix`` answer is
  kept for ``ESTIMATES_TTL`` (10 min) in the memory of this process, at most
  ``ESTIMATES_MAX`` (500) answers, in the shared ``app.core.ttl_cache.TtlCache`` (the
  mechanism of the train search; expired first, then least recently used). The key is the
  market and the whole ``MonthMatrixQuery`` (route, month, currency, one way, limit):
  exactly what is sent, so different routes or months never share an answer. Passengers
  and the cabin are not part of the request (the answer is for one adult, economy;
  business and round trips are answered without any request), so they are not part of
  the key. The raw answer is stored; normalization (with the caller's ``today``) and the
  amounts policy run on every call. Errors are never stored. A cache hit takes no budget
  slot and sends nothing. No table and no migration: each process has its own cache (the
  API runs one process; the bot does not use flights); the shared budget in PostgreSQL
  still bounds requests across processes. The figures stay cached observations of
  Travelpayouts (``cached_estimate``): being kept here for up to 10 more minutes adds to
  their unknown age and never makes them current.
* **Required settings.** ``Feature.FLIGHTS`` (``TRAVELPAYOUTS_API_TOKEN``, unchanged) and
  ``TRAVELPAYOUTS_MARKET``: exactly one market, no default, no automatic choice, no
  fallback. The value is passed to the client unchanged and must be in
  ``ACCEPTED_MARKETS``, which holds only the project's market ``ch``
  (``markets.py``); any other value means no service.
* Missing or invalid settings → ``None`` (flights unavailable) and one warning that names
  variables, never values. The token never reaches a log, an error or ``repr``.
* Used by ``POST /api/v1/flights/estimates`` (``router.py``) through
  ``estimate`` only; ``create_app`` builds the service only while ``FLIGHTS_ENABLED`` is on
  (off by default) and closes it on shutdown. The Mini App uses it through that endpoint
  (behind ``VITE_FLIGHTS_ENABLED``); the bot does not. An estimate is a cached figure
  (``cached_estimate``), not a live price.
* **Amounts policy.** ``FLIGHT_AMOUNTS_POLICY``, independent of
  ``FLIGHTS_ENABLED``, is applied here, in ``estimate``, after the normalization and before
  the result leaves the service: unless it is exactly ``t1t2-v1``, every ``amount``
  (``selected`` and ``other_dates``) is ``None``, so no consumer of the service — the
  router or a future one — can get an amount. Dates, changes, counts and the reason of
  an unsupported mode are kept. The default and the meaning of any other value is
  ``hidden``; a service built without a policy hides the amounts too.
* **T1/T2.** ``t1t2-v1`` never keeps an amount as such: each day is
  classified by its ``found_at`` against ``now``, the backend's time given by the caller
  (``freshness.classify_freshness``). Only ``t1`` (age ≤ 24 h) and ``t2`` (≤ 72 h) keep
  the amount, with their class and ``found_at``; ``expired``, ``future`` and ``unknown``
  (no ``found_at``, no ``now``) lose the amount and ``found_at``. ``actual`` is never
  used. The classification runs on every call, also for an answer reused from the
  cache, so the cache never makes an observation younger. ``hidden`` drops every
  amount, class and ``found_at``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from typing import Final, Self

import httpx

from app.core.config import (
    FLIGHT_AMOUNTS_HIDDEN,
    FLIGHT_AMOUNTS_T1T2_V1,
    ConfigurationError,
    Feature,
    FlightAmountsPolicy,
    Settings,
)
from app.core.ttl_cache import TtlCache
from app.db.session import Database
from app.modules.flights.budget import FlightsRequestBudget, PostgresTravelpayoutsBudget
from app.modules.flights.client import MonthMatrixResult, TravelpayoutsClient
from app.modules.flights.freshness import classify_freshness
from app.modules.flights.markets import ACCEPTED_MARKETS, is_accepted_market
from app.modules.flights.normalize import (
    Cabin,
    DayEstimate,
    FlightEstimate,
    normalize_month_matrix,
    unsupported_estimate,
    unsupported_reason,
)
from app.modules.flights.schemas import MAX_LIMIT, MonthMatrixQuery

logger = logging.getLogger(__name__)

ESTIMATES_TTL: Final = 600.0  # seconds a successful month-matrix answer is reused
ESTIMATES_MAX: Final = 500  # answers kept at most (about a few kilobytes each)


class FlightsService:
    """``month-matrix`` lookups through one ``TravelpayoutsClient`` (one market)."""

    def __init__(
        self,
        client: TravelpayoutsClient,
        *,
        amounts_policy: FlightAmountsPolicy = FLIGHT_AMOUNTS_HIDDEN,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._amounts_policy: FlightAmountsPolicy = amounts_policy
        # Estimates cache: successful answers by market and query.
        self._cache: TtlCache[tuple[str, MonthMatrixQuery], MonthMatrixResult] = TtlCache(
            ttl=ESTIMATES_TTL, max_entries=ESTIMATES_MAX, clock=clock
        )
        # Single flight: requests in progress only, keyed by event loop and query.
        self._in_flight: dict[
            tuple[asyncio.AbstractEventLoop, MonthMatrixQuery], asyncio.Task[MonthMatrixResult]
        ] = {}

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        database: Database | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        budget: FlightsRequestBudget | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> FlightsService | None:
        """The service, or ``None`` if flights cannot be configured from ``settings``.

        The request budget is the shared PostgreSQL one over ``database``; ``budget``
        replaces it in tests only. Neither → ``None`` (nothing may be sent unbudgeted).
        ``clock`` measures the estimates cache lifetime (monotonic; tests pass their own).
        """
        if budget is None:
            if database is None:
                logger.warning("Flight search is disabled: the request budget needs DATABASE_URL")
                return None
            budget = PostgresTravelpayoutsBudget(database)
        try:
            settings.require(Feature.FLIGHTS)  # TRAVELPAYOUTS_API_TOKEN; names, never values
            token, market = settings.travelpayouts_api_token, settings.travelpayouts_market
            if token is None:  # pragma: no cover - require() checked it
                raise ConfigurationError("Feature 'flights' requires: TRAVELPAYOUTS_API_TOKEN")
            if market is None:
                raise ConfigurationError("Feature 'flights' requires: TRAVELPAYOUTS_MARKET")
            if not is_accepted_market(market, ACCEPTED_MARKETS):
                raise ConfigurationError("TRAVELPAYOUTS_MARKET is not an accepted value")
            client = TravelpayoutsClient(
                token,
                market=market,
                budget=budget,
                transport=transport,
            )
        except ConfigurationError as exc:  # names variables, never values
            logger.warning("Flight search is disabled: %s", exc)
            return None
        return cls(client, amounts_policy=settings.flight_amounts_policy, clock=clock)

    def __repr__(self) -> str:
        return "FlightsService()"

    @property
    def amounts_shown(self) -> bool:
        """Whether ``estimate`` keeps the amounts (only with ``t1t2-v1``)."""
        return self._amounts_policy == FLIGHT_AMOUNTS_T1T2_V1

    @property
    def market(self) -> str:
        return self._client.market

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _month_matrix(self, query: MonthMatrixQuery) -> MonthMatrixResult:
        """One ``month-matrix`` request for the configured market (no retry, no cache).

        Private: the raw answer still carries ``value`` and every other
        provider field, and the amounts policy is not applied here. Only ``estimate`` (and
        the tests of this module) use it; everything else goes through ``estimate``
        (``tests/test_flights_api.py``). Being private is not the protection itself: that
        is ``FLIGHT_AMOUNTS_POLICY`` in ``estimate``.
        """
        return await self._client.month_matrix(query)

    async def _month_matrix_shared(self, query: MonthMatrixQuery) -> MonthMatrixResult:
        """``_month_matrix`` with single flight (module notes).

        The provider request runs in its own task, so a caller that is cancelled (its
        client went away) does not cancel it for the others; ``shield`` keeps it running.
        """
        key = (asyncio.get_running_loop(), query)
        task = self._in_flight.get(key)
        if task is None:
            task = asyncio.ensure_future(self._month_matrix(query))
            self._in_flight[key] = task
            task.add_done_callback(lambda done, key=key: self._release(key, done))
        return await asyncio.shield(task)

    async def _month_matrix_cached(self, query: MonthMatrixQuery) -> MonthMatrixResult:
        """``_month_matrix_shared`` behind the estimates cache (module notes): a valid
        stored answer for this market and query, or one shared provider request whose
        successful answer is stored. Errors are never stored."""
        return await self._cache.get_or_load(
            (self.market, query), lambda: self._month_matrix_shared(query)
        )

    def _release(
        self,
        key: tuple[asyncio.AbstractEventLoop, MonthMatrixQuery],
        done: asyncio.Task[MonthMatrixResult],
    ) -> None:
        """Drop the finished request, so nothing outlives it; its exception is marked as
        retrieved (every waiter gets it from ``await``; none may be left)."""
        if self._in_flight.get(key) is done:
            del self._in_flight[key]
        if not done.cancelled():
            done.exception()

    async def estimate(
        self,
        *,
        origin: str,
        destination: str,
        selected_date: date,
        cabin: Cabin,
        one_way: bool,
        today: date,
        now: datetime | None = None,
    ) -> FlightEstimate:
        """The cached estimate for ``selected_date`` (``normalize.py``).

        An unsupported mode (business, round trip) is answered without any request.
        Otherwise exactly one ``month-matrix`` request for the month of ``selected_date``
        (one way, CHF, up to 31 days; no ``trip_duration``, no neighbouring month, no
        retry; identical requests in progress share it; a successful answer is
        reused for ``ESTIMATES_TTL``), then the pure
        normalization. ``today`` is the caller's reference day in
        Europe/Zurich: other days outside ``[today, today + 365 days]`` are left out.
        Invalid route codes or date raise ``MonthMatrixQueryError`` before any request;
        provider errors propagate unchanged. The amounts policy is applied last, on every
        path (``apply_amounts_policy``), with ``now``: the backend's current time (aware),
        against which ``t1t2-v1`` classifies each ``found_at``; without it no amount is
        kept.
        """
        if type(selected_date) is not date:
            raise TypeError("selected_date must be a date")
        reason = unsupported_reason(cabin, one_way)
        if reason is not None:
            return self._with_policy(unsupported_estimate(selected_date, reason), now)
        query = MonthMatrixQuery(
            origin=origin,
            destination=destination,
            month=selected_date.replace(day=1),
            currency="CHF",
            one_way=True,
            limit=MAX_LIMIT,
        )
        result = await self._month_matrix_cached(query)
        estimate = normalize_month_matrix(result, selected_date, cabin, one_way, today=today)
        return self._with_policy(estimate, now)

    def _with_policy(self, estimate: FlightEstimate, now: datetime | None) -> FlightEstimate:
        return apply_amounts_policy(estimate, shown=self.amounts_shown, now=now)


def apply_amounts_policy(
    estimate: FlightEstimate, *, shown: bool, now: datetime | None = None
) -> FlightEstimate:
    """A copy of ``estimate`` with the amounts the policy allows.

    ``shown`` not exactly ``True`` (``hidden``): every ``amount``, ``found_at`` and
    ``freshness`` is ``None``. ``shown is True`` (``t1t2-v1``): each day keeps its amount
    only if ``classify_freshness(found_at, now)`` is ``t1`` or ``t2`` (then with that
    class); any other day is hidden the same way. Dates, changes and the reason of an
    unsupported mode are kept."""
    if shown is True:
        keep = _classified
    else:
        keep = _hidden_at
    return replace(
        estimate,
        selected=keep(estimate.selected, now) if estimate.selected is not None else None,
        other_dates=tuple(keep(day, now) for day in estimate.other_dates),
    )


def _hidden(day: DayEstimate) -> DayEstimate:
    return replace(day, amount=None, found_at=None, freshness=None)


def _hidden_at(day: DayEstimate, _now: datetime | None) -> DayEstimate:
    return _hidden(day)


def _classified(day: DayEstimate, now: datetime | None) -> DayEstimate:
    if day.amount is None:
        return _hidden(day)
    freshness = classify_freshness(day.found_at, now)
    if freshness == "t1" or freshness == "t2":
        return replace(day, freshness=freshness)
    return _hidden(day)
