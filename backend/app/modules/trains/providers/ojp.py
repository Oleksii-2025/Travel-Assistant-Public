"""HTTP client of OJP 2.0 at opentransportdata.swiss.

``POST https://api.opentransportdata.swiss/ojp20`` with ``Content-Type: application/xml``
and ``Authorization: Bearer <OJP_API_KEY>``. The key exists only here:
it is never logged, returned, put in an exception or in ``repr``.

Errors (``app.core.errors``), each with a fixed ``reason``:

* timeout → ``ProviderTimeout``; network error or 5xx → ``ProviderUnavailable``;
* 429 → ``ProviderRateLimited`` (``retry_after`` from a numeric ``Retry-After``);
* 401 / 403 → ``ProviderAuthError``;
* any other status, a body over ``MAX_RESPONSE_BYTES`` (counted after decompression), an
  undecodable body, a document the parser refuses or an error the OJP delivery reports →
  ``ProviderBadResponse`` (``problem_codes`` from the delivery when there are any).

Every request first takes one slot of the shared request budget (``RequestBudget``,
``app.modules.trains.budget``) in ``post``, the only place that sends: no caller can
reach OJP around it. A refused or unavailable budget raises its ``ProviderError`` and
nothing is sent. No retries or cache here; the service decides how problem codes map to
"nothing found". Redirects are not followed: any
HTTP 3xx answer is ``ProviderBadResponse`` (``http_<status>``), so answers come only from
``OJP_ENDPOINT`` and the key is sent nowhere else.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Final, Self

import httpx
from pydantic import SecretStr

from app import __version__
from app.core.config import ConfigurationError, Feature, Settings
from app.core.errors import (
    ProviderAuthError,
    ProviderBadResponse,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.modules.trains.budget import RequestBudget
from app.modules.trains.models import StationSearchResult, TripSearchResult
from app.modules.trains.providers.ojp_parser import (
    MAX_RESPONSE_BYTES,
    OjpParseError,
    OjpServiceError,
    parse_location_information,
    parse_trip,
)
from app.modules.trains.providers.ojp_requests import location_information_request, trip_request

logger = logging.getLogger(__name__)

PROVIDER: Final = "ojp"
OJP_ENDPOINT: Final = "https://api.opentransportdata.swiss/ojp20"
TIMEOUT: Final = httpx.Timeout(15.0, connect=5.0)
MAX_RETRY_AFTER: Final = 86_400
# Neutral: client name and version only, no contact or user data.
USER_AGENT: Final = f"TravelAssistant/{__version__}"


class OjpClient:
    """Sends OJP 2.0 requests and returns parsed results. Use as ``async with``."""

    def __init__(
        self,
        api_key: SecretStr,
        requestor_ref: str,
        *,
        budget: RequestBudget,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        key = api_key.get_secret_value() if isinstance(api_key, SecretStr) else None
        # A bearer token: printable ASCII without spaces (also prevents header injection).
        if not key or not all(33 <= ord(char) <= 126 for char in key):
            raise ConfigurationError("OJP_API_KEY is missing or invalid")
        self._key = SecretStr(key)
        self._requestor_ref = requestor_ref
        # Never a client that could send without the shared budget.
        if not callable(getattr(budget, "acquire", None)):
            raise ConfigurationError("OJP client needs the shared request budget")
        self._budget = budget
        self._clock = clock or (lambda: datetime.now(UTC))
        self._http = httpx.AsyncClient(
            transport=transport,
            timeout=TIMEOUT,
            follow_redirects=False,  # any 3xx → ProviderBadResponse in _check_status
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": "application/xml",
                "Accept": "application/xml",
            },
        )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        budget: RequestBudget,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> OjpClient | None:
        """``None`` (trains unavailable) unless ``Feature.TRAINS`` is configured."""
        try:
            settings.require(Feature.TRAINS)
            key, requestor_ref = settings.ojp_api_key, settings.ojp_requestor_ref
            if key is None or requestor_ref is None:  # pragma: no cover - require() checked
                raise ConfigurationError("Feature 'trains' is not configured")
            return cls(key, requestor_ref, budget=budget, transport=transport)
        except ConfigurationError as exc:  # names variables, never values
            logger.warning("Train search is disabled: %s", exc)
            return None

    def __repr__(self) -> str:
        return "OjpClient()"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def search_stations(
        self, text: str, *, language: str, number_of_results: int = 10
    ) -> StationSearchResult:
        body = location_information_request(
            text,
            requestor_ref=self._requestor_ref,
            language=language,
            number_of_results=number_of_results,
            now=self._clock(),
        )
        data = await self.post(body)
        try:
            return parse_location_information(data)
        except (OjpParseError, OjpServiceError) as exc:
            raise _bad_response(exc) from None

    async def search_trips(
        self,
        *,
        origin_ref: str,
        origin_name: str,
        destination_ref: str,
        destination_name: str,
        departure: datetime,
        language: str,
        number_of_results: int = 5,
    ) -> TripSearchResult:
        body = trip_request(
            origin_ref=origin_ref,
            origin_name=origin_name,
            destination_ref=destination_ref,
            destination_name=destination_name,
            departure=departure,
            requestor_ref=self._requestor_ref,
            language=language,
            number_of_results=number_of_results,
            now=self._clock(),
        )
        data = await self.post(body)
        try:
            return parse_trip(data)
        except (OjpParseError, OjpServiceError) as exc:
            raise _bad_response(exc) from None

    async def post(self, body: bytes) -> bytes:
        """One POST within the budget; the body of a 200 answer, or a ``ProviderError``."""
        await self._budget.acquire()  # raises (and logs) when refused or unavailable
        try:
            return await self._exchange(body)
        except ProviderError as exc:
            logger.warning("OJP request failed: %s (%s)", type(exc).__name__, exc.reason)
            raise

    async def _exchange(self, body: bytes) -> bytes:
        headers = {"Authorization": f"Bearer {self._key.get_secret_value()}"}
        try:
            async with self._http.stream(
                "POST", OJP_ENDPOINT, content=body, headers=headers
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
        retry_after = _retry_after(response.headers.get("retry-after"))
        raise ProviderRateLimited(PROVIDER, "http_429", retry_after)
    if status >= 500:
        raise ProviderUnavailable(PROVIDER, f"http_{status}")
    if status != 200:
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


def _bad_response(exc: OjpParseError | OjpServiceError) -> ProviderBadResponse:
    if isinstance(exc, OjpServiceError):
        error = ProviderBadResponse(PROVIDER, "service_error", exc.problem_codes)
    else:
        error = ProviderBadResponse(PROVIDER, str(exc.reason))
    logger.warning(
        "OJP response rejected: %s (%s) %s", type(error).__name__, error.reason, error.problem_codes
    )
    return error
