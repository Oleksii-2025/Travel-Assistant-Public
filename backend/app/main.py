"""FastAPI application factory.

Run locally from the ``backend`` directory:
    uvicorn app.main:create_app --factory --reload
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import __version__
from app.api import (
    API_V1_PREFIX,
    GUEST_API_V1_ROUTES,
    GUEST_SEARCH_ROUTES,
    PUBLIC_API_V1_ROUTES,
    api_v1_router,
    health,
)
from app.api.miniapp import load_miniapp
from app.core.config import Settings, get_settings
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging
from app.core.ratelimit import RateLimits
from app.core.security_headers import install_security_headers
from app.db.session import Database, DatabaseProbe
from app.modules.auth.middleware import SessionAuthMiddleware
from app.modules.auth.router import (
    UserLookup,
    guest_sessions_from_settings,
    miniapp_auth_from_settings,
)
from app.modules.flights.graphql_service import FlightObservationsService
from app.modules.flights.links_service import PartnerLinks
from app.modules.flights.partner_links import TrafficSource
from app.modules.flights.router import router as flights_router
from app.modules.flights.service import FlightsService
from app.modules.outbound.links import OutboundLinkBuilder
from app.modules.outbound.router import router as outbound_router
from app.modules.outbound.signing import outbound_signer_from_settings
from app.modules.places.router import load_places
from app.modules.places.service import PlacesService
from app.modules.trains.no_store import install_no_store
from app.modules.trains.router import router as trains_router
from app.modules.trains.service import TrainsService
from app.modules.users.service import UsersService


def create_app(
    settings: Settings | None = None,
    database: DatabaseProbe | None = None,
    *,
    users: UserLookup | None = None,
    clock: Callable[[], float] | None = None,
    places: PlacesService | None = None,
    rate_limits: RateLimits | None = None,
    trains: TrainsService | None = None,
    flights: FlightsService | None = None,
    partner_links: PartnerLinks | None = None,
    flight_observations: FlightObservationsService | None = None,
) -> FastAPI:
    """Build the app.

    ``database`` lets tests inject a fake. Otherwise an engine is created when
    ``DATABASE_URL`` is set; creating it opens no connection, so the app also
    starts while PostgreSQL is down (``/ready`` then answers 503).

    ``users`` (user lookup for Mini App auth) and ``clock`` (Unix time) let tests inject
    fakes. By default users come from ``UsersService`` over the real database; without
    one, and without Mini App auth settings, the app still starts and
    ``POST /api/v1/auth/telegram`` answers 503.

    ``places`` lets tests inject a service; by default the local catalog is loaded once
    here (``PLACES_CATALOG_PATH``). If it is missing or invalid the app still starts and
    ``GET /api/v1/places`` answers 503.

    ``trains`` lets tests inject a service (its OJP client on a mock transport). By
    default it comes from ``TrainsService.from_settings`` — the only factory, with the
    shared PostgreSQL request budget and this process's cache; without trains settings or
    a database the app still starts and ``/api/v1/trains/*`` answer 503. With
    ``TRAINS_ENABLED`` off (the default) no service is built and the endpoints answer 503
    even if one is injected. A service built here is closed on shutdown; an injected one
    belongs to the caller.

    ``flights`` lets tests inject a service (its Travelpayouts client on a mock
    transport). By default it comes from ``FlightsService.from_settings`` — the only
    factory of the client — and only while ``FLIGHTS_ENABLED`` is on (off by default: no
    service, no client, ``POST /api/v1/flights/estimates`` answers 503, even if one is
    injected). It is built over the database (the shared request budget);
    without a database, a usable token or market the app still starts and the endpoint
    answers 503. A service built here is closed on shutdown; an injected one belongs to
    the caller.

    ``partner_links`` lets tests inject a registry (its client on a mock transport). By
    default it comes from ``PartnerLinks.from_settings`` for the projects of the
    Mini App and the website that are on — the bot's project is
    never built here —, and only while ``PARTNER_LINKS_MINIAPP_ENABLED`` or
    ``PARTNER_LINKS_WEB_ENABLED`` is on and there is a database (off by default: no
    service, no client; ``POST /api/v1/flights/partner-link`` answers 503, even if one is
    injected). A registry built here is closed on shutdown; an injected one belongs to the
    caller.

    ``flight_observations`` lets tests inject a service (its GraphQL client on a mock
    transport and a fake GraphQL budget). By default it comes from
    ``FlightObservationsService.from_settings`` over the database (its own PostgreSQL
    budget, 48 / 60 s, tables of migration 0006), and only while
    ``FLIGHT_OBSERVATIONS_ENABLED`` is on; without a database, a usable token or market the
    app still starts and the endpoint answers 503. With the switch off (the default)
    ``POST /api/v1/flights/observations`` answers 503 even if one is injected. If 0006 is
    not applied, every request fails closed at the budget (503, nothing sent). A service
    built here is closed on shutdown; an injected one belongs to the caller.
    """
    if settings is None:
        settings = get_settings()
    configure_logging(settings.log_level, settings.secret_values())

    owned_database: Database | None = None
    if database is None and settings.database_url is not None:
        owned_database = Database.from_settings(settings)
        database = owned_database
    if users is None and isinstance(database, Database):
        users = UsersService.from_database(database, settings)
    if places is None:
        places = load_places(settings)
    owned_trains: TrainsService | None = None
    # TRAINS_ENABLED off (the default): no service at all, so nothing can reach OJP.
    if trains is None and settings.trains_enabled and isinstance(database, Database):
        owned_trains = TrainsService.from_settings(settings, database)
        trains = owned_trains
    owned_flights: FlightsService | None = None
    # FLIGHTS_ENABLED off (the default): no service at all, so nothing can reach Travelpayouts.
    if flights is None and settings.flights_enabled and isinstance(database, Database):
        owned_flights = FlightsService.from_settings(settings, database)
        flights = owned_flights
    owned_observations: FlightObservationsService | None = None
    # FLIGHT_OBSERVATIONS_ENABLED off (the default): nothing built, nothing can reach
    # Travelpayouts GraphQL. On: built over the database (its own GraphQL budget, 0006).
    if (
        flight_observations is None
        and settings.flight_observations_enabled
        and isinstance(database, Database)
    ):
        owned_observations = FlightObservationsService.from_settings(settings, database)
        flight_observations = owned_observations
    owned_partner_links: PartnerLinks | None = None
    # Both switches off (the default): nothing built, nothing can be sent.
    if (
        partner_links is None
        and (settings.partner_links_on("miniapp") or settings.partner_links_on("web"))
        and isinstance(database, Database)
    ):
        owned_partner_links = PartnerLinks.from_settings(
            settings,
            database,
            sources=(TrafficSource.TELEGRAM_MINIAPP, TrafficSource.WEBSITE),
        )
        partner_links = owned_partner_links

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            try:
                if owned_trains is not None:
                    await owned_trains.aclose()
            finally:
                try:
                    if owned_flights is not None:
                        await owned_flights.aclose()
                finally:
                    try:
                        if owned_partner_links is not None:
                            await owned_partner_links.aclose()
                    finally:
                        try:
                            if owned_observations is not None:
                                await owned_observations.aclose()
                        finally:
                            if owned_database is not None:
                                owned_database.dispose()

    # Interactive docs are useful locally but are not exposed in production.
    docs_enabled = not settings.is_production
    app = FastAPI(
        title="Travel Assistant API",
        version=__version__,
        docs_url="/docs" if docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs_enabled else None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.database = database
    app.state.users = users
    app.state.miniapp_auth = miniapp_auth_from_settings(settings)
    # Website guests: None unless WEB_GUEST_ENABLED is on; independent of the
    # bot token and of the users storage.
    app.state.guest_sessions = guest_sessions_from_settings(settings)
    app.state.clock = clock if clock is not None else time.time
    app.state.places = places
    app.state.trains = trains
    app.state.flights = flights
    app.state.partner_links = partner_links
    app.state.flight_observations = flight_observations
    # Shared signed redirect GET /out: needs only OUTBOUND_SIGNING_KEY; without
    # it the app still starts and /out answers 503. Links need MINIAPP_URL as well.
    app.state.outbound_signer = outbound_signer_from_settings(settings)
    app.state.outbound_links = OutboundLinkBuilder.from_settings(
        settings, app.state.outbound_signer
    )
    # In-memory, per process; tests may inject limiters with their own clock.
    app.state.rate_limits = (
        rate_limits if rate_limits is not None else RateLimits.from_settings(settings)
    )

    register_exception_handlers(app)
    # Private by default: every /api/v1 request outside the (method, path) pairs of
    # PUBLIC_API_V1_ROUTES needs a valid session, checked before routing.
    #
    app.add_middleware(
        SessionAuthMiddleware,
        prefix=API_V1_PREFIX,
        public_routes=PUBLIC_API_V1_ROUTES,
        guest_routes=GUEST_API_V1_ROUTES,
        guest_search_routes=GUEST_SEARCH_ROUTES,
    )

    # No CORS middleware: the Mini App will be served from the same origin.
    #
    app.include_router(health.router)
    app.include_router(api_v1_router)
    # Public, outside /api/v1 (no session): opened in the external browser.
    app.include_router(outbound_router)

    # The built Mini App (MINIAPP_DIST_PATH), same origin as the API. It is
    # the router's "no route matched" handler, so every route above keeps priority and
    # 405 answers stay as they are; unset -> unchanged behaviour (uniform 404).
    site = load_miniapp(settings, app.router.default)
    if site is not None:
        app.router.default = site
    app.state.miniapp = site

    # Cache-Control: no-store on every /api/v1/trains/* response, also the 401/429 of the
    # session middleware, 422 of the shared handlers and 500.
    install_no_store(app, f"{API_V1_PREFIX}{trains_router.prefix}")
    # The same for /api/v1/flights/*: estimates are per user and short-lived;
    # the partner link shares the prefix.
    install_no_store(app, f"{API_V1_PREFIX}{flights_router.prefix}")
    # Security headers on every response, 500 answers included.
    install_security_headers(app, settings)
    return app
