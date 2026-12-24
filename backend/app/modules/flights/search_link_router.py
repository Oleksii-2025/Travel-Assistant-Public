"""The way on to Aviasales: ``POST /api/v1/flights/search-link``. The step from a flight
search to current offers and a purchase: a signed ``/out`` link for the route, the dates,
one way or return, the cabin and the passengers of the form. The server decides which of two
kinds it is; the client cannot ask for one. **Partner link**, while the caller's own project
is on: ``PARTNER_LINKS_WEB_ENABLED`` for a website guest, ``PARTNER_LINKS_MINIAPP_ENABLED``
for a Telegram user. The search page is converted by the Travelpayouts Links API for that
project only (its own ``trs``, marker and ``sub_id``), through ``links_router`` and so with
the same cache, shared request budget, pause and checks as ``/flights/partner-link``. No
token, marker, ``trs`` or ``sub_id``, no commission and no outgoing request: only text built
here. Common rules: The client can send neither a host nor a URL (unknown fields: 422).
**Who gets which link.** The server knows the caller from the session: a guest is the
website, a Telegram user the Mini App. Neither ever gets a link of the other's project, and
the other project's switch changes nothing. The Mini App so needs no build switch of its
own; ``/flights/partner-link`` stays for ``VITE_PARTNER_LINKS_ENABLED``. **Off by default.**
503 ``service_unavailable`` (``retryable: false``) unless ``FLIGHTS_ENABLED`` and
``AVIASALES_SEARCH_LINKS_ENABLED`` are on and signed links can be built
(``OUTBOUND_SIGNING_KEY`` and ``MINIAPP_URL``). ``GET /api/v1/me`` reports the same.
**Answer.** ``{"url": <signed /out link> | null, "partner": bool}``; ``partner`` is true
only for a verified partner link, so the website can say so. ``null`` also for a search the
documented format cannot express (a date in the past or more than 364 days ahead). Nothing
about offers, prices or seats is claimed.
"""

from __future__ import annotations

from datetime import datetime
from typing import Final

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.core.errors import ApiError
from app.modules.auth.dependencies import Caller, GuestUser
from app.modules.flights.links_router import (
    NO_STORE,
    SOURCE,
    WEBSITE,
    ZURICH,
    PartnerLinkRequest,
    invalid_search,
    partner_links_ready,
    partner_links_switched_on,
    search_request,
    signed_partner_link,
)
from app.modules.flights.search_url import DIRECT_SEARCH_HOST, SearchUrlError, search_url
from app.modules.outbound.links import OutboundLinkBuilder
from app.modules.outbound.targets import is_allowed_target

router = APIRouter(prefix="/flights", tags=["flights"])


class SearchLinkResponse(BaseModel):
    # A signed /out link, or null: show no button.
    url: str | None
    # Whether ``url`` leads to a verified partner link (false for the plain page and null).
    partner: bool


_ERRORS_DOC: Final = {
    401: {"description": "No valid session"},
    422: {"description": "Invalid request (field names only)"},
    429: {"description": "Limit of the private API reached (Retry-After)"},
    503: {"description": "Search links switched off or not configured for this caller"},
}


def _builder(state: object) -> OutboundLinkBuilder | None:
    """The ``/out`` builder when the search links are switched on, else ``None``."""
    settings = getattr(state, "settings", None)
    if getattr(settings, "flights_enabled", False) is not True:
        return None
    if getattr(settings, "aviasales_search_links_enabled", False) is not True:
        return None
    outbound: OutboundLinkBuilder | None = getattr(state, "outbound_links", None)
    return outbound if isinstance(outbound, OutboundLinkBuilder) else None


def search_links_available(state: object, *, guest: bool) -> bool:
    if _builder(state) is None:
        return False
    source = WEBSITE if guest else SOURCE  # the caller's own project, never another
    if partner_links_switched_on(state, source):
        return partner_links_ready(state, source) is not None
    return is_allowed_target(f"https://{DIRECT_SEARCH_HOST}/")


@router.post("/search-link", response_model=SearchLinkResponse, responses=_ERRORS_DOC)
async def search_link(request: Request, user: Caller, body: PartnerLinkRequest) -> JSONResponse:
    """The signed link of one search, or ``null`` (see the module notes)."""
    state = request.app.state
    outbound = _builder(state)
    guest = isinstance(user, GuestUser)
    if outbound is None or not search_links_available(state, guest=guest):
        raise _unavailable()
    refused = invalid_search(body)
    if refused is not None:
        return refused
    now = float(state.clock())
    source = WEBSITE if guest else SOURCE  # the caller's own project, never another
    if not partner_links_switched_on(state, source):
        return _answer(_plain(outbound, body, now), partner=False)
    ready = partner_links_ready(state, source)
    if ready is None:
        raise _unavailable()
    links, outbound = ready
    url = await signed_partner_link(source, links, outbound, body, now)
    return _answer(url, partner=url is not None)


def _plain(outbound: OutboundLinkBuilder, body: PartnerLinkRequest, now: float) -> str | None:
    try:
        target = search_url(
            search_request(body),
            today=datetime.fromtimestamp(now, ZURICH).date(),
            host=DIRECT_SEARCH_HOST,
            allowed_hosts=frozenset({DIRECT_SEARCH_HOST}),
        )
    except SearchUrlError:
        return None
    return outbound.link(target, now=now)


def _unavailable() -> ApiError:
    return ApiError(503, "service_unavailable", retryable=False, headers=NO_STORE)


def _answer(url: str | None, *, partner: bool) -> JSONResponse:
    content = SearchLinkResponse(url=url, partner=partner).model_dump()
    return JSONResponse(content=content, headers=NO_STORE)
