"""Flight estimates API: ``POST /api/v1/flights/estimates``.

* **Off by default.** While ``FLIGHTS_ENABLED`` is off, no ``FlightsService`` exists and
  the endpoint answers 503 ``service_unavailable`` (``retryable: false``) once the session
  is checked. On, but without a usable token or market (``FlightsService.from_settings``
  returned ``None``): the same 503 — waiting does not help, the configuration must change.
* **Private.** ``/api/v1/*`` needs a session (``SessionAuthMiddleware``), so a request
  without one is refused before this router runs. ``Cache-Control: no-store`` is set on
  every response of ``/api/v1/flights`` by ``install_no_store`` in ``create_app`` (errors
  of the middleware, validation and 500 included) and, here, on each answer as well.
* **Only ``FlightsService.estimate``.** The router never reaches the client or the raw
  ``month_matrix`` result (``tests/test_flights_architecture.py``).
* **Input.** ``origin``/``destination``: three upper-case latin letters, different;
  ``selected_date``: from today in Europe/Zurich to today + 365 days, both included;
  ``cabin``: ``economy`` | ``business``; ``one_way``: a JSON boolean. Unknown fields are
  refused. Errors: 422 ``validation_error`` with field names only (never the values).
* **Answer.** Cached estimates only (``price_kind: cached_estimate``, CHF). ``amount`` is a
  decimal string (exact, never a float) while ``FLIGHT_AMOUNTS_POLICY`` allows amounts,
  else JSON ``null``: hidden by the project's policy in the service — not
  "no offer", not "unknown price", not zero. The router only writes what it gets.
  Business or a round trip: 200 with ``unsupported_reason`` and no request to the
  provider. An empty answer is 200 with no estimates — it does not mean there are no
  flights. Counts, ``trip_class``, ``actual``, ``gate``, the market and raw provider data
  are never sent.
* **Freshness.** ``now`` is taken once per request from the backend's clock
  (``app.state.clock``, never the device's) and given to the service, which keeps an
  amount under ``t1t2-v1`` only for a ``t1`` or ``t2`` observation. Next to a shown
  amount, and only there: ``freshness`` (``t1`` | ``t2``), ``observed_at`` (the record's
  ``found_at``, UTC) and ``observed_hours_ago`` (whole hours, rounded down, for display
  only). A hidden amount has all three ``null``; why it is hidden (policy, age, unknown
  or future time) is not sent. ``amounts_shown`` tells the app whether the policy shows
  amounts at all, so it can tell "not shown yet" from "none recent enough".
* **Provider failures** use the shared convention (``app.core.errors``): 504 timeout,
  503 busy (``Retry-After``) or unavailable, 502 auth error or unusable answer.
* **Diagnostics.** For a supported mode, one INFO line with the existing
  ``EstimateCounts`` of the normalization (``log_estimate_counts``): how many records
  were received and how many each step left out, how many were accepted, whether the
  chosen day has an estimate, and ``empty_reason`` when nothing was accepted. Counts and
  fixed codes only: never the route, a date, an amount, a gate, a record or the user.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Final, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool

from app.core.errors import ApiError, ProviderError, error_body, provider_error_response
from app.modules.auth.dependencies import Caller
from app.modules.flights.freshness import age_hours
from app.modules.flights.normalize import (
    DayEstimate,
    EstimateCounts,
    FlightEstimate,
    in_date_window,
)
from app.modules.flights.schemas import MonthMatrixQueryError
from app.modules.flights.service import FlightsService

ZURICH: Final = ZoneInfo("Europe/Zurich")
NO_STORE: Final = {"Cache-Control": "no-store"}
IATA_PATTERN: Final = r"^[A-Z]{3}$"
ISO_DATE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")

logger = logging.getLogger(__name__)

# The steps of the normalization in their order (``normalize.py``), each with the count
# of the records it left out: the code ``empty_reason`` names when nothing was accepted.
_LEFT_OUT: Final = (
    ("unreadable", "rejected_records"),
    ("missing_gate", "missing_gate_records"),
    ("route_mismatch", "route_mismatch_records"),
    ("out_of_month", "out_of_month_records"),
    ("unsupported_trip_class", "unsupported_trip_class_records"),
    ("outside_date_window", "outside_date_window_records"),
    ("duplicate_date", "duplicate_date_records"),
)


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


def flights_available(state: object) -> bool:
    """Whether the estimates endpoint would accept a search of an app's ``state``: the
    switch is on and the service was built. A bool only, never why not;
    ``GET /api/v1/me`` reports it, so the Mini App offers no search that can only fail."""
    settings = getattr(state, "settings", None)
    enabled = getattr(settings, "flights_enabled", False) is True
    return enabled and getattr(state, "flights", None) is not None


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
    # Decimal string in CHF (cached observation, not a current offer), or null: hidden by
    # FLIGHT_AMOUNTS_POLICY.
    amount: str | None
    number_of_changes: int | None
    # Only next to a shown amount, else null: the age class, the observation
    # time (found_at, UTC) and its age in whole hours (rounded down; display only).
    freshness: Literal["t1", "t2"] | None
    observed_at: datetime | None
    observed_hours_ago: int | None


class EstimateResponse(BaseModel):
    price_kind: Literal["cached_estimate"]
    currency: Literal["CHF"]
    selected_date: date
    unsupported_reason: Literal["unsupported_cabin", "unsupported_trip_type"] | None
    # Whether FLIGHT_AMOUNTS_POLICY shows amounts at all (t1t2-v1 → true).
    amounts_shown: bool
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
async def flight_estimates(request: Request, _user: Caller, body: EstimateRequest) -> JSONResponse:
    """Cached estimates for one departure day (``FlightsService.estimate``)."""
    service = _service(request)
    if body.origin == body.destination:
        return _invalid("destination")
    # One reference day per request, in Europe/Zurich: the window of the chosen day here
    # and of the other days in the normalization.
    now = _now(request)
    today = now.astimezone(ZURICH).date()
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
            now=now,
        )
    except MonthMatrixQueryError:
        return _invalid("body")  # already checked above; a fixed answer if it ever happens
    except ProviderError as exc:
        return provider_error_response(exc, NO_STORE)
    if estimate.unsupported_reason is None:
        log_estimate_counts(estimate)
    answer = _answer(estimate, now, shown=service.amounts_shown)
    return JSONResponse(content=answer.model_dump(mode="json"), headers=NO_STORE)


# --- helpers ------------------------------------------------------------------------------


def empty_reason(counts: EstimateCounts) -> str | None:
    """Why no record was accepted, or ``None`` when one was: ``no_records``
    for an answer without records, the code of the one step that left records out, or
    ``several_steps`` when more than one did (the counts say how many each)."""
    if counts.accepted_records > 0:
        return None
    if counts.received_records == 0:
        return "no_records"
    steps = [code for code, field in _LEFT_OUT if getattr(counts, field) > 0]
    return steps[0] if len(steps) == 1 else "several_steps"


def log_estimate_counts(estimate: FlightEstimate) -> None:
    """One INFO line with the counts of a supported-mode estimate (module notes): counts
    and fixed codes only, nothing of the route, the dates, the amounts or the user."""
    counts = estimate.counts
    logger.info(
        "Flight estimates counts: received=%d unreadable=%d missing_gate=%d "
        "route_mismatch=%d alias_route=%d out_of_month=%d unsupported_trip_class=%d "
        "outside_date_window=%d duplicate_date=%d accepted=%d selected_day=%s "
        "other_dates=%d empty_reason=%s",
        counts.received_records,
        counts.rejected_records,
        counts.missing_gate_records,
        counts.route_mismatch_records,
        counts.alias_route_records,
        counts.out_of_month_records,
        counts.unsupported_trip_class_records,
        counts.outside_date_window_records,
        counts.duplicate_date_records,
        counts.accepted_records,
        "yes" if estimate.selected is not None else "no",
        len(estimate.other_dates),
        empty_reason(counts) or "-",
    )


def _service(request: Request) -> FlightsService:
    flights: FlightsService | None = getattr(request.app.state, "flights", None)
    if flights is None:  # switched on, but no usable token or market
        raise ApiError(503, "service_unavailable", retryable=False, headers=NO_STORE)
    return flights


def _now(request: Request) -> datetime:
    """The backend's current time (aware, UTC), read once per request."""
    return datetime.fromtimestamp(float(request.app.state.clock()), UTC)


