"""``GET /api/v1/trains/stations`` and ``GET /api/v1/trains/connections``.

* **Private.** Both are under ``/api/v1`` and not in ``PUBLIC_API_V1_ROUTES``, so
  ``SessionAuthMiddleware`` requires a valid session and applies the per-user limit of the
  private API before routing; the endpoints take the user through ``Caller`` and
  search in the user's language (``users.language``; ``ru`` searches in ``en``).
* **One way to OJP.** Every search goes through ``TrainsService`` (``app.state.trains``,
  built once by ``TrainsService.from_settings``): its input checks, Europe/Zurich time
  rules, short in-memory cache and the shared PostgreSQL request budget. Without trains
  settings or a database the endpoints answer 503 ``service_unavailable``.
* **Off by default.** While ``TRAINS_ENABLED`` is off, every endpoint here answers 503
  ``service_unavailable`` with ``retryable: false`` once the session is checked, before
  its parameters are read (``_require_enabled``, a dependency of the whole router).
* **Only timetables.** Answers carry what OJP 2.0 returned — stations, connections, legs,
  times, platforms and status flags as received (absent data stays ``null``). No price,
  fare, seat or booking field exists. ``source`` names the data source the interface has
  to credit.
* **SBB timetable link.** Each connection has ``sbb_url``: a signed ``/out``
  link to the SBB online timetable for the chosen station names and the timetabled
  departure (``trains/sbb.py``), or ``null`` when it cannot be built (for example without
  ``OUTBOUND_SIGNING_KEY`` or ``MINIAPP_URL``) or the connection is ``cancelled`` or
  ``infeasible``. It opens the SBB website; it is not a
  booking, and the search answer is the same with or without it.
* **Errors** use the uniform format. Invalid parameters: 422 ``validation_error``
  (field names only) or 422 with the service's fixed reason (``invalid_station``,
  ``same_station``, ``nonexistent_local_time`` with ``suggested_local_time``, ...).
  Provider and budget failures: see ``_PROVIDER_ERRORS``. Nothing the user entered is
  echoed or logged here; the provider adapter logs only fixed reasons, and the access log
  hides the query string.
* Every answer of these endpoints has ``Cache-Control: no-store``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.core.errors import (
    ApiError,
    ProviderAuthError,
    ProviderBadResponse,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
    error_body,
)
from app.modules.auth.dependencies import Caller
from app.modules.outbound.links import OutboundLinkBuilder
from app.modules.trains.models import (
    Leg,
    PlaceRef,
    ServiceTime,
    Station,
    StopCall,
    TrainConnection,
)
from app.modules.trains.providers.ojp_requests import MAX_RESULTS
from app.modules.trains.sbb import connection_sbb_link
from app.modules.trains.service import (
    DEFAULT_CONNECTIONS,
    DEFAULT_STATIONS,
    MAX_QUERY,
    MAX_REF,
    ConnectionSearch,
    TrainSearchInputError,
    TrainsService,
)

SOURCE: Final = "opentransportdata.swiss"
NO_STORE: Final = {"Cache-Control": "no-store"}


def _require_enabled(request: Request) -> None:
    """503 for every endpoint of this router while ``TRAINS_ENABLED`` is off.

    A router dependency runs before the endpoint's own parameters are validated, so the
    answer is the same for any query string. Not retryable: waiting does not help."""
    settings = getattr(request.app.state, "settings", None)
    if not getattr(settings, "trains_enabled", False):
        raise ApiError(503, "service_unavailable", retryable=False, headers=NO_STORE)


def trains_available(state: object) -> bool:
    """Whether the endpoints of this router would accept a search of an app's ``state``:
    the switch is on and the service was built. A bool only, never why not;
    ``GET /api/v1/me`` reports it, so the Mini App offers no search that can only fail."""
    settings = getattr(state, "settings", None)
    enabled = getattr(settings, "trains_enabled", False) is True
    return enabled and getattr(state, "trains", None) is not None


router = APIRouter(prefix="/trains", tags=["trains"], dependencies=[Depends(_require_enabled)])

# Provider and budget failures → (HTTP status, code, retryable). ``retryable`` tells the
# client whether asking again later can help: a full budget or OJP's 429 can (the adapter
# does not retry them at once), with ``Retry-After`` when a wait is known; an auth
# error or an unusable answer cannot.
_PROVIDER_ERRORS: Final[tuple[tuple[type[ProviderError], int, str, bool], ...]] = (
    (ProviderTimeout, 504, "provider_timeout", True),
    (ProviderRateLimited, 503, "provider_busy", True),  # shared budget full, or OJP 429
    (ProviderUnavailable, 503, "provider_unavailable", True),  # 5xx, network, budget down
    (ProviderAuthError, 502, "provider_error", False),
    (ProviderBadResponse, 502, "provider_error", False),
)

# A ProviderError of a kind not listed above (a new subclass, or the base class): the
# uniform 502 answer, not an unhandled 500; nothing of the exception is returned.
_UNLISTED_PROVIDER_ERROR: Final = (502, "provider_error", False)

_ERRORS_DOC: Final = {
    401: {"description": "No valid session"},
    422: {"description": "Invalid parameters (field names or a fixed reason only)"},
    429: {"description": "Per-user limit of the private API reached (Retry-After)"},
    502: {"description": "OJP answered with an error or an unusable response"},
    503: {
        "description": "Train search unavailable: switched off (TRAINS_ENABLED, not "
        "retryable), not configured, OJP unavailable, request budget full (Retry-After) "
        "or unavailable"
    },
    504: {"description": "OJP did not answer in time"},
}


# --- response schemas ---------------------------------------------------------------------


class StationItem(BaseModel):
    """``Station`` as JSON. ``id`` is the opaque OJP stop place reference, passed back as
    ``from``/``to`` of ``/connections`` unchanged."""

    id: str
    name: str
    display_name: str | None
    latitude: float | None
    longitude: float | None
    modes: list[str]


class StationsResponse(BaseModel):
    source: Literal["opentransportdata.swiss"]
    stations: list[StationItem]


class TimeItem(BaseModel):
    """Timetabled time and, if OJP sent one, the real-time estimate (ISO 8601, Europe/Zurich)."""

    timetabled: datetime
    estimated: datetime | None


class StopItem(BaseModel):
    stop_point_ref: str
    name: str
    planned_quay: str | None
    estimated_quay: str | None
    arrival: TimeItem | None
    departure: TimeItem | None
    not_serviced: bool


class PlaceItem(BaseModel):
    stop_point_ref: str | None
    stop_place_ref: str | None
    name: str | None


class TimedLegItem(BaseModel):
    kind: Literal["timed"]
    leg_id: str
    duration_seconds: int | None
    board: StopItem
    intermediate: list[StopItem]
    alight: StopItem
    mode: str | None
    submode: str | None
    service_name: str
    train_number: str | None
    line_ref: str | None
    journey_ref: str
    operating_day: str
    destination: str | None
    cancelled: bool
    unplanned: bool
    deviation: bool


class TransferLegItem(BaseModel):
    kind: Literal["transfer"]
    leg_id: str
    transfer_types: list[str]
    start: PlaceItem
    end: PlaceItem
    duration_seconds: int
    walk_duration_seconds: int | None


class UnsupportedLegItem(BaseModel):
    """A leg OJP sent in a form this service does not read yet (e.g. ``ContinuousLeg``)."""

    kind: Literal["unsupported"]
    leg_id: str
    leg_type: str
    duration_seconds: int | None


class ConnectionItem(BaseModel):
    trip_id: str
    start_time: datetime
    end_time: datetime
    duration_seconds: int
    transfers: int
    legs: list[TimedLegItem | TransferLegItem | UnsupportedLegItem]
    cancelled: bool
    infeasible: bool
    delayed: bool
    deviation: bool
    unplanned: bool
    has_unsupported_legs: bool
    # Signed /out link to the SBB timetable of this connection, or null.
    sbb_url: str | None


class RequestedItem(BaseModel):
    """How the local date and time were understood (Europe/Zurich): in the autumn hour
    that exists twice the earlier instant is searched and ``ambiguous_time`` is true."""

    local_date: date
    local_time: clock_time
    departure: datetime
    utc_offset: str  # "+01:00" (CET) or "+02:00" (CEST)
    ambiguous_time: bool


class ConnectionsResponse(BaseModel):
    source: Literal["opentransportdata.swiss"]
    requested: RequestedItem
    connections: list[ConnectionItem]
    # Trip results OJP sent that could not be read, and problem codes it reported.
    skipped: int
    problem_codes: list[str]


# --- endpoints ----------------------------------------------------------------------------


@router.get("/stations", response_model=StationsResponse, responses=_ERRORS_DOC)
async def search_stations(
    request: Request,
    user: Caller,
    q: Annotated[str, Query(min_length=1, max_length=MAX_QUERY)],
    limit: Annotated[int, Query(ge=1, le=MAX_RESULTS)] = DEFAULT_STATIONS,
) -> JSONResponse:
    """Stations matching ``q`` (OJP ``LocationInformationRequest``), in OJP's order."""
    service = _service(request)
    try:
        found = await service.search_stations(q, language=user.language, limit=limit)
    except (TrainSearchInputError, ProviderError) as exc:
        return _error(exc)
    body = StationsResponse(
        source=SOURCE, stations=[_station(station) for station in found.stations]
    )
    return _answer(body)


