"""HTTP endpoints."""

from fastapi import APIRouter

from app.api import health

API_V1_PREFIX = "/api/v1"

api_v1_router = APIRouter(prefix=API_V1_PREFIX)
api_v1_router.include_router(health.router)

__all__ = ["API_V1_PREFIX", "api_v1_router", "health"]
