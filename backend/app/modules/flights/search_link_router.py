"""``POST /api/v1/flights/search-link``. The client can send neither a host nor a URL
(unknown fields: 422). **Off by default.** 503 ``service_unavailable`` (``retryable:
false``) unless ``FLIGHTS_ENABLED`` and ``AVIASALES_SEARCH_LINKS_ENABLED`` are on and signed
links can be built (``OUTBOUND_SIGNING_KEY`` and ``MINIAPP_URL``). ``GET /api/v1/me``
reports the same. Nothing about offers, prices or seats is claimed.
"""

from __future__ import annotations

from datetime import datetime
from typing import Final

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.core.errors import ApiError
from app.modules.auth.dependencies import Caller, GuestUser
from app.modules.flights.links_router import (
    NO_STORE,
    ZURICH,
    PartnerLinkRequest,
    PartnerLinkResponse,
    invalid_search,
)
from app.modules.flights.search_url import (
    DIRECT_SEARCH_HOST,
    SearchCabin,
    SearchRequest,
    SearchUrlError,
    search_url,
)
from app.modules.outbound.links import OutboundLinkBuilder
from app.modules.outbound.targets import is_allowed_target

router = APIRouter(prefix="/flights", tags=["flights"])

_ERRORS_DOC: Final = {
    401: {"description": "No valid session"},
    422: {"description": "Invalid request (field names only)"},
    429: {"description": "Limit of the private API reached (Retry-After)"},
    503: {"description": "Search links switched off, not configured or not for this caller"},
}


def _builder(state: object) -> OutboundLinkBuilder | None:
    settings = getattr(state, "settings", None)
    if getattr(settings, "flights_enabled", False) is not True:
        return None
    if getattr(settings, "aviasales_search_links_enabled", False) is not True:
        return None
    outbound: OutboundLinkBuilder | None = getattr(state, "outbound_links", None)
    if not isinstance(outbound, OutboundLinkBuilder):
        return None
    return outbound if is_allowed_target(f"https://{DIRECT_SEARCH_HOST}/") else None


def search_links_available(state: object) -> bool:
    return _builder(state) is not None


@router.post("/search-link", response_model=PartnerLinkResponse, responses=_ERRORS_DOC)
def search_link(request: Request, user: Caller, body: PartnerLinkRequest) -> JSONResponse:
    outbound = _builder(request.app.state)
    if outbound is None or not isinstance(user, GuestUser):
        raise ApiError(503, "service_unavailable", retryable=False, headers=NO_STORE)
    refused = invalid_search(body)
    if refused is not None:
        return refused
    now = float(request.app.state.clock())
    search = SearchRequest(
        origin=body.origin,
        destination=body.destination,
        depart=body.depart_date,
        return_date=body.return_date,
        cabin=SearchCabin(body.cabin),
        adults=body.adults,
        children=body.children,
        infants=body.infants,
    )
    try:
        target = search_url(
            search,
            today=datetime.fromtimestamp(now, ZURICH).date(),
            host=DIRECT_SEARCH_HOST,
            allowed_hosts=frozenset({DIRECT_SEARCH_HOST}),
        )
    except SearchUrlError:
        url = None
    else:
        url = outbound.link(target, now=now)
    return JSONResponse(content=PartnerLinkResponse(url=url).model_dump(), headers=NO_STORE)
