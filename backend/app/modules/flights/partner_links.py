"""Partner links: the checks and the cache that do not depend on the Links API answer.

Used by the Mini App and website endpoints through ``links_service.py``; the bot does not
use them.

**Limits used here:** at most ``REQUESTS_PER_MINUTE_PER_MARKER`` requests per minute per
``marker`` and ``MAX_LINKS_PER_REQUEST`` links per request; full links, not branded short
ones; generated links may be cached and reused, with no stated expiry.

**Elsewhere** (not in this module):

* the HTTP client for the Links API ``create`` method — ``links_client.py``
  (written to the documented contract);
* the shared budget per ``marker`` (80 POSTs per 60 s, below the
  provider's 100) — ``links_budget.py``: the decision
  (``links_decision`` over ``links_windows`` here) and ``PostgresLinksBudget`` over table
  ``travelpayouts_links_request_log`` (migration ``0004``);
* cache + budget + client together — ``links_service.py`` (``PartnerLinksService``, built
  only by its ``from_settings`` factory, off by default: one switch per project).

Rules implemented:

* ``acceptable_partner_url`` — a ``partner_url`` is used only if it is a canonical ``https``
  URL on an exact host of ``PARTNER_URL_HOSTS`` (same rules as ``/out`` targets: no user
  info, no port, no trailing dot, no IP, no sub-domain or look-alike) and is not a short
  link. ``PARTNER_URL_HOSTS`` is empty, so every ``partner_url`` of the bot's project is
  refused; the website and the Mini App have their own lists, ``WEBSITE_PARTNER_URL_HOSTS``
  and ``MINIAPP_PARTNER_URL_HOSTS``. The short link hosts (``tp.st`` and its sub-domains)
  are refused even if a list ever contained them.
* ``PartnerLinkCache`` — keyed by ``trs``, ``marker``, the whole source URL (it holds the
  route, dates, class and passengers) and ``sub_id``; only an accepted ``partner_url`` is
  stored, errors and refused URLs never; bounded size (``TtlCache``: expired entries go
  first, then the least recently used); ``LINK_CACHE_TTL`` is the project's own choice,
  not a link lifetime (none is stated). No token is ever part of a key or a value.
  **Batches with single flight.** ``get_or_create_many`` answers cached
  links at once; each missing key is either joined (another caller on this event loop is
  already creating it — identical ``trs``, ``marker``, URL and ``sub_id`` only) or
  registered as this caller's own. Own keys are created by ONE background task, in
  requests of at most ``MAX_LINKS_PER_REQUEST`` links (``create_batch`` is called once per
  request; it is where the caller takes a budget slot). Before each request the cache is
  checked again. The first failing request fails its keys and every later own key with
  the same error and stops (no further request is sent); nothing of a failure is stored.
  Every registration is removed when the task ends, also on an error or cancellation, so
  no waiter hangs: a waiter's own cancellation does not cancel the shared work (shield),
  and a cancelled task cancels the waiters of its unsettled keys.
* ``is_valid_sub_id`` — a ``sub_id`` is accepted only if it is one of ``SUB_IDS``, a fixed
  set of internal labels. The allowlist is the project's own rule so that no Telegram id,
  name, e-mail or other user data can ever be sent, and so that cache keys (which include
  ``sub_id``) cannot be split by arbitrary values. A new label needs a reviewed code change.
  Every label also satisfies the earlier safe format (1..``SUB_ID_MAX_LENGTH`` of
  ``[A-Za-z0-9_-]`` with a letter) and the characters allowed in a SubID (Latin letters,
  digits and ``_``): nothing to escape in a URL or a query.
* ``TrafficSource`` — the traffic sources, each its own Travelpayouts project:
  ``telegram_bot``, ``telegram_miniapp`` and, the public website ``travel_assistant_web``.
  Each has exactly one ``sub_id`` (its own value, ``SUB_ID_OF``) and one settings prefix
  (``CONFIG_PROJECT``). A source is accepted only as a member of the enum
  (``checked_source``): text — such as a value a client sent — is refused, never converted,
  so a client can never choose a project, a marker or a ``trs``. The server code that serves
  a request names its source itself (the Mini App's authenticated API, the website's guest
  endpoint, or the bot's handler).
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Final
from urllib.parse import urlsplit

from app.core.request_budget import Window
from app.core.ttl_cache import TtlCache
from app.modules.flights.search_url import DIRECT_SEARCH_HOST, SOURCE_HOSTS
from app.modules.outbound.targets import is_allowed_target

MAX_LINKS_PER_REQUEST: Final = 10
REQUESTS_PER_MINUTE_PER_MARKER: Final = 100

# Exact hosts a ``partner_url`` of the bot's project may have (a reviewed code change);
# none approved yet. Kept apart from ``SOURCE_HOSTS`` (what is sent) and from ``/out``'s
# ``ALLOWED_HOSTS``.
PARTNER_URL_HOSTS: Final[frozenset[str]] = frozenset()
# What the website's project sends: the documented search page. The bot's project keeps
# ``SOURCE_HOSTS``. It
# says nothing about the hosts that come back (``WEBSITE_PARTNER_URL_HOSTS``).
WEBSITE_SOURCE_HOSTS: Final[frozenset[str]] = frozenset({DIRECT_SEARCH_HOST})
# What the website's project may get back. It is a redirecting host, so it is taken from the
# Links API only, never from a client; it approves nothing for the others.
WEBSITE_PARTNER_URL_HOSTS: Final[frozenset[str]] = frozenset({"tp.media"})
# The Mini App's project (needs its own trs and a marker). The same search page and host as
# for the website's project. If the answer uses another host, the link is refused and the
# user gets the plain Aviasales link.
MINIAPP_SOURCE_HOSTS: Final[frozenset[str]] = frozenset({DIRECT_SEARCH_HOST})
MINIAPP_PARTNER_URL_HOSTS: Final[frozenset[str]] = frozenset({"tp.media"})
# Short-link domain: never a full link.
SHORT_LINK_DOMAIN: Final = "tp.st"


class TrafficSource(StrEnum):
    """A traffic source; each is a separate Travelpayouts project."""

    TELEGRAM_BOT = "telegram_bot"
    TELEGRAM_MINIAPP = "telegram_miniapp"
    WEBSITE = "travel_assistant_web"


# The one ``sub_id`` of each source: a fixed label, never user data.
SUB_ID_OF: Final[Mapping[TrafficSource, str]] = {
    TrafficSource.TELEGRAM_BOT: "telegram_bot",
    TrafficSource.TELEGRAM_MINIAPP: "telegram_miniapp",
    TrafficSource.WEBSITE: "travel_assistant_web",
}
# The settings of each source's project: PARTNER_LINKS_<P>_ENABLED, TRAVELPAYOUTS_<P>_TRS
# and TRAVELPAYOUTS_<P>_MARKER (``app.core.config.PARTNER_LINKS_PROJECTS``).
CONFIG_PROJECT: Final[Mapping[TrafficSource, str]] = {
    TrafficSource.TELEGRAM_BOT: "bot",
    TrafficSource.TELEGRAM_MINIAPP: "miniapp",
    TrafficSource.WEBSITE: "web",
}
# ``sub_id``: only these fixed internal labels are ever sent (see the module notes).
SUB_IDS: Final[frozenset[str]] = frozenset(SUB_ID_OF.values())
# Safe format every label must also have; 64 is our choice.
SUB_ID_MAX_LENGTH: Final = 64
_SUB_ID: Final = re.compile(r"[A-Za-z0-9_-]*[A-Za-z][A-Za-z0-9_-]*")

LINK_CACHE_TTL: Final = 24 * 60 * 60.0  # project choice; Travelpayouts states no expiry
LINK_CACHE_MAX: Final = 1_000


class PartnerLinkError(ValueError):
    """A partner link cannot be requested; the text is a fixed code."""


def is_short_link_host(host: str) -> bool:
    return host == SHORT_LINK_DOMAIN or host.endswith(f".{SHORT_LINK_DOMAIN}")


def acceptable_partner_url(url: object, allowed_hosts: frozenset[str] = PARTNER_URL_HOSTS) -> bool:
    """``True`` only for a full (not short) canonical https link on an approved host."""
    if not isinstance(url, str) or not is_allowed_target(url, allowed_hosts):
        return False
    return not is_short_link_host(urlsplit(url).netloc)


def is_safe_label(value: object) -> bool:
    """``True`` for 1..64 of ``[A-Za-z0-9_-]`` with at least one letter (format only)."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= SUB_ID_MAX_LENGTH
        and _SUB_ID.fullmatch(value) is not None
    )


