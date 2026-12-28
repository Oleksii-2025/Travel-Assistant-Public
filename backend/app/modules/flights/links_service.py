"""Partner links: cache + request budget + Links API client together.

Wired for the Mini App and the website: ``create_app`` builds
``PartnerLinks`` for ``TELEGRAM_MINIAPP`` and ``WEBSITE`` (``sources=``); the callers are
``POST /api/v1/flights/partner-link`` and, for website guests, ``/flights/search-link``,
both through ``links_router``. The bot does not use it; there is no global instance.

**Separate projects.** The bot, the Mini App and the website are separate traffic
sources and separate Travelpayouts projects (``partner_links.TrafficSource``). There is ONE
implementation — this service, its client and its budget — and one INSTANCE of it per
project that is switched on, each with that project's own ``trs`` and marker, its own
cache (and its keys hold ``trs``, marker and ``sub_id`` too) and the shared PostgreSQL
budget, counted per marker. ``PartnerLinks`` (below) is the one entry point for the
application: ``PartnerLinks.from_settings`` builds the services through
``PartnerLinksService.from_settings(..., source=...)``; ``get_links(source, urls)`` and
``search_link(source, request, today=...)`` take the source as a ``TrafficSource`` member
named by server code (never text from a client) and send that source's fixed ``sub_id``.
A source whose project is off gets nothing: no other project is used instead, and no
other marker is a fallback. With several projects on, their ``trs`` must differ (checked by
the settings and again here). Their marker may be the same: it is the id of the Travelpayouts
account. The Links API counts its limit per marker, so such projects share one budget of 80
POSTs per 60 s and one pause after a 429; caches and ``sub_id`` stay separate, and a source
whose request is refused gives the plain link. No real call is made
while the switches are off (the default). The website and the Mini App have their own
host lists; the bot's are empty, so a service built for it sends nothing.

**Factory.** ``PartnerLinksService.from_settings(settings, database)`` is the one place that
builds the service for the application, and the only caller of
``PartnerLinksClient.from_settings``. It returns ``None`` — and builds nothing, no HTTP
client and no budget — only when ``PARTNER_LINKS_ENABLED`` is off (the default). When it is
on, a missing database or a missing or invalid ``TRAVELPAYOUTS_API_TOKEN``,
``TRAVELPAYOUTS_MARKER``, ``TRAVELPAYOUTS_TRS`` or ``DATABASE_URL`` raises
``ConfigurationError`` naming the variables (never values) — never a silent switch-off.
``Settings`` already refuses such a configuration when it is loaded; the factory checks
again for settings built any other way. Otherwise the budget is always
``links_budget.PostgresLinksBudget`` over that database (80 POSTs per 60 s per marker and
the shared pause after a 429; migrations ``0004`` and ``0005``); there is no local or
in-memory fallback. The constructor still takes the budget as a required argument, so tests
can inject a fake; ``tests/test_flights_links_architecture.py`` checks that application code
builds the client only through this factory.

``get_links(source_urls, sub_id=...)`` runs, in this order:

1. checks every source URL (approved source host) and ``sub_id`` (``is_valid_sub_id``:
   one of the fixed labels ``partner_links.SUB_IDS``, never user data) before anything
   else — ``PartnerLinkError``, no cache entry, no budget slot, nothing is sent. At most
   ``MAX_LINKS_PER_CALL`` (10) distinct source URLs per call, else
   ``PartnerLinkError("too_many_links")`` before the cache and the budget. So one call
   costs at most one POST and one budget slot of 80, and is bounded in time (one
   ``acquire`` and one POST); the only planned caller needs one link per search;
2. asks ``PartnerLinkCache.get_or_create_many``: cached links are answered at once and
   take no budget; a link already being created by an identical concurrent request
   (same ``trs``, ``marker``, URL, ``sub_id``) is waited for, not created twice;
3. for the links still missing, the cache checks itself again and calls ``_send`` once
   (one request of at most 10 links);
4. ``_send`` takes ONE budget slot for the marker (a request of 10 links is one request,
   whatever happens to each link), then sends one POST through ``PartnerLinksClient`` —
   never retried. A refused or failing budget sends nothing: ``ProviderRateLimited``
   (full window ``links_budget_exhausted``, or the shared pause ``links_paused``) /
   ``ProviderUnavailable`` (any unexpected budget error is turned into
   ``links_budget_unavailable``: fail closed). Every batch takes its own slot, so a pause
   recorded meanwhile stops the next batch;
   * HTTP 429: the client's ``LinksRateLimited`` carries the parsed
     ``Retry-After``; the service records the pause for the marker through the budget
     (``pause``, PostgreSQL, database time, never shortened) and raises
     ``LinksRateLimited`` with ``retry_after`` = seconds until the shared pause ends. If
     the pause cannot be recorded, it raises ``links_pause_unavailable``
     (``ProviderUnavailable``, the 429 kept as ``__cause__``): fail closed, never a link.
     Nothing is retried; the 429 is never cached. If the process dies between the 429
     and the record, the pause is not shared: other processes learn of the limit from
     their own 429 (the 20 % reserve makes that unlikely);
   * 401 / 403, 5xx, a timeout or a network failure: this service then sends
     nothing for a while (``links_cooldown``: 15 minutes / 1 minute). Calls meanwhile end at once
     with ``links_cooldown`` (``ProviderUnavailable``), before the budget. In the memory of
     this process and of this project only; cached links are still answered, and a restart
     (needed anyway for a corrected token) ends it;
5. the client's per-link results become cache input: a created link is checked again by
   the cache (``acceptable_partner_url``) and only then stored; failed links, refused
   URLs and errors are never stored;
6. one ``LinkOutcome`` per input URL, in the input order (a repeated URL gets the same
   outcome; partial success stays visible).

Logs: fixed reason codes and counts only — never a URL, ``sub_id``, marker or token.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import date
from typing import TYPE_CHECKING, Final, Self

import httpx

from app.core.config import ConfigurationError
from app.core.errors import ProviderError
from app.db.session import Database
from app.modules.flights.links_budget import (
    LinksRequestBudget,
    PostgresLinksBudget,
    links_budget_unavailable,
    links_pause_unavailable,
)
from app.modules.flights.links_client import (
    CreatedLink,
    FailedLink,
    LinkOutcome,
    LinksRateLimited,
    PartnerLinksClient,
)
from app.modules.flights.links_cooldown import LinksCooldown
from app.modules.flights.partner_links import (
    CONFIG_PROJECT,
    MAX_LINKS_PER_REQUEST,
    MINIAPP_PARTNER_URL_HOSTS,
    MINIAPP_SOURCE_HOSTS,
    PARTNER_URL_HOSTS,
    WEBSITE_PARTNER_URL_HOSTS,
    WEBSITE_SOURCE_HOSTS,
    LinkRefusal,
    LinkResult,
    PartnerLinkCache,
    PartnerLinkError,
    TrafficSource,
    acceptable_partner_url,
    checked_source,
    is_valid_sub_id,
    sub_id_for,
)
from app.modules.flights.search_url import (
    SOURCE_HOSTS,
    SearchRequest,
    SearchUrlError,
    search_url,
)

# One call is at most one Links API request (one budget slot).
MAX_LINKS_PER_CALL: Final = MAX_LINKS_PER_REQUEST

if TYPE_CHECKING:
    from app.core.config import Settings

logger = logging.getLogger(__name__)


def source_hosts(source: TrafficSource) -> frozenset[str]:
    """The approved hosts of the search URLs ``source``'s project may send."""
    if checked_source(source) is TrafficSource.WEBSITE:
        return WEBSITE_SOURCE_HOSTS
    return MINIAPP_SOURCE_HOSTS if source is TrafficSource.TELEGRAM_MINIAPP else SOURCE_HOSTS


