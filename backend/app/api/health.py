"""Service endpoints. ``/health`` — liveness: the process is up. Reports only status and
version. ``/ready`` — readiness:
"""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app import __version__
from app.core.config import Settings
from app.db.session import DatabaseProbe

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])

CheckState = Literal["ok", "unavailable", "not_configured"]


class HealthResponse(BaseModel):
    status: Literal["ok"]
    version: str


class ReadyChecks(BaseModel):
    database: CheckState


class ReadyResponse(BaseModel):
    status: Literal["ok", "unavailable"]
    checks: ReadyChecks


@router.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(status="ok", version=__version__)


@router.get(
    "/ready",
    response_model=ReadyResponse,
    responses={503: {"model": ReadyResponse, "description": "A dependency is unavailable"}},
)
async def ready(request: Request) -> JSONResponse:
    settings: Settings = request.app.state.settings
    database: DatabaseProbe | None = request.app.state.database
    state = await _check_database(database, settings.ready_check_timeout)

    body = ReadyResponse(
        status="ok" if state == "ok" else "unavailable",
        checks=ReadyChecks(database=state),
    )
    return JSONResponse(
        status_code=200 if state == "ok" else 503,
        content=body.model_dump(),
        headers={"Cache-Control": "no-store"},
    )


async def _check_database(database: DatabaseProbe | None, timeout: float) -> CheckState:
    if database is None:
        return "not_configured"
    try:
        await database.ping(timeout)
    except TimeoutError:
        logger.warning("Readiness: database did not answer within %.1f s", timeout)
        return "unavailable"
    except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
        # Only the class name: driver messages can contain host, user or database names.
        logger.warning("Readiness: database check failed (%s)", type(exc).__name__)
        return "unavailable"
    return "ok"