def is_valid_sub_id(value: object) -> bool:
    """``True`` only for one of the fixed labels ``SUB_IDS`` (exact match)."""
    return type(value) is str and value in SUB_IDS and is_safe_label(value)


def checked_source(source: object) -> TrafficSource:
    """``source`` if it is a ``TrafficSource`` member, else ``PartnerLinkError``.

    Exact type: the text ``"telegram_bot"`` (equal to a member, as a ``StrEnum``) is
    refused, never converted — a source is never taken from what a client sent.
    """
    if type(source) is not TrafficSource:
        raise PartnerLinkError("unknown_source")
    return source


def sub_id_for(source: object) -> str:
    """The fixed ``sub_id`` of ``source`` (``PartnerLinkError`` for an unknown one)."""
    return SUB_ID_OF[checked_source(source)]


def check_link_batch(
    source_urls: Sequence[str], source_hosts: frozenset[str] = SOURCE_HOSTS
) -> tuple[str, ...]:
    """The URLs of one Links API request: 1..10, distinct, each an approved source URL."""
    batch = tuple(source_urls)
    if not batch:
        raise PartnerLinkError("empty_batch")
    if len(batch) > MAX_LINKS_PER_REQUEST:
        raise PartnerLinkError("too_many_links")
    if len(set(batch)) != len(batch):
        raise PartnerLinkError("duplicate_links")
    if not all(is_allowed_target(url, source_hosts) for url in batch):
        raise PartnerLinkError("source_host_not_approved")
    return batch


