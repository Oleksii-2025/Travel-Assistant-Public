"""Flight estimates API: ``POST /api/v1/flights/estimates``. **Off by default.** While
``FLIGHTS_ENABLED`` is off, no ``FlightsService`` exists and the endpoint answers 503
``service_unavailable`` (``retryable: false``) once the session is checked. On, but without
a usable token or market (``FlightsService.from_settings`` returned ``None``): the same 503
— waiting does not help, the configuration must change. **Private.** ``/api/v1/*`` needs a
session (``SessionAuthMiddleware``), so a request without one is refused before this router
runs. ``Cache-Control: no-store`` is set on every response of ``/api/v1/flights`` by
``install_no_store`` in ``create_app`` (errors of the middleware, validation and 500
included) and, here, on each answer as well. **Only ``FlightsService.estimate``.** The
router never reaches the client or the raw ``month_matrix`` result
(``tests/test_flights_architecture.py``). **Input.** ``origin``/``destination``: three
upper-case latin letters, different; ``selected_date``: from today in Europe/Zurich to today
+ 365 days, both included; ``cabin``: ``economy`` | ``business``; ``one_way``: a JSON
boolean. Unknown fields are refused. Errors: 422 ``validation_error`` with field names only
(never the values). **Answer.** Cached estimates only (``price_kind: cached_estimate``,
CHF). ``amount`` is a decimal string (exact, never a float) while ``FLIGHT_AMOUNTS_POLICY``
allows amounts, else JSON ``null``: hidden by the project's policy in the service — not "no
offer", not "unknown price", not zero. The router only writes what it gets. Business or a
round trip: 200 with ``unsupported_reason`` and no request to the provider. An empty answer
is 200 with no estimates — it does not mean there are no flights. **Provider failures** use
the shared convention (``app.core.errors``): 504 timeout, 503 busy (``Retry-After``) or
unavailable, 502 auth error or unusable answer.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Final, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool

from app.core.errors import ApiError, ProviderError, error_body, provider_error_response
from app.modules.auth.dependencies import SessionUser
from app.modules.flights.normalize import DayEstimate, FlightEstimate, in_date_window
from app.modules.flights.schemas import MonthMatrixQueryError
from app.modules.flights.service import FlightsService

ZURICH: Final = ZoneInfo("Europe/Zurich")
NO_STORE: Final = {"Cache-Control": "no-store"}
IATA_PATTERN: Final = r"^[A-Z]{3}$"
ISO_DATE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")


def _iso_date_text(value: object) -> object:
    """Only a ``YYYY-MM-DD`` string becomes a date (no timestamps, datetimes or other
    forms); the date itself is then checked by pydantic."""
    if not isinstance(value, str) or ISO_DATE.fullmatch(value) is None:
        raise ValueError("expected YYYY-MM-DD")
    return value


def _require_enabled(request: Request) -> None:
    """503 while ``FLIGHTS_ENABLED`` is off, before the endpoint's own parameters are
    looked at. Not retryable: waiting does not help."""
    settings = getattr(request.app.state, "settings", None)
    if not getattr(settings, "flights_enabled", False):
        raise ApiError(503, "service_unavailable", retryable=False, headers=NO_STORE)


router = APIRouter(prefix="/flights", tags=["flights"], dependencies=[Depends(_require_enabled)])


class EstimateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    origin: Annotated[str, Field(pattern=IATA_PATTERN, strict=True)]
    destination: Annotated[str, Field(pattern=IATA_PATTERN, strict=True)]
    selected_date: Annotated[date, BeforeValidator(_iso_date_text)]
    cabin: Literal["economy", "business"]
    one_way: StrictBool


class DayEstimateItem(BaseModel):
    depart_date: date
    amount: str | None
    number_of_changes: int | None


class EstimateResponse(BaseModel):
    price_kind: Literal["cached_estimate"]
    currency: Literal["CHF"]
    selected_date: date
    unsupported_reason: Literal["unsupported_cabin", "unsupported_trip_type"] | None
    selected: DayEstimateItem | None  # only an exact date match
    other_dates: list[DayEstimateItem]  # other days of the month, each with its own date


_ERRORS_DOC: Final = {
    401: {"description": "No valid session"},
    422: {"description": "Invalid request (field names only)"},
    429: {"description": "Per-user limit of the private API reached (Retry-After)"},
    502: {"description": "Provider error or unusable answer"},
    503: {
        "description": "Flight estimates switched off or not configured (not retryable), "
        "provider busy (Retry-After) or unavailable (retryable)"
    },
    504: {"description": "Provider timeout (retryable)"},
}


@router.post("/estimates", response_model=EstimateResponse, responses=_ERRORS_DOC)
async def flight_estimates(
    request: Request, _user: SessionUser, body: EstimateRequest
) -> JSONResponse:
    """Cached estimates for one departure day (``FlightsService.estimate``)."""
    service = _service(request)
    if body.origin == body.destination:
        return _invalid("destination")
    # One reference day per request, in Europe/Zurich: the window of the chosen day here
    # and of the other days in the normalization.
    today = _today(request)
    if not in_date_window(body.selected_date, today):
        return _invalid("selected_date")
    try:
        estimate = await service.estimate(
            origin=body.origin,
            destination=body.destination,
            selected_date=body.selected_date,
            cabin=body.cabin,
            one_way=body.one_way,
            today=today,
        )
    except MonthMatrixQueryError:
        return _invalid("body")  # already checked above; a fixed answer if it ever happens
    except ProviderError as exc:
        return provider_error_response(exc, NO_STORE)
    return JSONResponse(content=_answer(estimate).model_dump(mode="json"), headers=NO_STORE)


# --- helpers ------------------------------------------------------------------------------


def _service(request: Request) -> FlightsService:
    flights: FlightsService | None = getattr(request.app.state, "flights", None)
    if flights is None:  # switched on, but no usable token or market
        raise ApiError(503, "service_unavailable", retryable=False, headers=NO_STORE)
    return flights


def _today(request: Request) -> date:
    now = float(request.app.state.clock())
    return datetime.fromtimestamp(now, ZURICH).date()


def _invalid(field: str) -> JSONResponse:
    body = error_body("validation_error")
    body["error"]["fields"] = [f"body.{field}"] if field != "body" else ["body"]
    return JSONResponse(status_code=422, content=body, headers=NO_STORE)


def _amount(value: Decimal | None) -> str | None:
    if value is None:  # hidden by the service (FLIGHT_AMOUNTS_POLICY)
        return None
    return format(value, "f")  # exact, never in exponent notation


def _day(day: DayEstimate) -> DayEstimateItem:
    return DayEstimateItem(
        depart_date=day.depart_date,
        amount=_amount(day.amount),
        number_of_changes=day.number_of_changes,
    )


def _answer(estimate: FlightEstimate) -> EstimateResponse:
    return EstimateResponse(
        price_kind=estimate.price_kind,
        currency=estimate.currency,
        selected_date=estimate.selected_date,
        unsupported_reason=estimate.unsupported_reason,
        selected=_day(estimate.selected) if estimate.selected is not None else None,
        other_dates=[_day(day) for day in estimate.other_dates],
    )
