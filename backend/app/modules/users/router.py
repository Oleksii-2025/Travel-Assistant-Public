"""``GET`` and ``PATCH /api/v1/me``: the Mini App user's own settings.

Private: ``SessionAuthMiddleware`` requires a valid session before routing;
the endpoints get the user through ``SessionUser``. Only what the plan allows is read or
changed: the interface language (``users.language``) and the
home airport (``users.settings.home_airport``). Nothing else about the user is returned
or stored; notification consent stays with the bot.

The home airport must be an airport offered by the places catalog (``PlacesService.get``,
kind ``airport``); a city code, an unknown or an unavailable code is refused with 422.
All checks run before anything is written, and the changes are saved in one transaction
(``UsersService.update_profile``): a failure leaves both fields unchanged. Values are
never logged.

``partner_links_available`` is not a setting of the user: it tells the Mini
App whether the flight partner link can be asked for at all, so a round trip is offered
only then. It is exactly ``partner_links_ready`` of the partner link endpoint (the one
check of readiness), as a bool: never why not, no TRS, marker, host or other value.
``flights_available`` and ``trains_available`` say the same way whether the
flight estimates and the train search are switched on and configured in this backend.

A website guest may only read: ``guest`` is true, the language is the
browser's, there is no home airport and the partner link is never available (its
Travelpayouts project is the Mini App's). No user record is looked up.
``search_links_available`` says whether this caller can be given an Aviasales search link
(``search_link_router``); for a Telegram user it is false once the Mini App's own partner
links are switched on.
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ApiError, error_body
from app.modules.auth.dependencies import Caller, GuestUser, SessionUser
from app.modules.flights.links_router import partner_links_available
from app.modules.flights.router import flights_available
from app.modules.flights.search_link_router import search_links_available
from app.modules.i18n.languages import Language
from app.modules.places.models import PlaceKind
from app.modules.places.router import PlaceItem, place_item
from app.modules.places.service import PlacesService
from app.modules.trains.router import trains_available
from app.modules.users.schemas import UserProfile, UserSettingsUpdate
from app.modules.users.service import UserNotFoundError, UsersService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/me", tags=["me"])

NO_STORE = {"Cache-Control": "no-store"}

IataAirport = Annotated[
    str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z]{3}$")
]


class MeResponse(BaseModel):
    guest: bool  # a website guest: no saved settings, PATCH is refused
    language: Language
    home_airport: str | None
    # The airport localized in ``language``; null when unset or the catalog is unavailable.
    home_airport_place: PlaceItem | None
    # Whether the flight partner link can be asked for now; never why not.
    partner_links_available: bool
    # Whether this caller can be given an Aviasales search link (/flights/search-link).
    search_links_available: bool
    # Whether the flight estimates / the train search can be asked for now.
    flights_available: bool
    trains_available: bool


class MeUpdate(BaseModel):
    """Partial update: only fields present in the body change; ``home_airport: null``
    clears the airport. At least one field is required; unknown fields are refused."""

    model_config = ConfigDict(extra="forbid")

    language: Language | None = None
    home_airport: IataAirport | None = Field(default=None)


def _unavailable() -> ApiError:
    return ApiError(503, "service_unavailable", retryable=True)


def _invalid(*fields: str) -> JSONResponse:
    """The same 422 shape as request validation errors (field names only, no values)."""
    body = error_body("validation_error")
    body["error"]["fields"] = sorted(fields)
    return JSONResponse(status_code=422, content=body, headers=NO_STORE)


def _response(profile: UserProfile, request: Request) -> JSONResponse:
    places: PlacesService | None = request.app.state.places
    code = profile.settings.home_airport
    place = places.get(code, profile.language) if (code and places is not None) else None
    body = MeResponse(
        guest=False,
        language=profile.language,
        home_airport=code,
        home_airport_place=place_item(place) if place is not None else None,
        partner_links_available=partner_links_available(request.app.state),
        search_links_available=search_links_available(request.app.state, guest=False),
        flights_available=flights_available(request.app.state),
        trains_available=trains_available(request.app.state),
    )
    return JSONResponse(content=body.model_dump(), headers=NO_STORE)


def _users(request: Request) -> UsersService:
    users: UsersService | None = getattr(request.app.state, "users", None)
    if users is None:
        raise _unavailable()
    return users


def _profile(users: UsersService, telegram_user_id: int) -> UserProfile:
    failure: str | None = None
    profile: UserProfile | None = None
    try:
        profile = users.get(telegram_user_id)
    except SQLAlchemyError as exc:
        failure = type(exc).__name__
    if failure is not None:
        logger.warning("GET /api/v1/me: user lookup failed (%s)", failure)
        raise _unavailable()
    if profile is None:  # deleted between the session check and this request
        raise ApiError(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})
    return profile


@router.get(
    "",
    response_model=MeResponse,
    responses={401: {"description": "No valid session"}, 503: {"description": "Unavailable"}},
)
def get_me(request: Request, user: Caller) -> JSONResponse:
    if isinstance(user, GuestUser):
        body = MeResponse(
            guest=True,
            language=user.language,
            home_airport=None,
            home_airport_place=None,
            partner_links_available=False,
            search_links_available=search_links_available(request.app.state, guest=True),
            flights_available=flights_available(request.app.state),
            trains_available=trains_available(request.app.state),
        )
        return JSONResponse(content=body.model_dump(), headers=NO_STORE)
    profile = _profile(_users(request), user.telegram_user_id)
    return _response(profile, request)


@router.patch(
    "",
    response_model=MeResponse,
    responses={
        401: {"description": "No valid session"},
        422: {"description": "Invalid values or unknown airport (field names only)"},
        503: {"description": "Database or places catalog unavailable"},
    },
)
def update_me(request: Request, user: SessionUser, update: MeUpdate) -> JSONResponse:
    fields = update.model_fields_set
    if not fields:
        return _invalid("body")
    if "language" in fields and update.language is None:
        return _invalid("body.language")  # the language cannot be cleared

    places: PlacesService | None = request.app.state.places
    airport = update.home_airport
    if "home_airport" in fields and airport is not None:
        if places is None:
            raise _unavailable()
        place = places.get(airport, user.language)
        if place is None or place.kind is not PlaceKind.AIRPORT:
            return _invalid("body.home_airport")

    users = _users(request)
    failure: str | None = None
    profile: UserProfile | None
    try:
        # One transaction: the language and the airport are saved together or not at all.
        profile = users.update_profile(
            user.telegram_user_id,
            language=update.language if "language" in fields else None,
            settings=UserSettingsUpdate(home_airport=airport) if "home_airport" in fields else None,
        )
    except SQLAlchemyError as exc:
        failure = type(exc).__name__
        profile = None
    except UserNotFoundError:
        profile = None
    if failure is not None:
        logger.warning("PATCH /api/v1/me: update failed (%s)", failure)
        raise _unavailable()
    if profile is None:
        raise ApiError(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})
    return _response(profile, request)