def _invalid(field: str) -> JSONResponse:
    body = error_body("validation_error")
    body["error"]["fields"] = [f"body.{field}"] if field != "body" else ["body"]
    return JSONResponse(status_code=422, content=body, headers=NO_STORE)


def _amount(value: Decimal | None) -> str | None:
    if value is None:  # hidden by the service (FLIGHT_AMOUNTS_POLICY)
        return None
    return format(value, "f")  # exact, never in exponent notation


def _day(day: DayEstimate, now: datetime) -> DayEstimateItem:
    # An amount leaves only with its class and observation time (the service sets them
    # together); anything else is written without an amount.
    if day.amount is None or day.freshness is None or day.found_at is None:
        return DayEstimateItem(
            depart_date=day.depart_date,
            amount=None,
            number_of_changes=day.number_of_changes,
            freshness=None,
            observed_at=None,
            observed_hours_ago=None,
        )
    return DayEstimateItem(
        depart_date=day.depart_date,
        amount=_amount(day.amount),
        number_of_changes=day.number_of_changes,
        freshness=day.freshness,
        observed_at=day.found_at.astimezone(UTC),
        observed_hours_ago=age_hours(day.found_at, now),
    )


def _answer(estimate: FlightEstimate, now: datetime, *, shown: bool) -> EstimateResponse:
    return EstimateResponse(
        price_kind=estimate.price_kind,
        currency=estimate.currency,
        selected_date=estimate.selected_date,
        unsupported_reason=estimate.unsupported_reason,
        amounts_shown=shown is True,
        selected=_day(estimate.selected, now) if estimate.selected is not None else None,
        other_dates=[_day(day, now) for day in estimate.other_dates],
    )