@router.get("/connections", response_model=ConnectionsResponse, responses=_ERRORS_DOC)
async def search_connections(
    request: Request,
    user: Caller,
    origin: Annotated[str, Query(alias="from", min_length=1, max_length=MAX_REF)],
    origin_name: Annotated[str, Query(alias="from_name", min_length=1, max_length=MAX_REF)],
    destination: Annotated[str, Query(alias="to", min_length=1, max_length=MAX_REF)],
    destination_name: Annotated[str, Query(alias="to_name", min_length=1, max_length=MAX_REF)],
    local_date: Annotated[date, Query(alias="date")],
    local_time: Annotated[clock_time, Query(alias="time")],
    limit: Annotated[int, Query(ge=1, le=MAX_RESULTS)] = DEFAULT_CONNECTIONS,
) -> JSONResponse:
    """Connections departing from ``from`` at or after ``date`` ``time`` (local
    Europe/Zurich wall time) to ``to`` (OJP ``TripRequest``). ``from``/``to`` are station
    ``id`` values of ``/stations``; ``from_name``/``to_name`` their names, sent to OJP
    with them. Search by arrival time is not offered yet."""
    service = _service(request)
    try:
        found = await service.search_connections(
            origin_ref=origin,
            origin_name=origin_name,
            destination_ref=destination,
            destination_name=destination_name,
            local_date=local_date,
            local_time=local_time,
            language=user.language,
            limit=limit,
        )
    except (TrainSearchInputError, ProviderError) as exc:
        return _error(exc)
    state = request.app.state
    links: OutboundLinkBuilder | None = getattr(state, "outbound_links", None)
    now = float(state.clock())

    def link(trip: TrainConnection) -> str | None:
        return connection_sbb_link(
            links,
            trip,
            origin_name=origin_name,
            destination_name=destination_name,
            language=user.language,
            now=now,
        )

    return _answer(_connections(found, link))


