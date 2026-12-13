"""HTTP endpoints."""

from fastapi import APIRouter

from app.api import health
from app.modules.auth.router import router as auth_router
from app.modules.flights.router import router as flights_router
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
    }
)

api_v1_router = APIRouter(prefix=API_V1_PREFIX)
api_v1_router.include_router(health.router)
# Public: exchanges initData for a session.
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

__all__ = ["API_V1_PREFIX", "PUBLIC_API_V1_ROUTES", "api_v1_router", "health"]
