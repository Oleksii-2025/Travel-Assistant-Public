"""Engine, session factory and the readiness probe.

Why a synchronous engine: async psycopg needs a selector event loop, but Uvicorn on
Windows runs the ``ProactorEventLoop`` (unless ``--reload`` is used). Synchronous
psycopg works with any event loop and on every platform, so the database layer is
synchronous and async code reaches it through a worker thread. FastAPI already runs
plain ``def`` endpoints in its threadpool, so future endpoints can use
``Database.session()`` directly.

The engine is created lazily by SQLAlchemy: building ``Database`` opens no
connection, so the application starts even when PostgreSQL is down. ``/ready``
reports that state instead.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Protocol

import anyio
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Feature, Settings
from app.db.url import to_sqlalchemy_url


class DatabaseProbe(Protocol):
    """What ``/ready`` needs from the database layer (lets tests use a fake)."""

    async def ping(self, timeout: float) -> None: ...


class Database:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.sessionmaker = sessionmaker(engine, expire_on_commit=False)
        # At most one probe thread at a time: if PostgreSQL hangs, repeated /ready
        # calls time out on their own instead of piling up blocked threads.
        self._probe_limiter = anyio.CapacityLimiter(1)

    @classmethod
    def from_settings(cls, settings: Settings) -> Database:
        settings.require(Feature.DATABASE)  # raises ConfigurationError if DATABASE_URL is unset
        raw_url = settings.database_url.get_secret_value() if settings.database_url else ""
        url = to_sqlalchemy_url(raw_url)
        engine = create_engine(
            url,
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=5,
            pool_timeout=settings.db_connect_timeout,
            # Never echo SQL: statements could carry user data.
            echo=False,
            hide_parameters=True,
            connect_args={
                "connect_timeout": settings.db_connect_timeout,
                "application_name": "travel-assistant",
            },
        )
        return cls(engine)

    async def ping(self, timeout: float) -> None:
        """Run ``SELECT 1``; raise on failure, ``TimeoutError`` after ``timeout`` seconds.

        The blocking call runs in a worker thread. On timeout the request returns
        immediately; the abandoned thread ends on its own, bounded by
        ``connect_timeout`` and the statement timeout set in ``_ping_sync``.
        """
        with anyio.fail_after(timeout):
            await anyio.to_thread.run_sync(
                self._ping_sync,
                timeout,
                abandon_on_cancel=True,
                limiter=self._probe_limiter,
            )

    def _ping_sync(self, timeout: float) -> None:
        statement_timeout_ms = max(1, math.ceil(timeout * 1000))
        with self.engine.connect() as connection:
            # SET does not accept bind parameters; the value is a validated integer.
            connection.execute(text(f"SET LOCAL statement_timeout = {statement_timeout_ms}"))
            connection.execute(text("SELECT 1"))
            connection.rollback()

    @contextmanager
    def session(self) -> Iterator[Session]:
        with self.sessionmaker() as session:
            yield session

    def dispose(self) -> None:
        self.engine.dispose()
