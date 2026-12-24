"""HTTP client of the Travelpayouts Partner Links API.

The client takes no request budget itself: in the application it is created only by
``PartnerLinksClient.from_settings``, which only ``PartnerLinksService.from_settings``
calls, and only the service calls ``create_links`` — after taking a slot of
``PostgresLinksBudget`` (``tests/test_flights_links_architecture.py``). No settings are read
on import.

**Contract:**

* ``POST https://api.travelpayouts.com/links/v1/create``, headers
  ``X-Access-Token: <token>`` and ``Content-Type: application/json``;
* body ``{"trs": <int>, "marker": <int>, "shorten": false,
  "links": [{"url": <source URL>, "sub_id": <label>}, ...]}``, 1..10 links;
* success ``{"result": {"trs", "marker", "shorten", "links": [{"url", "code",
  "partner_url"}, ...]}, "code": "success", "status": 200}``.

**Rules enforced here:**

* ``shorten`` is always ``false`` (full links); no argument can change it.
* ``trs``, ``marker`` and the token come from server settings only — ``trs`` and marker
  of ONE project (``from_settings(settings, source=...)`` reads only that
  source's TRAVELPAYOUTS_<P>_TRS / TRAVELPAYOUTS_<P>_MARKER, never the other project's
  and never TRAVELPAYOUTS_MARKER); ``sub_id`` from server code only, checked by
  ``partner_links.is_valid_sub_id``. The marker must be written as
  a plain positive decimal number (no sign, spaces or leading zero, at most a PostgreSQL
  ``bigint``) and is sent as a JSON number, as in the contract — never silently changed
  ("0123" is refused rather than sent as 123).
* The batch is checked by ``partner_links.check_link_batch`` before anything is sent: 1..10
  distinct URLs, each a canonical https URL on an approved source host. The source host list
  of the bot's project is empty, so nothing is sent for it.
* The answer is trusted only after a strict check, never because of HTTP 200 or the outer
  ``code``: JSON without repeated keys in any object (ambiguous, refused as
  ``invalid_json``), the root object, ``code == "success"``, ``status`` (if present) 200,
  ``result`` an object whose echoed ``trs``/``marker``/``shorten`` (if present) equal what
  was sent, ``result.links`` a list with exactly one entry per requested URL, in the same
  order, each entry's ``url`` equal to the requested one. Anything else fails the whole
  batch (``ProviderBadResponse`` subclasses below).
* Each link is then judged on its own: ``code == "success"`` and a non-empty ``partner_url``
  accepted by ``partner_links.acceptable_partner_url`` (exact approved host, https, no port
  or user info, never a ``tp.st`` short link) that is not the source URL itself (an
  unconverted link has no attribution). ``create_links`` returns one outcome per URL
  (``CreatedLink`` or ``FailedLink``), so a partial success is never reported as a full one;
  ``create_link`` raises for a failed link.
* HTTP 429 → ``LinksRateLimited`` carrying ``retry_after_hint``: the
  ``Retry-After`` header read by ``parse_retry_after`` (delay seconds, or a timezone-aware
  HTTP-date; ``None`` if missing, empty, too long, non-ASCII or invalid — never an error).
  The client does not touch the database or any clock: ``PartnerLinksService`` turns the
  hint into the pause shared through PostgreSQL (``PostgresLinksBudget.pause``, database
  time). The parser is this module's own, not the Data API client's, so the two budgets
  stay unconnected.
* One attempt, never retried (a POST that timed out may have been processed); redirects
  not followed (a 3xx is an error, so the token goes to ``CREATE_URL`` only); bounded
  timeouts and answer size.
* The token is only in the header: never logged, returned, put in an exception or
  ``repr``; errors are raised with no chained exception at all (no ``__cause__`` or
  ``__context__``: the httpx error would hold the request and its headers).
  Logs carry the error class and a fixed reason code only — never the body, the URLs,
  the headers or exception texts.
"""

from __future__ import annotations

import email.utils
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Final, NoReturn, Self

import httpx
from pydantic import SecretStr