def split_into_batches(
    source_urls: Sequence[str], source_hosts: frozenset[str] = SOURCE_HOSTS
) -> list[tuple[str, ...]]:
    """Distinct source URLs in order, cut into requests of at most 10 links."""
    unique = tuple(dict.fromkeys(source_urls))  # first occurrence keeps its place
    if not unique:
        raise PartnerLinkError("empty_batch")
    return [
        check_link_batch(unique[i : i + MAX_LINKS_PER_REQUEST], source_hosts)
        for i in range(0, len(unique), MAX_LINKS_PER_REQUEST)
    ]


def links_windows(per_minute: int = REQUESTS_PER_MINUTE_PER_MARKER) -> tuple[Window, ...]:
    """The sliding window of the Links API limit, for ``request_budget.refusal``. Counted
    per ``marker``; separate from the ``month-matrix`` budget (240 / 60 s)."""
    if type(per_minute) is not int or not 1 <= per_minute <= REQUESTS_PER_MINUTE_PER_MARKER:
        raise ValueError("per_minute must be 1..100")
    return (Window("links_rate_limited", per_minute, timedelta(seconds=60)),)


type LinkKey = tuple[str, str, str, str | None]  # trs, marker, source URL, sub_id
type CreateLink = Callable[[], Awaitable[str | None]]

# Reasons of a ``LinkRefusal`` given by the cache itself.
MISSING_RESULT: Final = "missing_result"
PARTNER_URL_REJECTED: Final = "partner_url_rejected"


@dataclass(frozen=True, slots=True)
class LinkRefusal:
    """No usable link for one source URL; ``reason`` is a fixed code."""

    reason: str


type LinkResult = str | LinkRefusal
# One provider request: the source URLs (1..10) → a result per URL (missing → refusal).
type CreateBatch = Callable[[tuple[str, ...]], Awaitable[Mapping[str, LinkResult]]]
type _Flight = tuple[asyncio.AbstractEventLoop, LinkKey]


def _consume_outcome(future: asyncio.Future[LinkResult]) -> None:
    """Mark an error as retrieved when no caller waits any more (no asyncio warning)."""
    if not future.cancelled():
        future.exception()


