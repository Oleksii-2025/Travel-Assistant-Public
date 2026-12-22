"""Flight observations API: ``POST /api/v1/flights/observations``.

Separate from ``POST /api/v1/flights/estimates`` (unchanged; no fallback between them).

* **Off by default.** While ``FLIGHT_OBSERVATIONS_ENABLED`` is off — or on, without a
  service (no token, market or GraphQL request budget) — the endpoint answers 503
  ``service_unavailable`` (``retryable: false``) once the session is checked.
* **Private.** ``/api/v1/*`` needs a session; ``Cache-Control: no-store`` on every answer
  (``install_no_store`` on ``/api/v1/flights`` and here).
* **Input.** ``origin``/``destination``: three upper-case latin letters, different, each a
  place of the catalog (``PlacesService``: its kind decides ``AIRPORT`` or ``CITY`` in the
  query); ``depart_date`` from today in Europe/Zurich to today + 365 days; ``return_date``
  ``null`` (one way) or from ``depart_date`` to the same bound. Economy only. Unknown
  fields are refused; 422 names fields only, never values.
* **Answer.** Cached observations (``price_kind: cached_observation``, CHF), never live
  offers: ``status`` ``found`` | ``no_data`` | ``stale`` (only observations older than 72 h
  exist: none is sent); at most 10 observations (``MAX_SHOWN``). ``amount`` is the price of
  the whole trip (a round trip is never split), a decimal string, or ``null`` while
  ``FLIGHT_AMOUNTS_POLICY`` hides it; ``freshness``, ``observed_at`` (``found_at``, UTC) and
  ``observed_hours_ago`` only next to a shown amount. Times of legs are sent as the provider
  gave them: the clock time (``local``, ``YYYY-MM-DDTHH:MM``) and its UTC offset in minutes,
  never converted to Zurich or to the device. Never sent: ``gate``, ``provider``, the market
  or any raw record. Purchase goes through the existing partner link only.
* **Provider failures** use the shared convention (``app.core.errors``): 504 timeout, 503
  busy (``Retry-After``) or unavailable, 502 auth error or unusable answer (GraphQL
  ``errors`` included).
* **Diagnostics.** One INFO line of counts and fixed codes per answer: never the route,
  a date, an amount or the user.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Final, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from app.core.errors import ApiError, ProviderError, error_body, provider_error_response
from app.modules.auth.dependencies import Caller
from app.modules.flights.freshness import age_hours
from app.modules.flights.graphql_normalize import (
    Direction,
    Observation,
    ObservationResult,
)
from app.modules.flights.graphql_schemas import (
    GqlLeg,
    ObservationsQuery,
    ObservationsQueryError,
    PlaceType,
)
from app.modules.flights.graphql_service import FlightObservationsService
from app.modules.flights.normalize import in_date_window
from app.modules.places.models import PlaceKind
from app.modules.places.service import PlacesService

ZURICH: Final = ZoneInfo("Europe/Zurich")
NO_STORE: Final = {"Cache-Control": "no-store"}
IATA_PATTERN: Final = r"^[A-Z]{3}$"
ISO_DATE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")
CATALOG_LANGUAGE: Final = "en"  # only the kind of the place is read

logger = logging.getLogger(__name__)


def _iso_date_text(value: object) -> object:
    if value is None:
        return None
    if not isinstance(value, str) or ISO_DATE.fullmatch(value) is None:
        raise ValueError("expected YYYY-MM-DD")
    return value


def _require_enabled(request: Request) -> None:
    settings = getattr(request.app.state, "settings", None)
    if not getattr(settings, "flight_observations_enabled", False):
        raise ApiError(503, "service_unavailable", retryable=False, headers=NO_STORE)


router = APIRouter(prefix="/flights", tags=["flights"], dependencies=[Depends(_require_enabled)])


class ObservationsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    origin: Annotated[str, Field(pattern=IATA_PATTERN, strict=True)]
    destination: Annotated[str, Field(pattern=IATA_PATTERN, strict=True)]
    depart_date: Annotated[date, BeforeValidator(_iso_date_text)]
    return_date: Annotated[date | None, BeforeValidator(_iso_date_text)]


class ObservationTimeItem(BaseModel):
    # The clock time as the provider sent it, minutes precision, and its offset.
    local: str
    utc_offset_minutes: int


class ObservationLegItem(BaseModel):
    origin: str
    destination: str
    departure: ObservationTimeItem
    arrival: ObservationTimeItem
    carrier: str | None
    flight_number: str | None


class ObservationConnectionItem(BaseModel):
    arrival_airport: str
    departure_airport: str
    minutes: int
    airport_change: bool


class ObservationDirectionItem(BaseModel):
    departure: ObservationTimeItem
    arrival: ObservationTimeItem
    duration_minutes: int
    legs: list[ObservationLegItem]
    connections: list[ObservationConnectionItem]


class ObservationItem(BaseModel):
    # Price of the whole trip in CHF (decimal string), or null: hidden by the policy.
    amount: str | None
    freshness: Literal["t1", "t2"] | None
    observed_at: datetime | None
    observed_hours_ago: int | None
    baggage: Literal["included", "unknown"]
    outbound: ObservationDirectionItem
    inbound: ObservationDirectionItem | None


class ObservationsResponse(BaseModel):
    price_kind: Literal["cached_observation"]
    currency: Literal["CHF"]
    trip_type: Literal["one_way", "round_trip"]
    depart_date: date
    return_date: date | None
    status: Literal["found", "no_data", "stale"]
    amounts_shown: bool
    observations: list[ObservationItem]


_ERRORS_DOC: Final = {
    401: {"description": "No valid session"},
    422: {"description": "Invalid request (field names only)"},
    429: {"description": "Per-user limit of the private API reached (Retry-After)"},
    502: {"description": "Provider error or unusable answer"},
    503: {
        "description": "Switched off or not configured (not retryable), provider busy "
        "(Retry-After) or unavailable (retryable)"
    },
    504: {"description": "Provider timeout (retryable)"},
}


@router.post("/observations", response_model=ObservationsResponse, responses=_ERRORS_DOC)
async def flight_observations(
    request: Request, _user: Caller, body: ObservationsRequest
) -> JSONResponse:
    """Cached observations for one route and day(s) (``FlightObservationsService``)."""
    service = _service(request)
    if body.origin == body.destination:
        return _invalid("destination")
    now = _now(request)
    today = now.astimezone(ZURICH).date()
    if not in_date_window(body.depart_date, today):
        return _invalid("depart_date")
    if body.return_date is not None and (
        body.return_date < body.depart_date or not in_date_window(body.return_date, today)
    ):
        return _invalid("return_date")
    origin_type = _place_type(request, body.origin)
    if origin_type is None:
        return _invalid("origin")
    destination_type = _place_type(request, body.destination)
    if destination_type is None:
        return _invalid("destination")
    try:
        query = ObservationsQuery(
            origin=body.origin,
            origin_type=origin_type,
            destination=body.destination,
            destination_type=destination_type,
            depart_date=body.depart_date,
            return_date=body.return_date,
        )
        result = await service.observations(query, now=now, city_of=_places(request).airport_city)
    except ObservationsQueryError:
        return _invalid("body")  # checked above; a fixed answer if it ever happens
    except ProviderError as exc:
        return provider_error_response(exc, NO_STORE)
    log_observation_counts(result)
    answer = _answer(result, now, shown=service.amounts_shown)
    return JSONResponse(content=answer.model_dump(mode="json"), headers=NO_STORE)


def log_observation_counts(result: ObservationResult) -> None:
    counts = result.counts.as_dict()
    logger.info(
        "Flight observations counts: trip_type=%s status=%s %s",
        result.query.trip_type,
        result.status,
        " ".join(f"{name.removesuffix('_records')}={value}" for name, value in counts.items()),
    )


# --- helpers ------------------------------------------------------------------------------


def _service(request: Request) -> FlightObservationsService:
    service: FlightObservationsService | None = getattr(
        request.app.state, "flight_observations", None
    )
    if service is None:
        raise ApiError(503, "service_unavailable", retryable=False, headers=NO_STORE)
    return service


def _places(request: Request) -> PlacesService:
    places: PlacesService | None = getattr(request.app.state, "places", None)
    if places is None:
        raise ApiError(503, "service_unavailable", retryable=True, headers=NO_STORE)
    return places


def _place_type(request: Request, code: str) -> PlaceType | None:
    place = _places(request).get(code, CATALOG_LANGUAGE)
    if place is None:
        return None
    if place.kind is PlaceKind.CITY:
        return "CITY"
    if place.kind is PlaceKind.AIRPORT:
        return "AIRPORT"
    return None  # pragma: no cover - only two kinds exist


def _now(request: Request) -> datetime:
    return datetime.fromtimestamp(float(request.app.state.clock()), UTC)


def _invalid(field: str) -> JSONResponse:
    body = error_body("validation_error")
    body["error"]["fields"] = [f"body.{field}"] if field != "body" else ["body"]
    return JSONResponse(status_code=422, content=body, headers=NO_STORE)


def _amount(value: Decimal) -> str:
    return format(value, "f")


def _local(moment: datetime) -> ObservationTimeItem:
    offset = moment.utcoffset() or timedelta(0)
    return ObservationTimeItem(
        local=moment.strftime("%Y-%m-%dT%H:%M"),
        utc_offset_minutes=int(offset // timedelta(minutes=1)),
    )


def _leg(leg: GqlLeg) -> ObservationLegItem:
    return ObservationLegItem(
        origin=leg.origin,
        destination=leg.destination,
        departure=_local(leg.departure_at),
        arrival=_local(leg.arrival_at),
        carrier=leg.carrier,
        flight_number=leg.flight_number,
    )


def _direction(direction: Direction) -> ObservationDirectionItem:
    return ObservationDirectionItem(
        departure=_local(direction.departure_at),
        arrival=_local(direction.arrival_at),
        duration_minutes=direction.duration_minutes,
        legs=[_leg(leg) for leg in direction.legs],
        connections=[
            ObservationConnectionItem(
                arrival_airport=item.arrival_airport,
                departure_airport=item.departure_airport,
                minutes=item.minutes,
                airport_change=item.airport_change,
            )
            for item in direction.connections
        ],
    )


def _observation(item: Observation, now: datetime) -> ObservationItem:
    shown = item.amount is not None and item.freshness is not None and item.found_at is not None
    return ObservationItem(
        amount=_amount(item.amount) if shown and item.amount is not None else None,
        freshness=item.freshness if shown else None,
        observed_at=item.found_at.astimezone(UTC) if shown and item.found_at else None,
        observed_hours_ago=age_hours(item.found_at, now) if shown and item.found_at else None,
        baggage=item.baggage,
        outbound=_direction(item.outbound),
        inbound=_direction(item.inbound) if item.inbound is not None else None,
    )


def _answer(result: ObservationResult, now: datetime, *, shown: bool) -> ObservationsResponse:
    query = result.query
    return ObservationsResponse(
        price_kind="cached_observation",
        currency="CHF",
        trip_type=query.trip_type,
        depart_date=query.depart_date,
        return_date=query.return_date,
        status=result.status,
        amounts_shown=shown is True,
        observations=[_observation(item, now) for item in result.observations],
    )
