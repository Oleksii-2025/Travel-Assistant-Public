"""HTTP endpoints."""

from fastapi import APIRouter

from app.api import health
from app.modules.auth.router import router as auth_router
from app.modules.flights.graphql_router import router as observations_router
from app.modules.flights.links_router import router as partner_link_router
from app.modules.flights.router import router as flights_router
from app.modules.flights.search_link_router import router as search_link_router
from app.modules.places.router import router as places_router
from app.modules.trains.router import router as trains_router
from app.modules.users.router import router as me_router

API_V1_PREFIX = "/api/v1"
# The ONLY public routes under /api/v1, as exact (HTTP method, path) pairs.
# Every other method or path under /api/v1 requires a
# session (SessionAuthMiddleware), whichever router it is registered on —
# also another method on one of these paths. /health and /ready are outside the prefix.
PUBLIC_API_V1_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", f"{API_V1_PREFIX}/health"),
        ("GET", f"{API_V1_PREFIX}/ready"),
        ("POST", f"{API_V1_PREFIX}/auth/telegram"),
        ("POST", f"{API_V1_PREFIX}/auth/guest"),  # Starts a guest session
    }
)

# What a website guest may call, exact pairs again: everything else under
# /api/v1 answers 403 to a guest. Not here on purpose: PATCH /me (a guest has no record)
# and /flights/partner-link (its Travelpayouts project is approved for the Mini App only).
# The searches may reach an external provider and have a lower limit.
GUEST_SEARCH_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", f"{API_V1_PREFIX}/trains/stations"),
        ("GET", f"{API_V1_PREFIX}/trains/connections"),
        ("POST", f"{API_V1_PREFIX}/flights/estimates"),
        ("POST", f"{API_V1_PREFIX}/flights/observations"),
        # With the website's partner links on it may reach the Links API.
        ("POST", f"{API_V1_PREFIX}/flights/search-link"),
    }
)
GUEST_API_V1_ROUTES: frozenset[tuple[str, str]] = GUEST_SEARCH_ROUTES | {
    ("GET", f"{API_V1_PREFIX}/me"),
    ("GET", f"{API_V1_PREFIX}/places"),
    ("GET", f"{API_V1_PREFIX}/places/swiss-departures"),
}

api_v1_router = APIRouter(prefix=API_V1_PREFIX)
api_v1_router.include_router(health.router)
# Public: exchanges initData for a session. Route protection: ``SessionAuthMiddleware``.
api_v1_router.include_router(auth_router)
# Private (not in PUBLIC_API_V1_ROUTES): place autocomplete and the Swiss
# departure airports (GET /places/swiss-departures).
api_v1_router.include_router(places_router)
# Private: the user's own language and home airport (GET/PATCH /me).
api_v1_router.include_router(me_router)
# Private: station and connection search through OJP 2.0 (GET
# /trains/stations, GET /trains/connections).
api_v1_router.include_router(trains_router)
# Private: cached flight estimates (POST /flights/estimates); off unless
# FLIGHTS_ENABLED is on.
api_v1_router.include_router(flights_router)
# Private: the Aviasales partner link of one search for the Mini App (POST
# /flights/partner-link); off unless FLIGHTS_ENABLED, PARTNER_LINKS_MINIAPP_ENABLED and
# the approved host lists allow it.
api_v1_router.include_router(partner_link_router)
# Private, website guests only: the way on to Aviasales (POST /flights/search-link), a partner
# link with PARTNER_LINKS_WEB_ENABLED, else the plain search page; off unless FLIGHTS_ENABLED
# and AVIASALES_SEARCH_LINKS_ENABLED are on.
api_v1_router.include_router(search_link_router)
# Private: cached flight observations from Travelpayouts GraphQL (POST
# /flights/observations); off unless FLIGHT_OBSERVATIONS_ENABLED is on and its service exists.
api_v1_router.include_router(observations_router)

__all__ = [
    "API_V1_PREFIX",
    "GUEST_API_V1_ROUTES",
    "GUEST_SEARCH_ROUTES",
    "PUBLIC_API_V1_ROUTES",
    "api_v1_router",
    "health",
]
