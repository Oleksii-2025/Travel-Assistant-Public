"""Request budget of Travelpayouts GraphQL in PostgreSQL.

Travelpayouts limits GraphQL to 60 requests a minute per partner account. The project allows
itself at most ``MINUTE_LIMIT`` = 48 requests in any 60 s (a 20 % reserve, as for
``month-matrix``), shared by every user, process, worker, replica and restart. This budget
is separate from the ``month-matrix`` budget (``app.modules.flights.budget``: tables
``travelpayouts_request_log`` / ``travelpayouts_pause``, 240 / 60 s) and from the Partner
Links budget (``app.modules.flights.links_budget``): no table, lock or counter is shared,
and neither of those modules is changed. Only the 429 helpers ``RetryAfter`` /
``FlightsRequestBudget`` (the interface ``TravelpayoutsGraphqlClient`` already uses) are
imported from ``budget``.

Tables (migration ``0006``; over a database without it every request is refused):

* ``travelpayouts_graphql_request_log`` — one row per GraphQL request allowed to be sent:
  the database time only (no route, user or request data);
* ``travelpayouts_graphql_pause`` — at most one row (``id = 1``): until when every process
  sends nothing after GraphQL answered 429. No row = no pause; an expired row is ignored
  (never deleted, so no process can lift a pause another one recorded).

"Per partner account": the application has ONE token (``TRAVELPAYOUTS_API_TOKEN``), so one
counter and one pause row are the account's budget for every process that uses this
database. Two deployments with the SAME token and DIFFERENT databases (a local stand and the
server) would each count 48: the account limit then holds only if they never run GraphQL at
the same time.

``acquire()`` is ONE transaction in a worker thread (the design of the Partner Links
budget, with one global key instead of one per marker):

0. ``SET TRANSACTION ISOLATION LEVEL READ COMMITTED`` — first statement, before any
   snapshot, so the reads after the lock see what the previous holder committed;
1. ``SET LOCAL lock_timeout`` / ``statement_timeout`` (5 s each);
2. ``pg_advisory_xact_lock(GRAPHQL_BUDGET_LOCK_ID)`` — one-``bigint`` key "tp_gqlbg",
   different from the OJP ("ojp_budg") and ``month-matrix`` ("tp_budgt") keys; the
   Partner Links lock uses the two-``int4`` key space and can never meet it. It
   serializes every caller of every process and is released by commit or rollback;
3. ``clock_timestamp()`` after the lock — one database clock for every process;
4. an active pause (``now < paused_until``) refuses at once (``graphql_paused``);
5. rows with ``requested_at <= now - 60 s`` are deleted (the table keeps at most one
   window, ≤ 48 rows), the rows still inside are read;
6. ``graphql_decision``; only if there is room, one row is inserted;
7. commit. A full window → ``graphql_budget_exhausted``, a pause → ``graphql_paused``
   (both ``ProviderRateLimited`` with ``retry_after`` ≥ 1, nothing inserted). Any error —
   connection, lock or statement timeout, SQL, or the commit itself (outcome unknown) →
   ``ProviderUnavailable("graphql_budget_unavailable")``: fail closed, nothing is sent.

``pause(retry_after, rate_limit_reset)`` is ONE transaction with steps 0–3 and an atomic
upsert keeping the LATER end (``GREATEST``): a shorter pause never shortens a longer one.
``graphql_pause_seconds`` gives ``1..MAX_PAUSE`` (60 s; the limit is per minute, so no
window needs longer): delay seconds or an HTTP-date measured against the DATABASE clock;
missing, invalid, zero or past → ``DEFAULT_PAUSE`` (60 s: the 429 itself says the limit was
reached); ``X-Rate-Limit-Reset`` (read as delay seconds) may only lengthen the pause. Any
failure → ``ProviderUnavailable("graphql_pause_unavailable")``.

Errors and logs carry fixed reason codes and exception class names only: no SQL, URL,
parameters or connection details, and the database error is not chained. The HTTP call
happens after the budget transaction (the lock is never held across the network).

Built only by ``FlightObservationsService.from_settings`` (called by ``create_app`` when
``FLIGHT_OBSERVATIONS_ENABLED`` is on and a database is configured); used only by
``TravelpayoutsGraphqlClient``.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Final

import anyio.to_thread
from sqlalchemy import BigInteger, CheckConstraint, DateTime, Identity, Index, SmallInteger, text
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.errors import ProviderRateLimited, ProviderUnavailable
from app.core.request_budget import Window, refusal
from app.db.base import Base
from app.db.session import Database
from app.modules.flights.budget import RetryAfter

logger = logging.getLogger(__name__)

PROVIDER: Final = "travelpayouts"
EXHAUSTED: Final = "graphql_budget_exhausted"
PAUSED: Final = "graphql_paused"
UNAVAILABLE: Final = "graphql_budget_unavailable"
PAUSE_UNAVAILABLE: Final = "graphql_pause_unavailable"
# Provider limit: 60 GraphQL requests a minute per partner account.
PROVIDER_MINUTE_LIMIT: Final = 60
# 48 in any 60 s (80 %). A budget may be built with less, never with more.
MINUTE_LIMIT: Final = 48
MINUTE: Final = timedelta(seconds=60)
DEFAULT_PAUSE: Final = 60
MAX_PAUSE: Final = 60
# "tp_gqlbg" as ASCII: a one-bigint key of its own (see the module notes).
GRAPHQL_BUDGET_LOCK_ID: Final = 0x74705F67716C6267
LOCK_TIMEOUT_MS: Final = 5_000
STATEMENT_TIMEOUT_MS: Final = 5_000
PAUSE_ROW_ID: Final = 1

LOG_TABLE: Final = "travelpayouts_graphql_request_log"
PAUSE_TABLE: Final = "travelpayouts_graphql_pause"


class TravelpayoutsGraphqlRequestLog(Base):
    """One row per GraphQL request allowed to be sent (database time only). Migration 0006."""

    __tablename__ = LOG_TABLE
    __table_args__ = (Index("ix_travelpayouts_graphql_request_log_requested_at", "requested_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TravelpayoutsGraphqlPause(Base):
    """The shared pause after a GraphQL 429: at most one row, ``id = 1``. Migration 0006."""

    __tablename__ = PAUSE_TABLE
    __table_args__ = (CheckConstraint("id = 1", name="single_row"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    paused_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


def graphql_windows(per_minute: int = MINUTE_LIMIT) -> tuple[Window, ...]:
    return (Window("graphql_minute", per_minute, MINUTE),)


def graphql_decision(
    now: datetime,
    requested_at: Sequence[datetime],
    per_minute: int = MINUTE_LIMIT,
    paused_until: datetime | None = None,
) -> tuple[str, int] | None:
    """Whether one more GraphQL request may go at ``now``.

    An active pause refuses first: ``(PAUSED, seconds left)``. A request at ``t`` counts
    while ``t > now - 60 s``. ``None`` if there is room, else ``(EXHAUSTED, seconds until
    the oldest blocking request leaves the window)``, at least 1.
    """
    if paused_until is not None and now < paused_until:
        return PAUSED, max(1, math.ceil((paused_until - now).total_seconds()))
    windows = graphql_windows(per_minute)
    (window,) = windows
    inside = sorted(moment for moment in requested_at if moment > now - window.length)
    blocking = None if len(inside) < window.limit else inside[len(inside) - window.limit]
    refused = refusal(now, windows, [blocking])
    return None if refused is None else (EXHAUSTED, max(1, refused[1]))


def graphql_pause_seconds(
    retry_after: object, now: datetime, rate_limit_reset: object = None
) -> int:
    """Length of the shared pause after a GraphQL 429, always ``1..MAX_PAUSE`` seconds."""
    seconds: float | None = None
    if isinstance(retry_after, datetime):
        if retry_after.tzinfo is not None:
            seconds = (retry_after - now).total_seconds()
    elif type(retry_after) is int:
        seconds = retry_after
    pause = DEFAULT_PAUSE if seconds is None or not seconds > 0 else math.ceil(seconds)
    if type(rate_limit_reset) is int and rate_limit_reset > 0:
        pause = max(pause, rate_limit_reset)  # may only lengthen
    return min(MAX_PAUSE, max(1, pause))


class PostgresGraphqlBudget:
    """The GraphQL request budget backed by PostgreSQL (see the module notes); satisfies
    ``FlightsRequestBudget`` (``acquire()`` / ``pause(retry_after, rate_limit_reset)``)."""

    def __init__(self, database: Database, *, per_minute: int = MINUTE_LIMIT) -> None:
        # The reserve is enforced, not only defaulted: never more than MINUTE_LIMIT.
        if type(per_minute) is not int or not 1 <= per_minute <= MINUTE_LIMIT:
            raise ValueError("per_minute must be 1..48")
        self._database = database
        self._per_minute = per_minute

    def __repr__(self) -> str:
        return "PostgresGraphqlBudget()"

    async def acquire(self) -> None:
        failure: str | None = None
        try:
            refused = await anyio.to_thread.run_sync(self._acquire_sync)
        except Exception as exc:  # noqa: BLE001 - every failure fails closed
            failure = type(exc).__name__
        if failure is not None:
            # Raised outside the handler: no database error is chained (not even as
            # __context__), so no SQL, parameter or connection detail can leak.
            logger.warning("Travelpayouts GraphQL request budget unavailable: %s", failure)
            raise ProviderUnavailable(PROVIDER, UNAVAILABLE) from None
        if refused is not None:
            reason, retry_after = refused
            logger.warning("Travelpayouts GraphQL request budget refused: %s", reason)
            raise ProviderRateLimited(PROVIDER, reason, retry_after)

    async def pause(
        self, retry_after: RetryAfter | None, rate_limit_reset: int | None = None
    ) -> int:
        """Share the pause after a 429 with every process; the seconds until it ends."""
        failure: str | None = None
        try:
            left = await anyio.to_thread.run_sync(self._pause_sync, retry_after, rate_limit_reset)
        except Exception as exc:  # noqa: BLE001 - every failure fails closed
            failure = type(exc).__name__
        if failure is not None:
            logger.warning("Travelpayouts GraphQL pause not recorded: %s", failure)
            raise ProviderUnavailable(PROVIDER, PAUSE_UNAVAILABLE) from None
        logger.warning("Travelpayouts GraphQL requests paused for %d s after HTTP 429", left)
        return left

    def _acquire_sync(self) -> tuple[str, int] | None:
        with self._database.sessionmaker() as session, session.begin():
            now = _locked_now(session)
            paused_until = _paused_until(session)
            if paused_until is not None and now < paused_until:
                return graphql_decision(now, (), self._per_minute, paused_until)
            since = now - MINUTE
            session.execute(
                text("DELETE FROM travelpayouts_graphql_request_log WHERE requested_at <= :cutoff"),
                {"cutoff": since},
            )
            recent: list[datetime] = list(
                session.execute(
                    text(
                        "SELECT requested_at FROM travelpayouts_graphql_request_log "
                        "WHERE requested_at > :since ORDER BY requested_at"
                    ),
                    {"since": since},
                ).scalars()
            )
            refused = graphql_decision(now, recent, self._per_minute)
            if refused is None:
                session.execute(
                    text(
                        "INSERT INTO travelpayouts_graphql_request_log (requested_at) VALUES (:now)"
                    ),
                    {"now": now},
                )
            return refused

    def _pause_sync(self, retry_after: RetryAfter | None, rate_limit_reset: int | None) -> int:
        with self._database.sessionmaker() as session, session.begin():
            now = _locked_now(session)
            seconds = graphql_pause_seconds(retry_after, now, rate_limit_reset)
            until: datetime = session.execute(
                text(
                    "INSERT INTO travelpayouts_graphql_pause (id, paused_until) "
                    "VALUES (:id, :until) "
                    "ON CONFLICT (id) DO UPDATE SET paused_until = "
                    "GREATEST(travelpayouts_graphql_pause.paused_until, EXCLUDED.paused_until) "
                    "RETURNING paused_until"
                ),
                {"id": PAUSE_ROW_ID, "until": now + timedelta(seconds=seconds)},
            ).scalar_one()
            return max(1, math.ceil((until - now).total_seconds()))


def _locked_now(session: Session) -> datetime:
    # First statement of the transaction: before any snapshot (see the module notes).
    session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
    # SET does not accept bind parameters; the values are integer constants.
    session.execute(text(f"SET LOCAL lock_timeout = {LOCK_TIMEOUT_MS}"))
    session.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": GRAPHQL_BUDGET_LOCK_ID})
    now: datetime = session.execute(text("SELECT clock_timestamp()")).scalar_one()
    return now


def _paused_until(session: Session) -> datetime | None:
    paused_until: datetime | None = session.execute(
        text("SELECT paused_until FROM travelpayouts_graphql_pause WHERE id = :id"),
        {"id": PAUSE_ROW_ID},
    ).scalar_one_or_none()
    return paused_until