def accepted_partner_hosts(source: TrafficSource) -> frozenset[str]:
    """The approved hosts of the partner links ``source``'s project may get back."""
    if checked_source(source) is TrafficSource.WEBSITE:
        return WEBSITE_PARTNER_URL_HOSTS
    miniapp = source is TrafficSource.TELEGRAM_MINIAPP
    return MINIAPP_PARTNER_URL_HOSTS if miniapp else PARTNER_URL_HOSTS


class PartnerLinksService:
    """Partner links for approved source URLs; see the module notes. ``async with``."""

    def __init__(
        self,
        client: PartnerLinksClient,
        budget: LinksRequestBudget,
        cache: PartnerLinkCache | None = None,
        *,
        cooldown: LinksCooldown | None = None,
    ) -> None:
        if not isinstance(client, PartnerLinksClient):
            raise TypeError("client must be a PartnerLinksClient")
        # Never a service that could send without the shared budget and pause.
        if not callable(getattr(budget, "acquire", None)) or not callable(
            getattr(budget, "pause", None)
        ):
            raise TypeError("a Partner Links request budget is required")
        self._client = client
        self._budget = budget
        self._cache = cache if cache is not None else PartnerLinkCache()
        self._cooldown = cooldown if cooldown is not None else LinksCooldown()

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        database: Database | None,
        *,
        source: TrafficSource,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> PartnerLinksService | None:
        """The service of ``source``'s project, ``None`` if it is off, or
        ``ConfigurationError``.

        Nothing is built while PARTNER_LINKS_<P>_ENABLED of that project is off. While it is
        on, a missing database or an incomplete or invalid configuration of THAT project
        raises ``ConfigurationError`` (names only) before anything is built — never a
        partly configured service, never a silent switch-off, never the other project's
        values. The budget is ``PostgresLinksBudget`` over ``database``, never anything
        else. ``transport`` replaces the network in tests only.
        """
        project = CONFIG_PROJECT[checked_source(source)]
        switch = f"PARTNER_LINKS_{project.upper()}_ENABLED"
        if not settings.partner_links_on(project):
            return None
        problems = settings.partner_links_project_problems(project)
        if problems:
            raise ConfigurationError(
                f"{switch} is on, but these are missing or invalid: " + ", ".join(problems)
            )
        if not isinstance(database, Database):
            raise ConfigurationError(f"{switch} is on, but there is no database")
        client = PartnerLinksClient.from_settings(settings, source=source, transport=transport)
        cache = PartnerLinkCache(
            source_hosts=source_hosts(source), partner_hosts=accepted_partner_hosts(source)
        )
        return cls(client, PostgresLinksBudget(database), cache)

    def __repr__(self) -> str:
        return "PartnerLinksService()"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_links(
        self, source_urls: Sequence[str], *, sub_id: str
    ) -> tuple[LinkOutcome, ...]:
        """One outcome per source URL, in order; see the module notes."""
        if not is_valid_sub_id(sub_id):
            raise PartnerLinkError("invalid_sub_id")
        urls = tuple(source_urls)
        if len(set(urls)) > MAX_LINKS_PER_CALL:
            raise PartnerLinkError("too_many_links")  # before the cache and the budget

        async def send(batch: tuple[str, ...]) -> Mapping[str, LinkResult]:
            return await self._send(batch, sub_id)

        results = await self._cache.get_or_create_many(
            trs=str(self._client.trs),
            marker=str(self._client.marker),
            source_urls=urls,
            create_batch=send,
            sub_id=sub_id,
        )
        return tuple(
            CreatedLink(url, result) if isinstance(result, str) else FailedLink(url, result.reason)
            for url, result in zip(urls, results, strict=True)
        )

    async def _send(self, batch: tuple[str, ...], sub_id: str) -> Mapping[str, LinkResult]:
        self._cooldown.check()
        await self._acquire()
        try:
            outcomes = await self._client.create_links(batch, sub_id=sub_id)
        except LinksRateLimited as limited:
            error = await self._paused(limited)
            # The safe cause (the bare 429) or none; never the httpx context.
            raise error from error.__cause__
        except ProviderError as failure:
            self._cooldown.after(failure)
            raise
        return {
            outcome.source_url: (
                outcome.partner_url
                if isinstance(outcome, CreatedLink)
                else LinkRefusal(outcome.reason)
            )
            for outcome in outcomes
        }

    async def _acquire(self) -> None:
        try:
            await self._budget.acquire(self._client.marker)
        except ProviderError as error:
            logger.warning("Partner Links budget refused: %s", error.reason)
            raise
        except Exception as failure:  # noqa: BLE001 - any other failure fails closed
            unexpected = type(failure).__name__
        else:
            return
        # Raised outside the handler: no chained budget error.
        logger.warning("Partner Links budget unavailable: %s", unexpected)
        raise links_budget_unavailable() from None

    async def _paused(self, limited: LinksRateLimited) -> ProviderError:
        """After a 429 (never retried): the error to raise.

        The shared pause recorded → ``LinksRateLimited`` with the seconds left of it. Not
        recorded (any failure, or an answer that is not a positive ``int``) → fail closed
        with ``links_pause_unavailable``, the bare 429 as ``__cause__`` (no header, URL or
        token). Only class names are logged.
        """
        try:
            seconds = await self._budget.pause(self._client.marker, limited.retry_after_hint)
            if type(seconds) is not int or seconds < 1:
                raise TypeError("the pause must be a positive number of seconds")
        except Exception as failure:  # noqa: BLE001 - any failure must fail closed
            logger.warning(
                "Partner Links HTTP 429: shared pause not recorded (%s); request refused",
                type(failure).__name__,
            )
            error = links_pause_unavailable()
            error.__cause__ = LinksRateLimited(limited.status_code)
            return error
        return LinksRateLimited(limited.status_code, retry_after=seconds)


