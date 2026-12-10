"""Shared request budget of the OJP key in PostgreSQL. Hence the journal lives in the
existing PostgreSQL: table ``ojp_request_log`` — one row per request that was allowed to be
sent; ``acquire()`` is ONE transaction: ``pg_advisory_xact_lock(OJP_BUDGET_LOCK_ID)``
serializes every caller of every process, then the time is read from PostgreSQL
(``clock_timestamp()`` after the lock, so all processes share one clock), rows older than 24
h are deleted, both windows are counted and — only if both have room — the new row is
inserted. Commit releases the lock; a full window → ``ProviderRateLimited``
(``budget_minute`` / ``budget_day``) with the seconds until the window has room
(``retry_after``, at least 1), nothing inserted; PostgreSQL unavailable, slow
(``lock_timeout`` / ``statement_timeout``) or failing → ``ProviderUnavailable("ojp",
"budget_unavailable")`` — fail closed: OJP is not called. Database details are never put in
the error or the log. The budget is enforced inside ``OjpClient.post`` (the only place that
sends a request), so no caller can reach OJP around it. Logs carry only fixed reason codes.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Protocol

import anyio.to_thread
from sqlalchemy import BigInteger, DateTime, Identity, Index, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.errors import ProviderRateLimited, ProviderUnavailable
from app.db.base import Base
from app.db.session import Database

logger = logging.getLogger(__name__)

PROVIDER: Final = "ojp"
MINUTE_LIMIT: Final = 45
DAY_LIMIT: Final = 20_000
MINUTE: Final = timedelta(seconds=60)
DAY: Final = timedelta(hours=24)
# Constant key of the advisory lock, the same in every process ("ojp_budg" as ASCII).
OJP_BUDGET_LOCK_ID: Final = 0x6F6A705F62756467
# Bounded waits inside the budget transaction (milliseconds); then fail closed.
LOCK_TIMEOUT_MS: Final = 5_000
STATEMENT_TIMEOUT_MS: Final = 5_000


class RequestBudget(Protocol):
    """What ``OjpClient`` needs: count one request or raise a ``ProviderError``."""

    async def acquire(self) -> None: ...


class OjpRequestLog(Base):
    """One row per OJP request allowed to be sent (no user or request data)."""

    __tablename__ = "ojp_request_log"
    __table_args__ = (Index("ix_ojp_request_log_requested_at", "requested_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


@dataclass(frozen=True, slots=True)
class Window:
    reason: str
    limit: int
    length: timedelta


def budget_windows(per_minute: int = MINUTE_LIMIT, per_day: int = DAY_LIMIT) -> tuple[Window, ...]:
    if per_minute < 1 or per_day < 1:
        raise ValueError("budget limits must be positive")
    return (Window("budget_minute", per_minute, MINUTE), Window("budget_day", per_day, DAY))


def refusal(
    now: datetime, windows: Sequence[Window], blocking: Sequence[datetime | None]
) -> tuple[str, int] | None:
    """``(reason, retry_after)`` of the window that blocks longest, or ``None``.

    ``blocking[i]`` is ``None`` if window ``i`` has room, else the time of the request that
    must leave it first (the ``count - limit + 1``-th oldest inside it). A request at
    ``t`` stays inside a window while ``t > now - length``.
    """
    waits = [
        ((moment + window.length - now).total_seconds(), window.reason)
        for window, moment in zip(windows, blocking, strict=True)
        if moment is not None
    ]
    if not waits:
        return None
    wait, reason = max(waits)
    return reason, max(1, math.ceil(wait))


class PostgresOjpBudget:
    """``RequestBudget`` backed by ``ojp_request_log`` (see the module notes)."""

    def __init__(
        self,
        database: Database,
        *,
        per_minute: int = MINUTE_LIMIT,
        per_day: int = DAY_LIMIT,
    ) -> None:
        self._database = database
        self._windows = budget_windows(per_minute, per_day)

    def __repr__(self) -> str:
        return "PostgresOjpBudget()"

    async def acquire(self) -> None:
        try:
            decision = await anyio.to_thread.run_sync(self._acquire_sync)
        except SQLAlchemyError as exc:
            # Fail closed; only the exception class is logged (no SQL, URL or parameters).
            logger.warning("OJP request budget unavailable: %s", type(exc).__name__)
            raise ProviderUnavailable(PROVIDER, "budget_unavailable") from None
        if decision is not None:
            reason, retry_after = decision
            logger.warning("OJP request budget exhausted: %s", reason)
            raise ProviderRateLimited(PROVIDER, reason, retry_after)

    def _acquire_sync(self) -> tuple[str, int] | None:
        with self._database.sessionmaker() as session, session.begin():
            # SET does not accept bind parameters; the values are integer constants.
            session.execute(text(f"SET LOCAL lock_timeout = {LOCK_TIMEOUT_MS}"))
            session.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))
            session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": OJP_BUDGET_LOCK_ID})
            now: datetime = session.execute(text("SELECT clock_timestamp()")).scalar_one()
            session.execute(
                text("DELETE FROM ojp_request_log WHERE requested_at <= :cutoff"),
                {"cutoff": now - DAY},
            )
            blocking = [self._blocking(session, now, window) for window in self._windows]
            decision = refusal(now, self._windows, blocking)
            if decision is None:
                session.execute(
                    text("INSERT INTO ojp_request_log (requested_at) VALUES (:now)"),
                    {"now": now},
                )
            return decision

    @staticmethod
    def _blocking(session: Session, now: datetime, window: Window) -> datetime | None:
        """The request that must leave ``window`` before one more fits, or ``None``."""
        since = now - window.length
        count: int = session.execute(
            text("SELECT count(*) FROM ojp_request_log WHERE requested_at > :since"),
            {"since": since},
        ).scalar_one()
        if count < window.limit:
            return None
        moment: datetime = session.execute(
            text(
                "SELECT requested_at FROM ojp_request_log WHERE requested_at > :since "
                "ORDER BY requested_at OFFSET :skip LIMIT 1"
            ),
            {"since": since, "skip": count - window.limit},
        ).scalar_one()
        return moment