from app import __version__
from app.core.config import (
    PARTNER_ID_MAX,
    ConfigurationError,
    is_printable_token,
    positive_decimal,
)
from app.core.errors import (
    ProviderAuthError,
    ProviderBadResponse,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.modules.flights.partner_links import (
    CONFIG_PROJECT,
    MINIAPP_PARTNER_URL_HOSTS,
    MINIAPP_SOURCE_HOSTS,
    PARTNER_URL_HOSTS,
    WEBSITE_PARTNER_URL_HOSTS,
    WEBSITE_SOURCE_HOSTS,
    TrafficSource,
    acceptable_partner_url,
    check_link_batch,
    checked_source,
    is_valid_sub_id,
)
from app.modules.flights.search_url import SOURCE_HOSTS

if TYPE_CHECKING:
    from app.core.config import Settings

logger = logging.getLogger(__name__)

PROVIDER: Final = "travelpayouts_links"
CREATE_URL: Final = "https://api.travelpayouts.com/links/v1/create"
SUCCESS: Final = "success"
# Shorter than the other provider clients': the user waits for a button, and the plain
# Aviasales link follows a failure.
TIMEOUT: Final = httpx.Timeout(8.0, connect=4.0)
_SOURCE_HOSTS_OF: Final[Mapping[TrafficSource, frozenset[str]]] = {
    TrafficSource.TELEGRAM_BOT: SOURCE_HOSTS,
    TrafficSource.TELEGRAM_MINIAPP: MINIAPP_SOURCE_HOSTS,
    TrafficSource.WEBSITE: WEBSITE_SOURCE_HOSTS,
}
_PARTNER_HOSTS_OF: Final[Mapping[TrafficSource, frozenset[str]]] = {
    TrafficSource.TELEGRAM_BOT: PARTNER_URL_HOSTS,
    TrafficSource.TELEGRAM_MINIAPP: MINIAPP_PARTNER_URL_HOSTS,
    TrafficSource.WEBSITE: WEBSITE_PARTNER_URL_HOSTS,
}
# Ten links with their URLs are a few kilobytes; 256 KiB is ample.
MAX_RESPONSE_BYTES: Final = 256 * 1024
USER_AGENT: Final = f"TravelAssistant/{__version__}"
# The marker as written: plain decimal digits without a leading zero, so the
# number sent is exactly the configured one; at most a bigint (the budget's column type).
# The rule is ``config.positive_decimal`` (length checked before ``int()``).
MAX_MARKER: Final = PARTNER_ID_MAX
# Bounds of the Retry-After header as read here; the budget caps the pause itself (15 min).
MAX_RETRY_AFTER_LENGTH: Final = 64
MAX_RETRY_AFTER_SECONDS: Final = 86_400


# --- errors (fixed reason codes only; mapped to API answers by the ProviderError base) --


class LinksConnectionError(ProviderUnavailable):
    """Network failure before an answer arrived."""


class LinksTimeout(ProviderTimeout):
    """No answer in time; not retried (the request may have been processed)."""


class LinksHttpError(ProviderError):
    """An HTTP status other than 200; ``status_code`` is that status."""

    def __init__(self, status_code: int) -> None:
        ProviderError.__init__(self, PROVIDER, f"http_{status_code}")
        self.status_code = status_code


class LinksAuthError(LinksHttpError, ProviderAuthError):
    """401 / 403."""


class LinksRateLimited(LinksHttpError, ProviderRateLimited):
    """429, never retried. ``retry_after_hint`` is the parsed ``Retry-After`` (seconds or
    an HTTP-date; ``None`` if missing or invalid), for the shared pause. ``retry_after``
    (seconds until the shared pause ends) is ``None`` from the client; only
    ``PartnerLinksService`` sets it, after the pause was recorded."""

    def __init__(
        self,
        status_code: int = 429,
        retry_after_hint: int | datetime | None = None,
        retry_after: int | None = None,
    ) -> None:
        LinksHttpError.__init__(self, status_code)
        self.retry_after_hint = retry_after_hint
        self.retry_after = retry_after


class LinksServerError(LinksHttpError, ProviderUnavailable):
    """5xx."""


class LinksUnexpectedStatus(LinksHttpError, ProviderBadResponse):
    """3xx (not followed) and every other status."""

    def __init__(self, status_code: int) -> None:
        LinksHttpError.__init__(self, status_code)
        self.problem_codes = ()


class LinksInvalidJson(ProviderBadResponse):
    """The body is not JSON (or is too large to read)."""


class LinksInvalidStructure(ProviderBadResponse):
    """JSON, but not the contract's shape, or the batch reported as failed."""


class LinksCountMismatch(ProviderBadResponse):
    """``result.links`` does not hold exactly one entry per requested URL."""


class LinksUrlMismatch(ProviderBadResponse):
    """A result's ``url`` is not the URL requested at that position."""


class PartnerLinkFailed(ProviderBadResponse):
    """One link was not created: its ``code`` is not success, or ``partner_url`` is empty."""


class PartnerUrlRejected(ProviderBadResponse):
    """One link's ``partner_url`` is not acceptable (host, scheme, short link…)."""


# Per-link failure reasons of ``FailedLink``.
LINK_FAILED: Final = "link_failed"
EMPTY_PARTNER_URL: Final = "empty_partner_url"
PARTNER_URL_REJECTED: Final = "partner_url_rejected"
NOT_CONVERTED: Final = "not_converted"  # the plain source URL came back


@dataclass(frozen=True, slots=True)
class CreatedLink:
    source_url: str
    partner_url: str


@dataclass(frozen=True, slots=True)
class FailedLink:
    source_url: str
    reason: str  # LINK_FAILED, EMPTY_PARTNER_URL, NOT_CONVERTED or PARTNER_URL_REJECTED


type LinkOutcome = CreatedLink | FailedLink


class PartnerLinksClient:
    """Creates partner links for approved source URLs. Use as ``async with``."""

    def __init__(
        self,
        api_token: SecretStr,
        *,
        trs: int,
        marker: str,
        source_hosts: frozenset[str] = SOURCE_HOSTS,
        partner_hosts: frozenset[str] = PARTNER_URL_HOSTS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        token = api_token.get_secret_value() if isinstance(api_token, SecretStr) else None
        if not token or not is_printable_token(token):  # also prevents header injection
            raise ConfigurationError("TRAVELPAYOUTS_API_TOKEN is missing or invalid")
        if type(trs) is not int or not 0 < trs <= PARTNER_ID_MAX:
            raise ConfigurationError("TRAVELPAYOUTS_TRS is missing or invalid")
        number = positive_decimal(marker, MAX_MARKER)
        if number is None:
            raise ConfigurationError("TRAVELPAYOUTS_MARKER is missing or invalid")
        self._token = SecretStr(token)
        self._trs = trs
        self._marker = number
        self._source_hosts = source_hosts
        self._partner_hosts = partner_hosts
        self._http = httpx.AsyncClient(
            transport=transport,
            timeout=TIMEOUT,
            follow_redirects=False,
            limits=httpx.Limits(max_connections=5, max_keepalive_connections=2),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        source: TrafficSource,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> Self:
        """The client of ``source``'s project; ``ConfigurationError`` naming what is missing.

        In the application only ``PartnerLinksService.from_settings`` calls this (the
        architecture test checks it). Only the settings of ``source``'s own
        project are read (TRAVELPAYOUTS_<P>_TRS and TRAVELPAYOUTS_<P>_MARKER) — never the
        other project's and never a shared marker as a fallback. They are used exactly as
        configured: kept as text by the settings and read only through the strict
        ``partner_links_*_number`` rule; an invalid one is refused (``ConfigurationError``
        naming the variable), never corrected.
        """
        project = CONFIG_PROJECT[checked_source(source)]
        upper = project.upper()
        token = settings.travelpayouts_api_token
        written_trs = getattr(settings, f"travelpayouts_{project}_trs")
        marker = getattr(settings, f"travelpayouts_{project}_marker") or ""
        missing = [
            name
            for name, absent in (
                ("TRAVELPAYOUTS_API_TOKEN", token is None),
                (f"TRAVELPAYOUTS_{upper}_TRS", written_trs is None),
                (f"TRAVELPAYOUTS_{upper}_MARKER", not marker),
            )
            if absent
        ]
        if missing or token is None:
            raise ConfigurationError("Partner links client requires: " + ", ".join(missing))
        trs = settings.partner_links_trs_number(project)
        if trs is None:
            raise ConfigurationError(f"TRAVELPAYOUTS_{upper}_TRS is missing or invalid")
        if settings.partner_links_marker_number(project) is None:
            raise ConfigurationError(f"TRAVELPAYOUTS_{upper}_MARKER is missing or invalid")
        return cls(
            token,
            trs=trs,
            marker=marker,
            source_hosts=_SOURCE_HOSTS_OF[source],
            partner_hosts=_PARTNER_HOSTS_OF[source],
            transport=transport,
        )

    def __repr__(self) -> str:
        return "PartnerLinksClient()"

    @property
    def trs(self) -> int:
        """The project id sent in every request (not a secret)."""
        return self._trs

    @property
    def marker(self) -> int:
        """The marker sent in every request (not a secret; the budget counts per marker)."""
        return self._marker

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def is_closed(self) -> bool:
        return self._http.is_closed

    async def create_links(
        self, source_urls: Sequence[str], *, sub_id: str
    ) -> tuple[LinkOutcome, ...]:
        """One request for 1..10 source URLs; one outcome per URL, in the same order.

        Batch-level failures raise a ``ProviderError`` subclass; a link that was not
        created, or whose ``partner_url`` is not acceptable, is a ``FailedLink``.
        """
        urls = check_link_batch(source_urls, self._source_hosts)
        if not is_valid_sub_id(sub_id):
            raise ValueError("invalid_sub_id")
        body = {
            "trs": self._trs,
            "marker": self._marker,
            "shorten": False,
            "links": [{"url": url, "sub_id": sub_id} for url in urls],
        }
        try:
            raw = await self._exchange(json.dumps(body, separators=(",", ":")).encode("utf-8"))
            entries = self._check_answer(_decode(raw), urls)
        except ProviderError as exc:
            logger.warning("Partner Links request failed: %s (%s)", type(exc).__name__, exc.reason)
            raise
        outcomes = tuple(self._judge(url, entry) for url, entry in zip(urls, entries, strict=True))
        failed = sum(isinstance(outcome, FailedLink) for outcome in outcomes)
        if failed:
            logger.warning("Partner Links: %d of %d link(s) not usable", failed, len(outcomes))
        return outcomes

    async def create_link(self, source_url: str, *, sub_id: str) -> str:
        """The accepted ``partner_url`` for one source URL, or a ``ProviderError``."""
        (outcome,) = await self.create_links([source_url], sub_id=sub_id)
        if isinstance(outcome, CreatedLink):
            return outcome.partner_url
        if outcome.reason == PARTNER_URL_REJECTED:
            raise PartnerUrlRejected(PROVIDER, outcome.reason)
        raise PartnerLinkFailed(PROVIDER, outcome.reason)

    async def _exchange(self, content: bytes) -> bytes:
        headers = {
            "X-Access-Token": self._token.get_secret_value(),
            "Content-Type": "application/json",
        }
        failure: ProviderError
        try:
            async with self._http.stream(
                "POST", CREATE_URL, content=content, headers=headers
            ) as response:
                _check_status(response)
                return await _read_limited(response)
        except httpx.TimeoutException:
            failure = LinksTimeout(PROVIDER, "timeout")
        except httpx.DecodingError:
            failure = LinksInvalidJson(PROVIDER, "undecodable_body")
        except httpx.TransportError:
            failure = LinksConnectionError(PROVIDER, "network")
        # Raised outside the handlers: no ``__cause__`` and no
        # ``__context__`` either — the httpx error holds the request, whose headers carry
        # the token, and ``from None`` would only hide it from tracebacks.
        raise failure from None

    def _check_answer(self, answer: object, urls: tuple[str, ...]) -> list[dict[str, object]]:
        """The per-link entries of a well-formed answer, or a batch-level error."""
        if not isinstance(answer, dict):
            _structure("root_not_object")
        if answer.get("code") != SUCCESS:
            _structure("batch_not_success")
        if "status" in answer and (type(answer["status"]) is not int or answer["status"] != 200):
            _structure("status_not_200")
        result = answer.get("result")
        if not isinstance(result, dict):
            _structure("result_not_object")
        for name, sent in (("trs", self._trs), ("marker", self._marker), ("shorten", False)):
            if name in result and (type(result[name]) is not type(sent) or result[name] != sent):
                _structure(f"{name}_mismatch")
        links = result.get("links")
        if not isinstance(links, list) or not all(isinstance(e, dict) for e in links):
            _structure("links_not_list")
        if len(links) != len(urls):
            raise LinksCountMismatch(PROVIDER, "count_mismatch")
        for url, entry in zip(urls, links, strict=True):
            if entry.get("url") != url:
                raise LinksUrlMismatch(PROVIDER, "url_mismatch")
            if not isinstance(entry.get("code"), str):
                _structure("link_code_missing")
        return links

    def _judge(self, url: str, entry: dict[str, object]) -> LinkOutcome:
        if entry["code"] != SUCCESS:
            return FailedLink(url, LINK_FAILED)
        partner_url = entry.get("partner_url")
        if not isinstance(partner_url, str) or not partner_url.strip():
            return FailedLink(url, EMPTY_PARTNER_URL)
        if partner_url == url:
            return FailedLink(url, NOT_CONVERTED)
        if not acceptable_partner_url(partner_url, self._partner_hosts):
            return FailedLink(url, PARTNER_URL_REJECTED)
        return CreatedLink(url, partner_url)


def _structure(reason: str) -> NoReturn:
    raise LinksInvalidStructure(PROVIDER, reason)


def _check_status(response: httpx.Response) -> None:
    status = response.status_code
    if status == 200:
        return
    if status in (401, 403):
        raise LinksAuthError(status)
    if status == 429:
        raise LinksRateLimited(status, parse_retry_after(response.headers.get("retry-after")))
    if status >= 500:
        raise LinksServerError(status)
    raise LinksUnexpectedStatus(status)


def parse_retry_after(value: str | None) -> int | datetime | None:
    """``Retry-After`` in either HTTP form (RFC 9110): delay seconds (ASCII digits only →
    an ``int``, at most ``MAX_RETRY_AFTER_SECONDS``) or an HTTP-date (a timezone-aware
    ``datetime``, compared later with the DATABASE time, never the local clock). ``None``
    if missing, empty, longer than ``MAX_RETRY_AFTER_LENGTH``, non-ASCII, signed,
    fractional, a date without a zone, or anything else; never raises."""
    if value is None:
        return None
    value = value.strip()
    if not value or len(value) > MAX_RETRY_AFTER_LENGTH or not value.isascii():
        return None
    if value.isdigit():
        return min(int(value), MAX_RETRY_AFTER_SECONDS)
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
        raise LinksInvalidJson(PROVIDER, "too_large")
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) > MAX_RESPONSE_BYTES:
            raise LinksInvalidJson(PROVIDER, "too_large")
    return bytes(body)


def _reject_constant(_: str) -> NoReturn:
    raise ValueError("non-finite number")


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """An object whose keys repeat is ambiguous (which ``code`` counts?): refused, never
    resolved by keeping the last one."""
    answer = dict(pairs)
    if len(answer) != len(pairs):
        raise ValueError("duplicate key")
    return answer


def _decode(raw: bytes) -> object:
    try:
        return json.loads(raw, parse_constant=_reject_constant, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        pass  # raised below, outside the handler: no context holding the body
    raise LinksInvalidJson(PROVIDER, "invalid_json") from None