class PartnerLinkCache:
    """Accepted partner links by (trs, marker, source URL, sub_id); see the module notes."""

    def __init__(
        self,
        *,
        ttl: float = LINK_CACHE_TTL,
        max_entries: int = LINK_CACHE_MAX,
        clock: Callable[[], float] = time.monotonic,
        source_hosts: frozenset[str] = SOURCE_HOSTS,
        partner_hosts: frozenset[str] = PARTNER_URL_HOSTS,
    ) -> None:
        self._cache: TtlCache[LinkKey, str] = TtlCache(
            ttl=ttl, max_entries=max_entries, clock=clock
        )
        self._source_hosts = source_hosts
        self._partner_hosts = partner_hosts
        self._flights: dict[_Flight, asyncio.Future[LinkResult]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"PartnerLinkCache({self._cache!r}, in_flight={self.in_flight})"

    def __len__(self) -> int:
        return len(self._cache)

    @property
    def in_flight(self) -> int:
        """Keys being created right now (registrations; 0 when idle)."""
        with self._lock:
            return len(self._flights)

    def clear(self) -> None:
        self._cache.clear()

    def _key(self, trs: str, marker: str, source_url: str, sub_id: str | None) -> LinkKey:
        for value in (trs, marker):
            if not isinstance(value, str) or not value or not value.isascii():
                raise PartnerLinkError("invalid_partner_ids")
        if not is_allowed_target(source_url, self._source_hosts):
            raise PartnerLinkError("source_host_not_approved")
        if sub_id is not None and not is_valid_sub_id(sub_id):
            raise PartnerLinkError("invalid_sub_id")
        return (trs, marker, source_url, sub_id)

    async def get_or_create_many(
        self,
        *,
        trs: str,
        marker: str,
        source_urls: Sequence[str],
        create_batch: CreateBatch,
        sub_id: str | None = None,
    ) -> tuple[LinkResult, ...]:
        """One result per source URL, in order (a repeated URL gets the same result).

        Every key is checked before anything starts (``PartnerLinkError``). A cached link is
        answered without ``create_batch``; see the module notes for the rest. An error of a
        request reaches every caller waiting for one of its keys and is never stored.
        """
        keys = [self._key(trs, marker, url, sub_id) for url in source_urls]
        if not keys:
            raise PartnerLinkError("empty_batch")
        loop = asyncio.get_running_loop()
        found: dict[LinkKey, LinkResult] = {}
        waiting: dict[LinkKey, asyncio.Future[LinkResult]] = {}
        own: list[LinkKey] = []
        with self._lock:  # no await inside: check and registration are one step
            for key in dict.fromkeys(keys):
                hit = self._cache.peek(key)
                if hit is not None:
                    found[key] = hit
                    continue
                flight = self._flights.get((loop, key))
                if flight is None:
                    flight = loop.create_future()
                    flight.add_done_callback(_consume_outcome)
                    self._flights[(loop, key)] = flight
                    own.append(key)
                waiting[key] = flight
        if own:
            task = loop.create_task(self._create(loop, tuple(own), create_batch))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        for key, flight in waiting.items():
            found[key] = await asyncio.shield(flight)
        return tuple(found[key] for key in keys)

    async def _create(
        self, loop: asyncio.AbstractEventLoop, keys: tuple[LinkKey, ...], create_batch: CreateBatch
    ) -> None:
        """Create ``keys`` (registered by one caller) in requests of at most 10 links."""
        try:
            for start in range(0, len(keys), MAX_LINKS_PER_REQUEST):
                chunk = keys[start : start + MAX_LINKS_PER_REQUEST]
                missing = []
                for key in chunk:  # checked again: a link may have arrived meanwhile
                    hit = self._cache.peek(key)
                    if hit is None:
                        missing.append(key)
                    else:
                        self._settle(loop, key, hit)
                if not missing:
                    continue
                try:
                    results = await create_batch(tuple(key[2] for key in missing))
                except Exception as error:  # noqa: BLE001 - handed to every waiter as is
                    for key in keys[start:]:
                        self._settle(loop, key, error)
                    return
                for key in missing:
                    self._settle(loop, key, self._accept(key, results))
        finally:
            with self._lock:
                left = [self._flights.pop((loop, key), None) for key in keys]
            for flight in left:
                if flight is not None and not flight.done():
                    flight.cancel()

    def _accept(self, key: LinkKey, results: Mapping[str, LinkResult]) -> LinkResult:
        """The result for ``key``: an acceptable link is stored; anything else refused."""
        value = results.get(key[2]) if isinstance(results, Mapping) else None
        if isinstance(value, str):
            if not acceptable_partner_url(value, self._partner_hosts):
                return LinkRefusal(PARTNER_URL_REJECTED)
            self._cache.put(key, value)
            return value
        return value if isinstance(value, LinkRefusal) else LinkRefusal(MISSING_RESULT)

    def _settle(
        self, loop: asyncio.AbstractEventLoop, key: LinkKey, outcome: LinkResult | Exception
    ) -> None:
        with self._lock:
            flight = self._flights.pop((loop, key), None)
        if flight is None or flight.done():
            return
        if isinstance(outcome, Exception):
            flight.set_exception(outcome)
        else:
            flight.set_result(outcome)

    async def get_or_create(
        self,
        *,
        trs: str,
        marker: str,
        source_url: str,
        create: CreateLink,
        sub_id: str | None = None,
    ) -> str | None:
        """One link: the cached one, or ``create()``'s if it is acceptable; else ``None``.

        ``create`` is called at most once for identical concurrent requests on one event
        loop; its exceptions reach every waiting caller and are never stored.
        """

        async def batch(urls: tuple[str, ...]) -> Mapping[str, LinkResult]:
            url = await create()
            return {urls[0]: url if isinstance(url, str) else LinkRefusal(MISSING_RESULT)}

        (result,) = await self.get_or_create_many(
            trs=trs, marker=marker, source_urls=[source_url], create_batch=batch, sub_id=sub_id
        )
        return result if isinstance(result, str) else None