class PartnerLinks:
    """The application's one entry point to partner links; ``async with``.

    Holds one ``PartnerLinksService`` per traffic source whose project is on. Every call
    names its source as a ``TrafficSource`` member: text is refused (``unknown_source``),
    a source whose project is off is refused (``project_off``) — no other project and no
    shared marker is ever used instead. Each source sends only its own fixed ``sub_id``.
    """

    def __init__(self, services: Mapping[TrafficSource, PartnerLinksService]) -> None:
        checked: dict[TrafficSource, PartnerLinksService] = {}
        for source, service in services.items():
            if not isinstance(service, PartnerLinksService):
                raise TypeError("services must be PartnerLinksService instances")
            checked[checked_source(source)] = service
        clients = [service._client for service in checked.values()]
        # Two sources never share a trs (one project per source). A shared marker is fine: the
        # budget in PostgreSQL is counted per marker, so together they stay within its limit.
        if len({client.trs for client in clients}) != len(clients):
            raise ConfigurationError("two Partner Links projects share one trs")
        if len({id(service) for service in checked.values()}) != len(checked):
            raise ConfigurationError("two Partner Links projects share one service")
        self._services = checked

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        database: Database | None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sources: tuple[TrafficSource, ...] = tuple(TrafficSource),
    ) -> PartnerLinks:
        """The services of every project of ``sources`` that is on (possibly none), or
        ``ConfigurationError`` (names only) before anything is built. ``sources`` limits
        what is built (the application builds the Mini App's only); the whole
        configuration is still checked."""
        errors = settings.partner_links_errors()
        if errors:
            raise ConfigurationError("; ".join(errors))
        chosen = {checked_source(source) for source in sources}
        services: dict[TrafficSource, PartnerLinksService] = {}
        for source in TrafficSource:
            if source not in chosen:
                continue
            service = PartnerLinksService.from_settings(
                settings, database, source=source, transport=transport
            )
            if service is not None:
                services[source] = service
        return PartnerLinks(services)

    def __repr__(self) -> str:
        return "PartnerLinks()"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        for service in self._services.values():
            await service.aclose()

    def is_on(self, source: TrafficSource) -> bool:
        """Whether ``source``'s project is on (``PartnerLinkError`` for an unknown one)."""
        return checked_source(source) in self._services

    def partner_hosts(self, source: TrafficSource) -> frozenset[str]:
        """The partner hosts ``source``'s project accepts (its cache's list); empty for a
        project that is off. Only for checks: never widened here."""
        service = self._services.get(checked_source(source))
        return frozenset() if service is None else service._cache._partner_hosts

    def _service(self, source: TrafficSource) -> PartnerLinksService:
        service = self._services.get(checked_source(source))
        if service is None:
            raise PartnerLinkError("project_off")
        return service

    async def get_links(
        self, source: TrafficSource, source_urls: Sequence[str]
    ) -> tuple[LinkOutcome, ...]:
        """``PartnerLinksService.get_links`` of ``source``'s project, with its ``sub_id``."""
        service = self._service(source)
        return await service.get_links(source_urls, sub_id=sub_id_for(source))

    async def search_link(
        self, source: TrafficSource, request: SearchRequest, *, today: date
    ) -> str | None:
        """The full partner link of one route search, or ``None``: show no button.

        ``None`` (with a fixed reason code in the log, never a URL, marker or ``trs``)
        when the source's project is off, no single approved source host exists, the
        route, dates or passengers cannot be expressed, the URL fails the strict rules,
        the budget or the shared pause refuses, the Links API fails or answers 429, or
        the link was not created or not accepted. An unknown source is an error
        (``PartnerLinkError``), never a fallback. Never a short link; nothing is retried.
        """
        if not self.is_on(source):
            logger.info("Partner Links search link: none (project_off)")
            return None
        approved = source_hosts(source)
        if len(approved) != 1:
            logger.info("Partner Links search link: none (no_approved_source_host)")
            return None
        (host,) = approved
        try:
            url = search_url(request, today=today, host=host, allowed_hosts=approved)
            (outcome,) = await self.get_links(source, [url])
        except (SearchUrlError, PartnerLinkError) as refused:
            logger.info("Partner Links search link: none (%s)", refused)
            return None
        except ProviderError as failed:
            logger.warning("Partner Links search link: none (%s)", failed.reason)
            return None
        # Checked once more against the hosts of this project's own cache.
        hosts = self._services[source]._cache._partner_hosts
        if not isinstance(outcome, CreatedLink) or not acceptable_partner_url(
            outcome.partner_url, hosts
        ):
            logger.info("Partner Links search link: none (link_not_created)")
            return None
        return outcome.partner_url
