"""Partner link of one flight search for the Mini App:
``POST /api/v1/flights/partner-link``.

The one way the application hands out an Aviasales partner link. It is asked for only by
an explicit action of the user (the search button of the Mini App), never on render.

* **Private.** ``/api/v1/*`` needs a Mini App session (``SessionAuthMiddleware``); a
  request without one is refused before this router runs. ``Cache-Control: no-store`` on
  every answer (``install_no_store`` on ``/api/v1/flights`` and here).
* **Mini App only.** The traffic source is fixed by the server:
  ``TrafficSource.TELEGRAM_MINIAPP``. The body has no source, ``sub_id``, ``trs``, marker,
  host or URL field, and unknown fields are refused (422), so a client cannot name another
  project, label or address. The bot project is never used, not even as a fallback.
* **Off unless everything is approved.** 503 ``service_unavailable`` (``retryable:
  false``, nothing built, nothing sent) while any of these is missing: ``FLIGHTS_ENABLED``,
  ``PARTNER_LINKS_MINIAPP_ENABLED`` with its service, signed ``/out`` links
  (``OUTBOUND_SIGNING_KEY`` and ``MINIAPP_URL``), exactly one approved source host
  (``MINIAPP_SOURCE_HOSTS``), at least one approved partner host
  (``MINIAPP_PARTNER_URL_HOSTS``), each of them a target ``/out`` accepts
  (``ALLOWED_HOSTS``). All three lists are project decisions; none is widened here.
* **Readiness in one place.** ``partner_links_ready`` makes every check above;
  the endpoint answers 503 when it returns ``None``, and ``GET /api/v1/me`` reports the same
  result as ``partner_links_available`` (a bool only), so the Mini App never offers a round
  trip the endpoint would refuse.
* **Input.** The validated search of the form: IATA codes (three upper-case latin
  letters, different), departure and optional return dates (``YYYY-MM-DD``), cabin
  ``economy`` | ``business``, adults 1–9, children and infants 0–9. Everything else about
  the URL (host, path, ``DDMM``, passenger digits, date window of 364 days) is decided by
  ``search_url`` through ``PartnerLinks.search_link``; errors: 422 with field names only.
* **Answer.** ``{"url": <signed /out link>}`` only for a full partner link that passed the
  partner host check of the Mini App project and the ``/out`` allowlist; otherwise
  ``{"url": null}`` — no button. Any refusal or provider failure (budget, pause after a 429,
  timeout, unusable answer, link not created) is ``null`` as well: no error code, no
  reason, never the raw partner URL alone, a token, ``trs`` or marker. Nothing is retried.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Final, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from app.core.errors import ApiError, error_body
from app.modules.auth.dependencies import SessionUser
from app.modules.flights import links_service
from app.modules.flights.links_service import PartnerLinks
from app.modules.flights.partner_links import (
    CONFIG_PROJECT,
    TrafficSource,
    acceptable_partner_url,
)
from app.modules.flights.router import IATA_PATTERN, _iso_date_text
from app.modules.flights.search_url import SearchCabin, SearchRequest
from app.modules.outbound.links import OutboundLinkBuilder
from app.modules.outbound.signing import OutboundLinkError
from app.modules.outbound.targets import is_allowed_target

ZURICH: Final = ZoneInfo("Europe/Zurich")
NO_STORE: Final = {"Cache-Control": "no-store"}
# Fixed by the server: this endpoint serves the Mini App and nothing else.
SOURCE: Final = TrafficSource.TELEGRAM_MINIAPP
# The website's project, used by ``search_link_router`` for guests only.
WEBSITE: Final = TrafficSource.WEBSITE

router = APIRouter(prefix="/flights", tags=["flights"])

IsoDay = Annotated[date, BeforeValidator(_iso_date_text)]


class PartnerLinkRequest(BaseModel):
    """The validated search; no source, label, host or URL can be sent."""

    model_config = ConfigDict(extra="forbid")

    origin: Annotated[str, Field(pattern=IATA_PATTERN, strict=True)]
    destination: Annotated[str, Field(pattern=IATA_PATTERN, strict=True)]
    depart_date: IsoDay
    return_date: IsoDay | None
    cabin: Literal["economy", "business"]
    adults: Annotated[int, Field(strict=True, ge=1, le=9)]
    children: Annotated[int, Field(strict=True, ge=0, le=9)]
    infants: Annotated[int, Field(strict=True, ge=0, le=9)]


class PartnerLinkResponse(BaseModel):
    # A signed /out link to the verified partner link, or null: show no button.
    url: str | None


_ERRORS_DOC: Final = {
    401: {"description": "No valid session"},
    422: {"description": "Invalid request (field names only)"},
    429: {"description": "Per-user limit of the private API reached (Retry-After)"},
    503: {"description": "Partner links switched off, not configured or not approved"},
}


@router.post("/partner-link", response_model=PartnerLinkResponse, responses=_ERRORS_DOC)
async def partner_link(
    request: Request, _user: SessionUser, body: PartnerLinkRequest
) -> JSONResponse:
    """The signed partner link of one search, or ``null`` (``PartnerLinks.search_link``)."""
    links, outbound = _ready(request)
    refused = invalid_search(body)
    if refused is not None:
        return refused
    now = float(request.app.state.clock())
    return _answer(await signed_partner_link(SOURCE, links, outbound, body, now))


# --- helpers ------------------------------------------------------------------------------


def search_request(body: PartnerLinkRequest) -> SearchRequest:
    """The search of a validated body (``search_url`` checks it again)."""
    return SearchRequest(
        origin=body.origin,
        destination=body.destination,
        depart=body.depart_date,
        return_date=body.return_date,
        cabin=SearchCabin(body.cabin),
        adults=body.adults,
        children=body.children,
        infants=body.infants,
    )


async def signed_partner_link(
    source: TrafficSource,
    links: PartnerLinks,
    outbound: OutboundLinkBuilder,
    body: PartnerLinkRequest,
    now: float,
) -> str | None:
    """The signed ``/out`` link to ``source``'s verified partner link of one search, or
    ``None`` (``search_link_router`` then gives the plain search page, stated as such)."""
    today = datetime.fromtimestamp(now, ZURICH).date()
    partner = await links.search_link(source, search_request(body), today=today)
    return _signed(partner, links, outbound, now, source)


def _unavailable() -> ApiError:
    return ApiError(503, "service_unavailable", retryable=False, headers=NO_STORE)


def partner_links_switched_on(state: object, source: TrafficSource) -> bool:
    """Whether the project of ``source`` is switched on in the settings, ready or not."""
    partner_links_on = getattr(getattr(state, "settings", None), "partner_links_on", None)
    return callable(partner_links_on) and partner_links_on(CONFIG_PROJECT[source]) is True


def partner_links_ready(
    state: object, source: TrafficSource = SOURCE
) -> tuple[PartnerLinks, OutboundLinkBuilder] | None:
    """The partner links of ``source`` (the Mini App's by default; the website's for
    ``search_link_router``) and the ``/out`` builder of an app's ``state`` when the
    endpoint would accept a request (see the module notes), else ``None``. Nothing is sent
    and nothing is logged. The one check of readiness: the endpoint (``_ready``) and
    ``GET /api/v1/me`` (``partner_links_available``) both use it."""
    settings = getattr(state, "settings", None)
    if getattr(settings, "flights_enabled", False) is not True:
        return None
    if not partner_links_switched_on(state, source):
        return None
    links: PartnerLinks | None = getattr(state, "partner_links", None)
    outbound: OutboundLinkBuilder | None = getattr(state, "outbound_links", None)
    if not isinstance(links, PartnerLinks) or not links.is_on(source):
        return None
    if not isinstance(outbound, OutboundLinkBuilder):
        return None
    # Read at call time: the approved lists are module constants.
    if len(links_service.source_hosts(source)) != 1:
        return None
    partner_hosts = links.partner_hosts(source)
    if not partner_hosts or not all(is_allowed_target(f"https://{h}/") for h in partner_hosts):
        return None
    return links, outbound


def partner_links_available(state: object) -> bool:
    """Whether the Mini App may offer the partner link (``partner_links_ready``): a bool
    only, never why not."""
    return partner_links_ready(state) is not None


def _ready(request: Request) -> tuple[PartnerLinks, OutboundLinkBuilder]:
    """The Mini App's partner links and the ``/out`` builder, or 503 before anything is
    looked at or sent (see the module notes)."""
    ready = partner_links_ready(request.app.state)
    if ready is None:
        raise _unavailable()
    return ready


def _signed(
    partner: str | None,
    links: PartnerLinks,
    outbound: OutboundLinkBuilder,
    now: float,
    source: TrafficSource,
) -> str | None:
    """The ``/out`` link of a partner link checked once more, or ``None``."""
    if partner is None:
        return None
    if not acceptable_partner_url(partner, links.partner_hosts(source)):
        return None
    if not is_allowed_target(partner):
        return None
    try:
        return outbound.link(partner, now=now)
    except OutboundLinkError:  # not expected: the target was checked above
        return None


def _answer(url: str | None) -> JSONResponse:
    content = PartnerLinkResponse(url=url).model_dump(mode="json")
    return JSONResponse(content=content, headers=NO_STORE)


def invalid_search(body: PartnerLinkRequest) -> JSONResponse | None:
    """422 for a search whose fields do not fit together, else ``None``."""
    if body.origin == body.destination:
        return _invalid("destination")
    if body.return_date is not None and body.return_date <= body.depart_date:
        return _invalid("return_date")
    return None


def _invalid(field: str) -> JSONResponse:
    body = error_body("validation_error")
    body["error"]["fields"] = [f"body.{field}"]
    return JSONResponse(status_code=422, content=body, headers=NO_STORE)