# --- helpers ------------------------------------------------------------------------------


def _service(request: Request) -> TrainsService:
    trains: TrainsService | None = getattr(request.app.state, "trains", None)
    if trains is None:  # not configured: waiting does not help (as for flights)
        raise ApiError(503, "service_unavailable", retryable=False, headers=NO_STORE)
    return trains


def _answer(body: BaseModel) -> JSONResponse:
    return JSONResponse(content=body.model_dump(mode="json"), headers=NO_STORE)


def _error(exc: TrainSearchInputError | ProviderError) -> JSONResponse:
    headers = dict(NO_STORE)
    if isinstance(exc, TrainSearchInputError):
        body = error_body(exc.reason)
        if exc.suggested_local_time is not None:
            body["error"]["suggested_local_time"] = exc.suggested_local_time.isoformat("minutes")
        return JSONResponse(status_code=422, content=body, headers=headers)
    status, code, retryable = next(
        (
            (status, code, retryable)
            for kind, status, code, retryable in _PROVIDER_ERRORS
            if isinstance(exc, kind)
        ),
        _UNLISTED_PROVIDER_ERROR,
    )
    if isinstance(exc, ProviderRateLimited) and exc.retry_after is not None:
        headers["Retry-After"] = str(max(1, exc.retry_after))
    return JSONResponse(
        status_code=status, content=error_body(code, retryable=retryable), headers=headers
    )


