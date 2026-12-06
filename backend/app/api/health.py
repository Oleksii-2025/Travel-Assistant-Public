"""Service endpoints.

* ``/health`` — liveness: the process is up. Reports only status and version.
* ``/ready``  — readiness: PostgreSQL answers within ``READY_CHECK_TIMEOUT`` and the
  places catalog is loaded (project decision: it is needed for the main search
  scenario; it is loaded once at start-up, so ``unavailable`` lasts until a restart with
  a valid file). The response names the checks and their states only; failure reasons
  (exception class, timeout) go to the server log, never the URL, host or exception text.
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
    places: Literal["ok", "unavailable"]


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
    # Set by create_app: the loaded PlacesService, or None if the catalog failed to load.
    places: Literal["ok", "unavailable"] = (
        "ok" if getattr(request.app.state, "places", None) is not None else "unavailable"
    )
    ready = state == "ok" and places == "ok"

    body = ReadyResponse(
        status="ok" if ready else "unavailable",
        checks=ReadyChecks(database=state, places=places),
    )
    return JSONResponse(
        status_code=200 if ready else 503,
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
