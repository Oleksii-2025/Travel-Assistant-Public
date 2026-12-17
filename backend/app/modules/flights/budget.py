"""Shared request budget of the Travelpayouts token in PostgreSQL.

Travelpayouts limits ``/v2/prices/month-matrix`` to 300 requests per minute; a 429 blocks
access until the end of the minute (its published API rate limits). The project allows
itself at most ``MINUTE_LIMIT`` (240, a 20 % reserve) requests in any 60 s, shared by every
user, process, worker, replica and restart. The same design as the OJP budget
(``app.modules.trains.budget``); its own tables and lock:

* table ``travelpayouts_request_log`` — one row per request that was allowed to be sent;
* table ``travelpayouts_pause`` — at most one row (``id = 1``): until when every process
  sends nothing after Travelpayouts answered 429;
* ``acquire()`` is ONE transaction: ``pg_advisory_xact_lock(TRAVELPAYOUTS_BUDGET_LOCK_ID)``
  serializes every caller of every process, then the time is read from PostgreSQL
  (``clock_timestamp()`` after the lock: one clock for all processes). An active pause
  refuses (``provider_paused``); otherwise rows older than the window are deleted, the
  window is counted and — only if it has room — the new row is inserted. Commit releases
  the lock. Nothing is kept in process memory, so a restart resets nothing;
* ``pause(retry_after, rate_limit_reset)`` records the shared pause after a 429 under the
  same lock, with the database time: ``pause_seconds`` turns the provider's hints into
  ``1..MAX_PAUSE`` seconds (an HTTP-date ``Retry-After`` is measured against the database
  clock, the one clock of the budget), the row keeps the later end (a pause is never
  shortened) and the seconds until that end are returned;
* a full window or an active pause → ``ProviderRateLimited`` with the seconds until a
  request may go (``retry_after``, at least 1); nothing is inserted;
* PostgreSQL unavailable, slow (``lock_timeout`` / ``statement_timeout``) or failing →
  ``ProviderUnavailable("travelpayouts", "budget_unavailable")`` — fail closed: nothing is
  sent. Database details are never put in the error or the log.

The budget is enforced inside ``TravelpayoutsClient.month_matrix`` (the only place that
sends), so no caller can reach Travelpayouts around it. Logs carry fixed reason codes only.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import Final, Protocol

import anyio.to_thread
from sqlalchemy import BigInteger, CheckConstraint, DateTime, Identity, Index, SmallInteger, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.errors import ProviderRateLimited, ProviderUnavailable
from app.core.request_budget import Window, refusal
from app.db.base import Base
from app.db.session import Database

logger = logging.getLogger(__name__)

PROVIDER: Final = "travelpayouts"
# Official limit of /v2/prices/month-matrix (requests per minute, API rate limits article).
PROVIDER_MINUTE_LIMIT: Final = 300
# 240 in any 60 s (80 % of the official limit).
MINUTE_LIMIT: Final = 240
MINUTE: Final = timedelta(seconds=60)
# A 429 blocks "until the end of the minute": a shared pause lasts at most one minute.
MAX_PAUSE: Final = 60
# Constant key of the advisory lock, the same in every process ("tp_budgt" as ASCII);
# different from the OJP budget's key.
TRAVELPAYOUTS_BUDGET_LOCK_ID: Final = 0x74705F6275646774
# Bounded waits inside the budget transaction (milliseconds); then fail closed.
LOCK_TIMEOUT_MS: Final = 5_000
STATEMENT_TIMEOUT_MS: Final = 5_000
PAUSE_ROW_ID: Final = 1


# A parsed ``Retry-After``: delay seconds, or an HTTP-date (timezone-aware).
type RetryAfter = int | datetime


class FlightsRequestBudget(Protocol):
    """What ``TravelpayoutsClient`` needs: count one request (or raise a
    ``ProviderError``), and share a pause after a 429."""

    async def acquire(self) -> None: ...

    async def pause(
        self, retry_after: RetryAfter | None, rate_limit_reset: int | None = None
    ) -> int: ...


class TravelpayoutsRequestLog(Base):
    """One row per Travelpayouts request allowed to be sent (no user or request data)."""

    __tablename__ = "travelpayouts_request_log"
    __table_args__ = (Index("ix_travelpayouts_request_log_requested_at", "requested_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TravelpayoutsPause(Base):
    """The shared pause after a 429: at most one row, ``id = 1``."""

    __tablename__ = "travelpayouts_pause"
    __table_args__ = (CheckConstraint("id = 1", name="single_row"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    paused_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


def minute_windows(per_minute: int = MINUTE_LIMIT) -> tuple[Window, ...]:
    if per_minute < 1:
        raise ValueError("budget limit must be positive")
    return (Window("budget_minute", per_minute, MINUTE),)


def decision(
    now: datetime,
    paused_until: datetime | None,
    windows: tuple[Window, ...],
    blocking: list[datetime | None],
) -> tuple[str, int] | None:
    """``(reason, retry_after)`` if no request may go now, else ``None``.

    An active pause (``now < paused_until``) refuses first, with the seconds until it
    ends; otherwise the window decides (``app.core.request_budget.refusal``).
    """
    if paused_until is not None and now < paused_until:
        return "provider_paused", max(1, math.ceil((paused_until - now).total_seconds()))
    return refusal(now, windows, blocking)


def _bounded(seconds: float) -> int:
    return min(MAX_PAUSE, max(1, math.ceil(seconds)))


def pause_seconds(
    retry_after: RetryAfter | None, now: datetime, rate_limit_reset: int | None = None
) -> int:
    """Length of the shared pause after a 429, always ``1..MAX_PAUSE`` seconds.

    * ``retry_after`` — delay seconds, or an HTTP-date measured against ``now`` (the
      database time: a date in the past gives the minimum, 1 s); ``None`` or anything
      unusable (a bool, a naive datetime, another type) → ``MAX_PAUSE``, the safe default
      (Travelpayouts blocks "until the end of the minute");
    * ``rate_limit_reset`` — ``X-Rate-Limit-Reset`` read as delay seconds: it may only
      LENGTHEN the pause, never shorten it, so it cannot make the project send too early.
    """
    if isinstance(retry_after, datetime) and retry_after.tzinfo is not None:
        seconds = _bounded((retry_after - now).total_seconds())
    elif isinstance(retry_after, int) and not isinstance(retry_after, bool):
        seconds = _bounded(retry_after)
    else:
        seconds = MAX_PAUSE
    if isinstance(rate_limit_reset, int) and not isinstance(rate_limit_reset, bool):
        seconds = max(seconds, _bounded(rate_limit_reset))
    return seconds


class PostgresTravelpayoutsBudget:
    """``FlightsRequestBudget`` backed by PostgreSQL (see the module notes)."""

    def __init__(self, database: Database, *, per_minute: int = MINUTE_LIMIT) -> None:
        self._database = database
        self._windows = minute_windows(per_minute)

    def __repr__(self) -> str:
        return "PostgresTravelpayoutsBudget()"

    async def acquire(self) -> None:
        try:
            refused = await anyio.to_thread.run_sync(self._acquire_sync)
        except SQLAlchemyError as exc:
            # Fail closed; only the exception class is logged (no SQL, URL or parameters).
            logger.warning("Travelpayouts request budget unavailable: %s", type(exc).__name__)
            raise ProviderUnavailable(PROVIDER, "budget_unavailable") from None
        if refused is not None:
            reason, retry_after = refused
            logger.warning("Travelpayouts request budget refused: %s", reason)
            raise ProviderRateLimited(PROVIDER, reason, retry_after)

    async def pause(
        self, retry_after: RetryAfter | None, rate_limit_reset: int | None = None
    ) -> int:
        """Share the pause after a 429 with every process; the seconds until it ends.

        The length comes from ``pause_seconds`` with the database time; an existing longer
        pause is kept (the answer is then the time left of that one). A database failure is
        logged (class name only) and raised as ``ProviderUnavailable("pause_unavailable")``.
        """
        try:
            left = await anyio.to_thread.run_sync(self._pause_sync, retry_after, rate_limit_reset)
        except SQLAlchemyError as exc:
            logger.warning("Travelpayouts pause not recorded: %s", type(exc).__name__)
            raise ProviderUnavailable(PROVIDER, "pause_unavailable") from None
        logger.warning("Travelpayouts requests paused for %d s after HTTP 429", left)
        return left

    def _locked_now(self, session: Session) -> datetime:
        # SET does not accept bind parameters; the values are integer constants.
        session.execute(text(f"SET LOCAL lock_timeout = {LOCK_TIMEOUT_MS}"))
        session.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))
        session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": TRAVELPAYOUTS_BUDGET_LOCK_ID}
        )
        now: datetime = session.execute(text("SELECT clock_timestamp()")).scalar_one()
        return now

    def _acquire_sync(self) -> tuple[str, int] | None:
        with self._database.sessionmaker() as session, session.begin():
            now = self._locked_now(session)
            paused_until: datetime | None = session.execute(
                text("SELECT paused_until FROM travelpayouts_pause WHERE id = :id"),
                {"id": PAUSE_ROW_ID},
            ).scalar_one_or_none()
            longest = max(window.length for window in self._windows)
            session.execute(
                text("DELETE FROM travelpayouts_request_log WHERE requested_at <= :cutoff"),
                {"cutoff": now - longest},
            )
            blocking = [self._blocking(session, now, window) for window in self._windows]
            refused = decision(now, paused_until, self._windows, blocking)
            if refused is None:
                session.execute(
                    text("INSERT INTO travelpayouts_request_log (requested_at) VALUES (:now)"),
                    {"now": now},
                )
            return refused

    def _pause_sync(self, retry_after: RetryAfter | None, rate_limit_reset: int | None) -> int:
        with self._database.sessionmaker() as session, session.begin():
            now = self._locked_now(session)
            seconds = pause_seconds(retry_after, now, rate_limit_reset)
            until: datetime = session.execute(
                text(
                    "INSERT INTO travelpayouts_pause (id, paused_until) VALUES (:id, :until) "
                    "ON CONFLICT (id) DO UPDATE SET paused_until = "
                    "GREATEST(travelpayouts_pause.paused_until, EXCLUDED.paused_until) "
                    "RETURNING paused_until"
                ),
                {"id": PAUSE_ROW_ID, "until": now + timedelta(seconds=seconds)},
            ).scalar_one()
            return max(1, math.ceil((until - now).total_seconds()))

    @staticmethod
    def _blocking(session: Session, now: datetime, window: Window) -> datetime | None:
        """The request that must leave ``window`` before one more fits, or ``None``."""
        since = now - window.length
        count: int = session.execute(
            text("SELECT count(*) FROM travelpayouts_request_log WHERE requested_at > :since"),
            {"since": since},
        ).scalar_one()
        if count < window.limit:
            return None
        moment: datetime = session.execute(
            text(
                "SELECT requested_at FROM travelpayouts_request_log WHERE requested_at > :since "
                "ORDER BY requested_at OFFSET :skip LIMIT 1"
            ),
            {"since": since, "skip": count - window.limit},
        ).scalar_one()
        return moment
