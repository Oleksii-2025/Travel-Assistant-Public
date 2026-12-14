"""Flights service: the ONE entry point to Travelpayouts. **One factory.**
``FlightsService.from_settings`` is the only place in the application where a
``TravelpayoutsClient`` is created (``tests/test_flights_architecture.py``). It takes
everything from the given ``Settings``; it never reads ``.env`` or the environment itself,
sends no request and retries nothing. **Required settings.** ``Feature.FLIGHTS``
(``TRAVELPAYOUTS_API_TOKEN``, unchanged) and ``TRAVELPAYOUTS_MARKET``: exactly one market,
no default, no automatic choice, no fallback. Missing or invalid settings → ``None``
(flights unavailable) and one warning that names variables, never values. The token never
reaches a log, an error or ``repr``. Used by ``POST /api/v1/flights/estimates``
(``router.py``) through ``estimate`` only; ``create_app`` builds the service only while
``FLIGHTS_ENABLED`` is on (off by default) and closes it on shutdown. **Amounts policy.**
``FLIGHT_AMOUNTS_POLICY``, independent of ``FLIGHTS_ENABLED``, is applied here, in
``estimate``, after the normalization and before the result leaves the service: unless it is
exactly ``t1t2-v1``, every ``amount`` (``selected`` and ``other_dates``) is ``None``, so no
consumer of the service — the router or a future one — can get an amount. Dates, changes,
counts and the reason of an unsupported mode are kept. The default and the meaning of any
other value is ``hidden``; a service built without a policy hides the amounts too.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date
from typing import Self

import httpx

from app.core.config import (
    FLIGHT_AMOUNTS_HIDDEN,
    FLIGHT_AMOUNTS_T1T2_V1,
    ConfigurationError,
    Feature,
    FlightAmountsPolicy,
    Settings,
)
from app.modules.flights.client import MonthMatrixResult, TravelpayoutsClient
from app.modules.flights.markets import OBSERVED_MARKETS, is_accepted_market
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


class FlightsService:
    """``month-matrix`` lookups through one ``TravelpayoutsClient`` (one market)."""

    def __init__(
        self,
        client: TravelpayoutsClient,
        *,
        amounts_policy: FlightAmountsPolicy = FLIGHT_AMOUNTS_HIDDEN,
    ) -> None:
        self._client = client
        self._amounts_policy: FlightAmountsPolicy = amounts_policy

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> FlightsService | None:
        """The service, or ``None`` if flights cannot be configured from ``settings``."""
        try:
            settings.require(Feature.FLIGHTS)  # TRAVELPAYOUTS_API_TOKEN; names, never values
            token, market = settings.travelpayouts_api_token, settings.travelpayouts_market
            if token is None:  # pragma: no cover - require() checked it
                raise ConfigurationError("Feature 'flights' requires: TRAVELPAYOUTS_API_TOKEN")
            if market is None:
                raise ConfigurationError("Feature 'flights' requires: TRAVELPAYOUTS_MARKET")
            if not is_accepted_market(market, OBSERVED_MARKETS):
                raise ConfigurationError("TRAVELPAYOUTS_MARKET is not an accepted value")
            client = TravelpayoutsClient(token, market=market, transport=transport)
        except ConfigurationError as exc:  # names variables, never values
            logger.warning("Flight search is disabled: %s", exc)
            return None
        return cls(client, amounts_policy=settings.flight_amounts_policy)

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

    async def estimate(
        self,
        *,
        origin: str,
        destination: str,
        selected_date: date,
        cabin: Cabin,
        one_way: bool,
        today: date,
    ) -> FlightEstimate:
        """The cached estimate for ``selected_date`` (``normalize.py``). An unsupported mode
        (business, round trip) is answered without any request. ``today`` is the caller's
        reference day in Europe/Zurich: other days outside ``[today, today + 365 days]`` are
        left out. Invalid route codes or date raise ``MonthMatrixQueryError`` before any
        request; provider errors propagate unchanged."""
        if type(selected_date) is not date:
            raise TypeError("selected_date must be a date")
        reason = unsupported_reason(cabin, one_way)
        if reason is not None:
            return self._with_policy(unsupported_estimate(selected_date, reason))
        query = MonthMatrixQuery(
            origin=origin,
            destination=destination,
            month=selected_date.replace(day=1),
            currency="CHF",
            one_way=True,
            limit=MAX_LIMIT,
        )
        result = await self._month_matrix(query)
        estimate = normalize_month_matrix(result, selected_date, cabin, one_way, today=today)
        return self._with_policy(estimate)

    def _with_policy(self, estimate: FlightEstimate) -> FlightEstimate:
        return apply_amounts_policy(estimate, shown=self.amounts_shown)


def apply_amounts_policy(estimate: FlightEstimate, *, shown: bool) -> FlightEstimate:
    if shown is True:
        return estimate
    return replace(
        estimate,
        selected=_hidden(estimate.selected) if estimate.selected is not None else None,
        other_dates=tuple(_hidden(day) for day in estimate.other_dates),
    )


def _hidden(day: DayEstimate) -> DayEstimate:
    return replace(day, amount=None)
