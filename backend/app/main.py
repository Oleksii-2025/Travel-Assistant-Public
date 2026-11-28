"""FastAPI application factory.

Run locally from the ``backend`` directory:
    uvicorn app.main:create_app --factory --reload
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import __version__
from app.api import api_v1_router, health
from app.core.config import Settings, get_settings
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging
from app.db.session import Database, DatabaseProbe


def create_app(settings: Settings | None = None, database: DatabaseProbe | None = None) -> FastAPI:
    """Build the app.

    ``database`` lets tests inject a fake. Otherwise an engine is created when
    ``DATABASE_URL`` is set; creating it opens no connection, so the app also
    starts while PostgreSQL is down (``/ready`` then answers 503).
    """
    if settings is None:
        settings = get_settings()
    configure_logging(settings.log_level, settings.secret_values())

    owned_database: Database | None = None
    if database is None and settings.database_url is not None:
        owned_database = Database.from_settings(settings)
        database = owned_database

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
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

    register_exception_handlers(app)

    # No CORS middleware: the Mini App will be served from the same origin.
    #
    app.include_router(health.router)
    app.include_router(api_v1_router)
    return app
