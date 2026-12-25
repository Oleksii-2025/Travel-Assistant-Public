"""``GET /api/v1/places``: place autocomplete for the Mini App, and
``GET /api/v1/places/swiss-departures``: the Swiss departure airports.

Private: ``SessionAuthMiddleware`` requires a valid session before routing;
the endpoints get the user through ``Caller`` and show names in the user's
language (``users.language``, a website guest's ``Accept-Language``;
fallback en → fr → de → it, as in the bot).

Data come only from the local catalog. ``/places`` uses ``PlacesService.find``:
IATA code, name or alias in any of the five languages (also of the cities an airport
serves), then whole consecutive words, Latin spellings of Russian names and the beginning
of a name; nothing invented. ``kind=city`` also lists the cities of single airports; ``code``
is empty for a city with several airports and no code of its own (New York).
``/places/swiss-departures`` uses
``PlacesService.swiss_airports`` — the same list and order as the bot's search dialog
(ZRH, GVA, BSL), so the Mini App has one source of truth and never decides by
``country`` (BSL is in France). Both answer with the same item format. The catalog is
loaded once when the app is built; if it is missing or invalid the app still starts and
these endpoints answer 503.
"""

from __future__ import annotations

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.core.config import Settings
from app.core.errors import ApiError
from app.modules.auth.dependencies import Caller
from app.modules.places.catalog import CatalogError
from app.modules.places.models import LocalizedPlace, PlaceKind
from app.modules.places.service import MAX_RESULTS, PlacesService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/places", tags=["places"])

DEFAULT_LIMIT = 10
MAX_QUERY_LENGTH = 64
NO_STORE = {"Cache-Control": "no-store"}


class PlaceItem(BaseModel):
    """``LocalizedPlace`` as JSON, field for field (no aliases, no ranks)."""

    code: str
    kind: Literal["city", "airport"]
    name: str
    display_name: str
    display_lang: str
    country: str
    city_code: str | None
    airports: list[str]


class PlacesResponse(BaseModel):
    items: list[PlaceItem]


def load_places(settings: Settings) -> PlacesService | None:
    """The catalog from ``PLACES_CATALOG_PATH`` (or the repository file), or ``None``.

    Unlike the bot, the API starts without it (``/health``, ``/ready`` and auth keep
    working); there is no empty or substitute catalog.
    """
    try:
        return PlacesService.from_file(settings.places_catalog_path)
    except CatalogError as exc:
        # The catalog is public repository data: its path and problems are not secret.
        logger.warning("Places catalog unavailable (GET /api/v1/places answers 503): %s", exc)
        return None


def place_item(place: LocalizedPlace) -> PlaceItem:
    return PlaceItem(
        code=place.code,
        kind=place.kind.value,
        name=place.name,
        display_name=place.display_name,
        display_lang=place.display_lang,
        country=place.country,
        city_code=place.city_code,
        airports=list(place.airports),
    )


@router.get(
    "",
    response_model=PlacesResponse,
    responses={
        401: {"description": "No valid session"},
        422: {"description": "Invalid parameters (field names only)"},
        503: {"description": "The places catalog or Mini App auth is unavailable"},
    },
)
def search_places(
    request: Request,
    user: Caller,
    q: Annotated[str, Query(min_length=1, max_length=MAX_QUERY_LENGTH)],
    kind: Annotated[PlaceKind | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_RESULTS)] = DEFAULT_LIMIT,
) -> JSONResponse:
    found = _service(request).find(q, user.language, limit=limit, kind=kind)
    return _answer(found)


@router.get(
    "/swiss-departures",
    response_model=PlacesResponse,
    responses={
        401: {"description": "No valid session"},
        503: {"description": "The places catalog or Mini App auth is unavailable"},
    },
)
def swiss_departures(request: Request, user: Caller) -> JSONResponse:
    """The Swiss departure airports offered to users, in the approved order (ZRH, GVA,
    BSL): one side of every Mini App route, as in the bot. No parameters."""
    return _answer(_service(request).swiss_airports(user.language))


def _service(request: Request) -> PlacesService:
    places: PlacesService | None = request.app.state.places
    if places is None:
        raise ApiError(503, "service_unavailable", retryable=True)
    return places


def _answer(found: list[LocalizedPlace]) -> JSONResponse:
    body = PlacesResponse(items=[place_item(place) for place in found])
    return JSONResponse(content=body.model_dump(), headers=NO_STORE)
