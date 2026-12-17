"""HTTP client of Travelpayouts Data API ``GET /v2/prices/month-matrix``.

No settings are read here and nothing runs on import. The caller passes the token, the one
market and the shared request budget explicitly; the HTTP connection pool is created in the
constructor and closed by ``aclose`` / ``async with``.

* **Shared budget.** Every request first takes one slot of the shared request
  budget (``FlightsRequestBudget``, ``app.modules.flights.budget``: 240 requests in any
  60 s for all processes, in PostgreSQL) in ``month_matrix``, the only place that sends: no
  caller can reach Travelpayouts around it, and a client cannot be built without a
  budget. A refused or unavailable budget raises its ``ProviderError`` and nothing is sent.
* **429.** The answer is never retried. The budget records a pause shared
  by every process (``FlightsRequestBudget.pause``, length by ``budget.pause_seconds``
  with the database time: 1–60 s, 60 s without a usable value — Travelpayouts blocks
  until the end of the minute):
  - recorded → ``ProviderRateLimited("http_429", retry_after=<seconds left of the shared
    pause>)`` (HTTP 503 ``provider_busy`` with ``Retry-After``);
  - NOT recorded (database down or failing) → fail closed:
    ``ProviderUnavailable("pause_unavailable")`` (HTTP 503 ``provider_unavailable``,
    without ``Retry-After``: when the limit ends is not known to every process). The 429
    is kept as the safe ``__cause__`` (reason code only). Nothing is sent again; the next
    request of any process needs the budget, which is unavailable while the database is.
  ``Retry-After`` is read in both HTTP forms (``parse_retry_after``): delay seconds, or an
  HTTP-date, which is measured against the database clock (the budget's), not this
  machine's. ``X-Rate-Limit-Reset`` is read as delay seconds only and may only lengthen the
  pause, never shorten it. Neither header sets the budget limit.

* **Token** — only in the ``X-Access-Token`` header (never in the query string, which the
  documentation also allows). It is never logged, returned, put in an exception or ``repr``.
* **Market** — required, exactly one per client, checked against ``markets.ACCEPTED_MARKETS``
  (only ``ch``) when the client is built. Every request carries it explicitly;
  there is no request without ``market``, no default, no fallback to another market and no
  request to several markets.
* **One attempt** — no retries. Redirects are not followed: a 3xx answer is an error, so the
  token is sent to ``MONTH_MATRIX_URL`` only.
* **Errors** (``app.core.errors``, fixed ``reason`` codes, never response text):
  timeout → ``ProviderTimeout``; network error or 5xx → ``ProviderUnavailable``;
  429 → ``ProviderRateLimited`` or, if the shared pause cannot be recorded,
  ``ProviderUnavailable`` (above);
  401 / 403 → ``ProviderAuthError``; 3xx, any other status, a body over
  ``MAX_RESPONSE_BYTES`` (after decompression), a body that is not JSON, or JSON whose top
  level is not the documented form (``success`` not true, ``data`` not a list, currency
  missing or not the requested one) → ``ProviderBadResponse``.
  Of the ``X-Rate-Limit-*`` headers only ``X-Rate-Limit-Reset`` of a 429 is read, as above.
* **Empty ``data``** is a normal answer with no records (not an error, not "no flights").
"""

from __future__ import annotations

import email.utils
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
from app.modules.flights.budget import FlightsRequestBudget, RetryAfter
from app.modules.flights.markets import ACCEPTED_MARKETS, is_accepted_market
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
# One month of records is a few kilobytes; 1 MiB is ample.
MAX_RESPONSE_BYTES: Final = 1024 * 1024
# Longest delay-seconds value read from a header (larger ones count as this; the pause is
# bounded to 60 s anyway). Keeps int() away from huge digit strings.
MAX_HEADER_SECONDS: Final = 86_400
MAX_HEADER_LENGTH: Final = 64
# Neutral: client name and version only, no contact or user data.
USER_AGENT: Final = f"TravelAssistant/{__version__}"