def _seconds(value: timedelta | None) -> int | None:
    return None if value is None else int(value.total_seconds())


def _station(station: Station) -> StationItem:
    return StationItem(
        id=station.stop_place_ref,
        name=station.name,
        display_name=station.display_name,
        latitude=station.latitude,
        longitude=station.longitude,
        modes=list(station.modes),
    )


def _time(value: ServiceTime | None) -> TimeItem | None:
    if value is None:
        return None
    return TimeItem(timetabled=value.timetabled, estimated=value.estimated)


def _stop(call: StopCall) -> StopItem:
    return StopItem(
        stop_point_ref=call.stop_point_ref,
        name=call.name,
        planned_quay=call.planned_quay,
        estimated_quay=call.estimated_quay,
        arrival=_time(call.arrival),
        departure=_time(call.departure),
        not_serviced=call.not_serviced,
    )


def _place(place: PlaceRef) -> PlaceItem:
    return PlaceItem(
        stop_point_ref=place.stop_point_ref,
        stop_place_ref=place.stop_place_ref,
        name=place.name,
    )


def _leg(leg: Leg) -> TimedLegItem | TransferLegItem | UnsupportedLegItem:
    if leg.kind == "timed":
        return TimedLegItem(
            kind="timed",
            leg_id=leg.leg_id,
            duration_seconds=_seconds(leg.duration),
            board=_stop(leg.board),
            intermediate=[_stop(call) for call in leg.intermediate],
            alight=_stop(leg.alight),
            mode=leg.mode,
            submode=leg.submode,
            service_name=leg.service_name,
            train_number=leg.train_number,
            line_ref=leg.line_ref,
            journey_ref=leg.journey_ref,
            operating_day=leg.operating_day,
            destination=leg.destination,
            cancelled=leg.cancelled,
            unplanned=leg.unplanned,
            deviation=leg.deviation,
        )
    if leg.kind == "transfer":
        return TransferLegItem(
            kind="transfer",
            leg_id=leg.leg_id,
            transfer_types=list(leg.transfer_types),
            start=_place(leg.start),
            end=_place(leg.end),
            duration_seconds=int(leg.duration.total_seconds()),
            walk_duration_seconds=_seconds(leg.walk_duration),
        )
    return UnsupportedLegItem(
        kind="unsupported",
        leg_id=leg.leg_id,
        leg_type=leg.leg_type,
        duration_seconds=_seconds(leg.duration),
    )


def _connection(trip: TrainConnection, sbb_url: str | None) -> ConnectionItem:
    return ConnectionItem(
        trip_id=trip.trip_id,
        start_time=trip.start_time,
        end_time=trip.end_time,
        duration_seconds=int(trip.duration.total_seconds()),
        transfers=trip.transfers,
        legs=[_leg(leg) for leg in trip.legs],
        cancelled=trip.cancelled,
        infeasible=trip.infeasible,
        delayed=trip.delayed,
        deviation=trip.deviation,
        unplanned=trip.unplanned,
        has_unsupported_legs=trip.has_unsupported_legs,
        sbb_url=sbb_url,
    )


def _connections(
    found: ConnectionSearch, link: Callable[[TrainConnection], str | None]
) -> ConnectionsResponse:
    requested = found.requested
    return ConnectionsResponse(
        source=SOURCE,
        requested=RequestedItem(
            local_date=requested.local_date,
            local_time=requested.local_time,
            departure=requested.departure,
            utc_offset=_offset(requested.utc_offset),
            ambiguous_time=requested.ambiguous_time,
        ),
        connections=[_connection(trip, link(trip)) for trip in found.result.connections],
        skipped=found.result.skipped,
        problem_codes=list(found.result.problem_codes),
    )


def _offset(value: timedelta) -> str:
    minutes = int(value.total_seconds()) // 60
    sign = "-" if minutes < 0 else "+"
    hours, rest = divmod(abs(minutes), 60)
    return f"{sign}{hours:02d}:{rest:02d}"
