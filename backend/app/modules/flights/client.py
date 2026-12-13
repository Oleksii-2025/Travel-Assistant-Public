"""HTTP client of Travelpayouts Data API ``GET /v2/prices/month-matrix``. **Token** — only
in the ``X-Access-Token`` header (never in the query string, which the documentation also
allows). It is never logged, returned, put in an exception or ``repr``. Every request
carries it explicitly; there is no request without ``market``, no default, no fallback to
another market and no request to several markets. **One attempt** — no retries. Redirects
are not followed: a 3xx answer is an error, so the token is sent to ``MONTH_MATRIX_URL``
only. **Empty ``data``** is a normal answer with no records (not an error, not "no
flights").
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Final, NoReturn, Self

import httpx
from pydantic import SecretStr

from app import __version__
from app.core.config import ConfigurationError
from app.core.errors import (
    ProviderAuthError,
    ProviderBadResponse,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.modules.flights.markets import OBSERVED_MARKETS, is_accepted_market
from app.modules.flights.schemas import (
    MonthMatrixAnswer,
    MonthMatrixFormatError,
    MonthMatrixQuery,
    MonthMatrixResult,
    parse_month_matrix,
)

__all__ = ["MonthMatrixResult", "TravelpayoutsClient"]  # MonthMatrixResult: kept importable here

logger = logging.getLogger(__name__)

PROVIDER: Final = "travelpayouts"
MONTH_MATRIX_URL: Final = "https://api.travelpayouts.com/v2/prices/month-matrix"
# Bounded like the OJP client (project convention): 15 s in all, 5 s to connect.
TIMEOUT: Final = httpx.Timeout(15.0, connect=5.0)
MAX_RESPONSE_BYTES: Final = 1024 * 1024
MAX_RETRY_AFTER: Final = 86_400
# Neutral: client name and version only, no contact or user data.
USER_AGENT: Final = f"TravelAssistant/{__version__}"


class TravelpayoutsClient:
    """Sends ``month-matrix`` requests for one market. Use as ``async with``."""

    def __init__(
        self,
        api_token: SecretStr,
        *,
        market: str,
        accepted_markets: frozenset[str] = OBSERVED_MARKETS,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        token = api_token.get_secret_value() if isinstance(api_token, SecretStr) else None
        # Printable ASCII without spaces (also prevents header injection).
        if not token or not all(33 <= ord(char) <= 126 for char in token):
            raise ConfigurationError("TRAVELPAYOUTS_API_TOKEN is missing or invalid")
        if not is_accepted_market(market, accepted_markets):
            raise ConfigurationError("Travelpayouts market is missing or not an accepted value")
        self._token = SecretStr(token)
        self._market: str = market
        self._clock = clock or (lambda: datetime.now(UTC))
        self._http = httpx.AsyncClient(
            transport=transport,
            timeout=TIMEOUT,
            follow_redirects=False,  # any 3xx → ProviderBadResponse in _check_status
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )

    def __repr__(self) -> str:
        return "TravelpayoutsClient()"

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

    async def month_matrix(self, query: MonthMatrixQuery) -> MonthMatrixResult:
        """One request; the parsed answer, or a ``ProviderError``."""
        if not isinstance(query, MonthMatrixQuery):
            raise TypeError("query must be a MonthMatrixQuery")
        try:
            body = await self._exchange(query)
            received_at = self._clock()
            answer = _parse(body, query)
        except ProviderError as exc:
            logger.warning("Travelpayouts request failed: %s (%s)", type(exc).__name__, exc.reason)
            raise
        if answer.rejected_records:
            _log_rejected(answer.rejected_records, answer.received_records)
        return MonthMatrixResult(query, self._market, answer, received_at)

    async def _exchange(self, query: MonthMatrixQuery) -> bytes:
        headers = {"X-Access-Token": self._token.get_secret_value()}
        try:
            async with self._http.stream(
                "GET", MONTH_MATRIX_URL, params=query.params(self._market), headers=headers
            ) as response:
                _check_status(response)
                return await _read_limited(response)
        except httpx.TimeoutException:
            raise ProviderTimeout(PROVIDER, "timeout") from None
        except httpx.DecodingError:
            raise ProviderBadResponse(PROVIDER, "undecodable_body") from None
        except httpx.TransportError:
            raise ProviderUnavailable(PROVIDER, "network") from None


def _check_status(response: httpx.Response) -> None:
    status = response.status_code
    if status in (401, 403):
        raise ProviderAuthError(PROVIDER, f"http_{status}")
    if status == 429:
        raise ProviderRateLimited(
            PROVIDER, "http_429", _retry_after(response.headers.get("retry-after"))
        )
    if status >= 500:
        raise ProviderUnavailable(PROVIDER, f"http_{status}")
    if status != 200:  # 3xx (redirects are not followed) and every other 4xx
        raise ProviderBadResponse(PROVIDER, f"http_{status}")


def _retry_after(value: str | None) -> int | None:
    """Delay seconds only (an HTTP date is ignored)."""
    if value is None:
        return None
    value = value.strip()
    if not value.isascii() or not value.isdigit() or len(value) > 6:
        return None
    return min(int(value), MAX_RETRY_AFTER)


async def _read_limited(response: httpx.Response) -> bytes:
    length = response.headers.get("content-length", "")
    if length.isascii() and length.isdigit() and int(length) > MAX_RESPONSE_BYTES:
        raise ProviderBadResponse(PROVIDER, "too_large")
    body = bytearray()
    async for chunk in response.aiter_bytes():  # decompressed: limits compression bombs too
        body += chunk
        if len(body) > MAX_RESPONSE_BYTES:
            raise ProviderBadResponse(PROVIDER, "too_large")
    return bytes(body)


def _reject_constant(_: str) -> NoReturn:
    raise ValueError("non-finite number")


def _parse(body: bytes, query: MonthMatrixQuery) -> MonthMatrixAnswer:
    try:
        decoded = json.loads(body, parse_constant=_reject_constant)  # NaN/Infinity refused
    except (ValueError, RecursionError):  # JSONDecodeError and UnicodeDecodeError included
        raise ProviderBadResponse(PROVIDER, "invalid_json") from None
    try:
        return parse_month_matrix(decoded, currency=query.currency)
    except MonthMatrixFormatError as exc:
        if exc.rejected_records:
            _log_rejected(exc.rejected_records, exc.rejected_records)
        raise ProviderBadResponse(PROVIDER, exc.reason) from None


def _log_rejected(rejected: int, received: int) -> None:
    """Counts only: never a record, an exception text, the route or the URL."""
    logger.warning(
        "Travelpayouts month_matrix: %d record(s) could not be read (of %d)", rejected, received
    )
