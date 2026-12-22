"""Cached flight observations from Travelpayouts GraphQL.

Separate from ``FlightsService`` (``month-matrix`` estimates), which stays unchanged: its
own switch (``FLIGHT_OBSERVATIONS_ENABLED``, off by default), its own client and its own
request budget. There is no fallback between the two sources.

* **Cache and single flight**: one ``TtlCache`` (``app.core.ttl_cache``) by market and
  query; ``get_or_load`` already shares one load between identical concurrent callers and
  never stores an error, so no second mechanism exists here. The cache keeps the record
  set as read; the normalization (freshness included) runs on every call with the
  caller's ``now``, so a cached answer never makes an observation look younger.
* **Request budget**: GraphQL has its own provider limit (60 requests a
  minute per partner account). ``from_settings`` — the only factory of the client and of
  the budget — builds ``PostgresGraphqlBudget`` (48 / 60 s, tables of migration 0006)
  over the database; without a database no service is built (the endpoint answers 503).
  The budget is taken inside the client before every HTTP request, so a cache hit or a
  shared single-flight load costs no slot, and a refused or failed request is not
  cached: the next call asks the budget again. The ``month-matrix`` budget is never used
  for GraphQL.
* **Amounts policy** (``FLIGHT_AMOUNTS_POLICY``) applies as for the estimates: ``hidden``
  (the default) sends no amount, no observation time and no freshness class; ``t1t2-v1``
  sends them for t1/t2 observations (older ones are already left out).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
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
from app.modules.flights.budget import FlightsRequestBudget
from app.modules.flights.graphql_budget import PostgresGraphqlBudget
from app.modules.flights.graphql_client import TravelpayoutsGraphqlClient
from app.modules.flights.graphql_normalize import (
    CityOf,
    ObservationResult,
    no_city,
    normalize_observations,
)
from app.modules.flights.graphql_schemas import GqlAnswer, ObservationsQuery
from app.modules.flights.markets import ACCEPTED_MARKETS, is_accepted_market

logger = logging.getLogger(__name__)

OBSERVATIONS_TTL: Final = 600.0  # seconds an answer is reused (as the estimates)
OBSERVATIONS_MAX: Final = 500


class FlightObservationsService:
    """GraphQL observations through one ``TravelpayoutsGraphqlClient`` (one market)."""

    def __init__(
        self,
        client: TravelpayoutsGraphqlClient,
        *,
        amounts_policy: FlightAmountsPolicy = FLIGHT_AMOUNTS_HIDDEN,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._amounts_policy: FlightAmountsPolicy = amounts_policy
        self._cache: TtlCache[tuple[str, ObservationsQuery], GqlAnswer] = TtlCache(
            ttl=OBSERVATIONS_TTL, max_entries=OBSERVATIONS_MAX, clock=clock
        )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        database: Database | None = None,
        *,
        budget: FlightsRequestBudget | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> FlightObservationsService | None:
        """The service, or ``None``: switched off, no database (no budget), or no usable
        token or market. The budget is ``PostgresGraphqlBudget`` over ``database``;
        ``budget`` replaces it in tests only (never the ``month-matrix`` budget)."""
        if not settings.flight_observations_enabled:
            return None
        if budget is None:
            if database is None:
                logger.warning(
                    "Flight observations are disabled: the request budget needs DATABASE_URL"
                )
                return None
            budget = PostgresGraphqlBudget(database)
        try:
            settings.require(Feature.FLIGHTS)  # TRAVELPAYOUTS_API_TOKEN; names, never values
            token, market = settings.travelpayouts_api_token, settings.travelpayouts_market
            if token is None:  # pragma: no cover - require() checked it
                raise ConfigurationError("Feature 'flights' requires: TRAVELPAYOUTS_API_TOKEN")
            if market is None:
                raise ConfigurationError("Feature 'flights' requires: TRAVELPAYOUTS_MARKET")
            if not is_accepted_market(market, ACCEPTED_MARKETS):
                raise ConfigurationError("TRAVELPAYOUTS_MARKET is not an accepted value")
            client = TravelpayoutsGraphqlClient(
                token, market=market, budget=budget, transport=transport
            )
        except ConfigurationError as exc:
            logger.warning("Flight observations are disabled: %s", exc)
            return None
        return cls(client, amounts_policy=settings.flight_amounts_policy, clock=clock)

    def __repr__(self) -> str:
        return "FlightObservationsService()"

    @property
    def amounts_shown(self) -> bool:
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

    async def observations(
        self, query: ObservationsQuery, *, now: datetime, city_of: CityOf = no_city
    ) -> ObservationResult:
        """The observations for ``query`` seen at ``now`` (aware), the policy applied.
        ``city_of``: the places catalog's city of an airport (``graphql_normalize``)."""
        if not isinstance(query, ObservationsQuery):
            raise TypeError("query must be an ObservationsQuery")
        answer = await self._cache.get_or_load(
            (self.market, query), lambda: self._client.prices(query)
        )
        result = normalize_observations(answer, query, now, city_of)
        return apply_amounts_policy(result, shown=self.amounts_shown)


def apply_amounts_policy(result: ObservationResult, *, shown: bool) -> ObservationResult:
    """``shown`` not exactly ``True``: no amount, observation time or class is kept."""
    if shown is True:
        return result
    return replace(
        result,
        observations=tuple(
            replace(item, amount=None, found_at=None, freshness=None)
            for item in result.observations
        ),
    )
