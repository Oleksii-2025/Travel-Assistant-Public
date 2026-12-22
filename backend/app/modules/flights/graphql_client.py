"""HTTP client for Travelpayouts GraphQL: one POST per query, no retry.

* ``POST GRAPHQL_URL`` with a JSON body ``{"query": ..., "variables": ...}``. The token
  goes only in ``X-Access-Token`` (never in the URL, the body, a log or an exception).
* The same HTTP rules as the ``month-matrix`` client (``client.py``, reused, not copied):
  15 s / 5 s timeouts, no redirects (3xx → 502), 1 MiB answer limit, 401/403 → auth
  error, 429 → shared pause (``Retry-After`` and ``X-Rate-Limit-Reset`` parsed by
  ``parse_retry_after`` / ``parse_delay_seconds``), 5xx → unavailable, other → bad answer.
* GraphQL errors: a non-empty ``errors`` list refuses the answer even with HTTP 200 and
  partial ``data`` (``ProviderBadResponse("graphql_errors")``); their text is never read.
* **Its own request budget.** GraphQL has its own limit (60 requests a minute per partner
  account), so it never shares the ``month-matrix`` budget: the
  ``budget`` given here must be a separate one (``acquire`` before sending, ``pause``
  after a 429). Without one the client cannot be built.
"""

from __future__ import annotations

import json
import logging
from typing import Self

import httpx
from pydantic import SecretStr

from app.core.config import ConfigurationError
from app.core.errors import (
    ProviderBadResponse,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.modules.flights.budget import FlightsRequestBudget
from app.modules.flights.client import (
    PROVIDER,
    TIMEOUT,
    USER_AGENT,
    _check_status,
    _Http429,
    _read_limited,
    _reject_constant,
)
from app.modules.flights.graphql_schemas import (
    GRAPHQL_URL,
    GqlAnswer,
    GraphqlFormatError,
    ObservationsQuery,
    parse_answer,
    query_document,
)
from app.modules.flights.markets import ACCEPTED_MARKETS, is_accepted_market

logger = logging.getLogger(__name__)


class TravelpayoutsGraphqlClient:
    """Sends GraphQL ``prices_one_way`` / ``prices_round_trip`` queries for one market."""

    def __init__(
        self,
        api_token: SecretStr,
        *,
        market: str,
        budget: FlightsRequestBudget,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        token = api_token.get_secret_value() if isinstance(api_token, SecretStr) else None
        if not token or not all(33 <= ord(char) <= 126 for char in token):
            raise ConfigurationError("TRAVELPAYOUTS_API_TOKEN is missing or invalid")
        if not is_accepted_market(market, ACCEPTED_MARKETS):
            raise ConfigurationError("Travelpayouts market is missing or not an accepted value")
        if not callable(getattr(budget, "acquire", None)) or not callable(
            getattr(budget, "pause", None)
        ):
            raise ConfigurationError("Travelpayouts GraphQL client needs its request budget")
        self._budget = budget
        self._token = SecretStr(token)
        self._market: str = market
        self._http = httpx.AsyncClient(
            transport=transport,
            timeout=TIMEOUT,
            follow_redirects=False,
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )

    def __repr__(self) -> str:
        return "TravelpayoutsGraphqlClient()"

    @property
    def market(self) -> str:
        return self._market

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def is_closed(self) -> bool:
        return self._http.is_closed

    async def prices(self, query: ObservationsQuery) -> GqlAnswer:
        """One request; the readable records, or a ``ProviderError``."""
        if not isinstance(query, ObservationsQuery):
            raise TypeError("query must be an ObservationsQuery")
        payload = json.dumps(
            {
                "query": query_document(query.trip_type, self._market),
                "variables": query.variables(),
            },
            separators=(",", ":"),
        ).encode("utf-8")
        await self._budget.acquire()  # refused → raises; nothing is sent
        try:
            try:
                body = await self._exchange(payload)
            except _Http429 as exc:
                error = await self._paused(exc)
                raise error from error.__cause__
            answer = _parse(body)
        except ProviderError as exc:
            logger.warning(
                "Travelpayouts GraphQL request failed: %s (%s)", type(exc).__name__, exc.reason
            )
            raise
        if answer.rejected_records:
            _log_rejected(answer.rejected_by, answer.received_records)
        return answer

    async def _paused(self, exc: _Http429) -> ProviderError:
        """After a 429 (never retried): the shared pause recorded → ``ProviderRateLimited``
        with its seconds; not recorded → fail closed (``pause_unavailable``)."""
        try:
            seconds = await self._budget.pause(exc.retry_after_hint, exc.rate_limit_reset)
        except Exception as failure:  # noqa: BLE001 - any failure must fail closed
            logger.warning(
                "Travelpayouts GraphQL HTTP 429: pause not recorded (%s); request refused",
                type(failure).__name__,
            )
            error = ProviderUnavailable(PROVIDER, "pause_unavailable")
            error.__cause__ = ProviderRateLimited(PROVIDER, exc.reason)
            return error
        return ProviderRateLimited(PROVIDER, exc.reason, seconds)

    async def _exchange(self, payload: bytes) -> bytes:
        headers = {"X-Access-Token": self._token.get_secret_value()}
        try:
            async with self._http.stream(
                "POST", GRAPHQL_URL, content=payload, headers=headers
            ) as response:
                _check_status(response)
                return await _read_limited(response)
        except httpx.TimeoutException:
            raise ProviderTimeout(PROVIDER, "timeout") from None
        except httpx.DecodingError:
            raise ProviderBadResponse(PROVIDER, "undecodable_body") from None
        except httpx.TransportError:
            raise ProviderUnavailable(PROVIDER, "network") from None


def _parse(body: bytes) -> GqlAnswer:
    try:
        decoded = json.loads(body, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise ProviderBadResponse(PROVIDER, "invalid_json") from None
    try:
        return parse_answer(decoded)
    except GraphqlFormatError as exc:
        if exc.rejected_by:  # not one record could be read
            _log_rejected(exc.rejected_by, sum(count for _, count in exc.rejected_by))
        raise ProviderBadResponse(PROVIDER, exc.reason) from None


def _log_rejected(rejected_by: tuple[tuple[str, int], ...], received: int) -> None:
    # Field names and counts only (e.g. "departure_at=3"): never a value.
    logger.warning(
        "Travelpayouts GraphQL: %d record(s) could not be read (of %d): %s",
        sum(count for _, count in rejected_by),
        received,
        ", ".join(f"{name}={count}" for name, count in rejected_by),
    )