class TravelpayoutsClient:
    """Sends ``month-matrix`` requests for one market. Use as ``async with``."""

    def __init__(
        self,
        api_token: SecretStr,
        *,
        market: str,
        budget: FlightsRequestBudget,
        accepted_markets: frozenset[str] = ACCEPTED_MARKETS,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        token = api_token.get_secret_value() if isinstance(api_token, SecretStr) else None
        # Printable ASCII without spaces (also prevents header injection).
        if not token or not all(33 <= ord(char) <= 126 for char in token):
            raise ConfigurationError("TRAVELPAYOUTS_API_TOKEN is missing or invalid")
        if not is_accepted_market(market, accepted_markets):
            raise ConfigurationError("Travelpayouts market is missing or not an accepted value")
        # Never a client that could send without the shared budget.
        if not callable(getattr(budget, "acquire", None)) or not callable(
            getattr(budget, "pause", None)
        ):
            raise ConfigurationError("Travelpayouts client needs the shared request budget")
        self._budget = budget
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
        # One slot of the shared budget before anything is sent; a refusal raises (the
        # budget logs it) and nothing goes out.
        await self._budget.acquire()
        try:
            try:
                body = await self._exchange(query)
            except _Http429 as exc:
                error = await self._paused(exc)
                # The safe cause (the 429's reason code) or none; never the httpx context.
                raise error from error.__cause__
            received_at = self._clock()
            answer = _parse(body, query)
        except ProviderError as exc:
            logger.warning("Travelpayouts request failed: %s (%s)", type(exc).__name__, exc.reason)
            raise
        if answer.rejected_records:
            _log_rejected(answer.rejected_records, answer.received_records)
        return MonthMatrixResult(query, self._market, answer, received_at)

    async def _paused(self, exc: _Http429) -> ProviderError:
        """After a 429 (never retried): the error to raise.

        The shared pause recorded → ``ProviderRateLimited`` with the seconds left of it.
        Not recorded → fail closed with ``ProviderUnavailable("pause_unavailable")``: no
        ``retry_after`` (the end of the limit is not shared), the 429 kept as ``__cause__``
        (a reason code only, no header or token). Only class names are logged.
        """
        try:
            seconds = await self._budget.pause(exc.retry_after_hint, exc.rate_limit_reset)
        except Exception as failure:  # noqa: BLE001 - any failure must fail closed
            logger.warning(
                "Travelpayouts HTTP 429: shared pause not recorded (%s); request refused",
                type(failure).__name__,
            )
            error = ProviderUnavailable(PROVIDER, "pause_unavailable")
            error.__cause__ = ProviderRateLimited(PROVIDER, exc.reason)
            return error
        return ProviderRateLimited(PROVIDER, exc.reason, seconds)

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
        raise _Http429(
            parse_retry_after(response.headers.get("retry-after")),
            parse_delay_seconds(response.headers.get("x-rate-limit-reset")),
        )
    if status >= 500:
        raise ProviderUnavailable(PROVIDER, f"http_{status}")
    if status != 200:  # 3xx (redirects are not followed) and every other 4xx
        raise ProviderBadResponse(PROVIDER, f"http_{status}")


class _Http429(ProviderRateLimited):
    """A 429 inside the client, with the parsed hints; never leaves ``month_matrix``."""

    def __init__(self, retry_after_hint: RetryAfter | None, rate_limit_reset: int | None) -> None:
        super().__init__(PROVIDER, "http_429")
        self.retry_after_hint = retry_after_hint
        self.rate_limit_reset = rate_limit_reset


def parse_delay_seconds(value: str | None) -> int | None:
    """``delay-seconds`` (RFC 9110: one or more ASCII digits) → ``0..MAX_HEADER_SECONDS``;
    anything else (empty, a sign, a fraction, spaces inside, non-ASCII) → ``None``."""
    if value is None:
        return None
    value = value.strip()
    if not value or len(value) > MAX_HEADER_LENGTH or not value.isascii() or not value.isdigit():
        return None
    if len(value) > len(str(MAX_HEADER_SECONDS)):
        return MAX_HEADER_SECONDS
    return min(int(value), MAX_HEADER_SECONDS)


def parse_retry_after(value: str | None) -> RetryAfter | None:
    """``Retry-After`` in either HTTP form: delay seconds (an ``int``) or an HTTP-date (a
    timezone-aware ``datetime``, compared later with the database time); ``None`` if
    missing, empty or invalid. Never the local clock here."""
    seconds = parse_delay_seconds(value)
    if seconds is not None:
        return seconds
    if value is None:
        return None
    value = value.strip()
    if not value or len(value) > MAX_HEADER_LENGTH or not value.isascii():
        return None
    try:
        moment = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if moment.tzinfo is None:  # "-0000" or no zone: not an HTTP-date
        return None
    return moment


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
