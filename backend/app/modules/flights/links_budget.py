"""Request budget of the Travelpayouts Partner Links API.

Travelpayouts limit: at most 100 requests per minute per
``marker``; one HTTP request may carry up to 10 links and counts as ONE request. Project
decision: at most ``MINUTE_LIMIT`` = 80 POSTs in any 60 s per marker (a
20 % reserve), and a pause shared by every process after a 429. This budget is separate
from the Data API budget (``app.modules.flights.budget``, 240 / 60 s, tables
``travelpayouts_request_log`` / ``travelpayouts_pause``): the two never share a table or a
lock, and neither module imports the other.

* ``LinksRequestBudget`` — the interface ``PartnerLinksService`` uses:
  ``acquire(marker)`` once before every POST (one slot for that marker, or a
  ``ProviderError`` and nothing is sent), and ``pause(marker, retry_after)`` after a 429
  (the shared pause; the seconds until it ends, or a ``ProviderError``).
* ``links_decision`` — the pure decision: an active pause refuses first
  (``links_paused``), else ``None`` if one more request of this marker fits the window,
  else ``(links_budget_exhausted, retry_after)`` (``app.core.request_budget.refusal``).
* ``links_pause_seconds`` — the length of a pause after a 429, always
  ``1..MAX_PAUSE`` (15 min): delay seconds, or an HTTP-date measured against the DATABASE
  clock; missing, invalid, zero, or a date not in the future → ``DEFAULT_PAUSE`` (60 s):
  a 429 means the limit was reached, so a meaningless hint never shortens the pause to
  nothing, and an excessive one is capped.
* ``PostgresLinksBudget`` — the shared implementation over table
  ``travelpayouts_links_request_log`` (migration ``0004``) and table
  ``travelpayouts_links_pause`` (migration ``0005``, one row per marker,
  ``paused_until timestamptz``; no row = no pause). Every database needs both migrations; without
  them each request is refused.
  ``acquire(marker)`` is ONE transaction in a worker thread:

  0. ``SET TRANSACTION ISOLATION LEVEL READ COMMITTED`` — the first statement of the
     transaction, before any query takes a snapshot. The reads below are
     correct only if they see what the previous holder of the lock committed; under
     ``REPEATABLE READ`` or ``SERIALIZABLE`` the snapshot would be taken by the lock query
     itself, before the wait, and the limit or a pause could be missed. Only this
     transaction is affected (no server, role or engine setting changes); if any query
     had run before it, PostgreSQL refuses the ``SET`` and the budget fails closed;
  1. ``SET LOCAL lock_timeout`` and ``statement_timeout`` (5 s each);
  2. ``pg_advisory_xact_lock(LINKS_LOCK_SPACE, <marker key>)`` — the two-``int4`` form:
     PostgreSQL keeps one-``bigint`` keys and two-``int4`` keys in separate key spaces, so
     this lock can never meet the OJP or Data API budget locks (both one-``bigint``).
     ``LINKS_LOCK_SPACE`` is "tplk" as ASCII; the marker key is ``marker mod (2^31 - 1)``,
     computed here and cast to ``integer`` in SQL (whatever integer type the driver
     sends, the two-``int4`` variant is chosen). Two markers with the same key only wait
     for each other; their counts and pauses stay separate (``WHERE marker = …``);
  3. ``clock_timestamp()`` after the lock — one database clock for every process;
  4. reads this marker's ``paused_until``; an active pause (``now < paused_until``)
     refuses at once with ``links_paused`` and the seconds left — nothing deleted or
     inserted. An expired row is simply ignored (and kept: no process ever deletes a
     pause, so none can lift a pause another one recorded);
  5. deletes this marker's rows with ``requested_at <= now - 60 s`` — and nothing else:
     a transaction touches only rows of the marker whose lock it holds, so two markers
     never wait for each other's rows (no deadlock). A marker keeps at most its last
     window of rows (≤ 80) until its next request;
  6. reads this marker's rows with ``requested_at > now - 60 s`` — the same boundary as the
     delete and as ``links_decision``: a request exactly 60 s old is outside the window
     everywhere;
  7. ``links_decision``; only if there is room, ``INSERT`` one row;
  8. commit releases the lock. A full window → ``links_budget_exhausted``, an active pause
     → ``links_paused`` (both ``ProviderRateLimited`` with ``retry_after``, nothing
     inserted); any database error, lock or statement timeout, or an error of the commit
     itself (result unknown) → ``links_budget_unavailable``, fail closed: no slot is ever
     given while the state is unknown.

  ``pause(marker, retry_after)`` is ONE transaction with the same steps 0–3 (the same
  marker lock, so it is ordered with every ``acquire`` of that marker), then
  ``links_pause_seconds`` with the database time and an atomic upsert:
  ``INSERT … ON CONFLICT (marker) DO UPDATE SET paused_until =
  GREATEST(existing, new) RETURNING paused_until`` — a shorter pause never shortens a
  longer one, and two 429s at once both end at the later of their ends (the lock
  serialises them; ``GREATEST`` alone would already keep the maximum). The answer is the
  seconds until the recorded end. Any failure → ``links_pause_unavailable`` (fail closed:
  the caller refuses; the pause is then not shared, see the service notes).

  A request that took its slot before a pause was committed may still be sent: the HTTP
  call happens after the budget transaction (the lock is never held across the network).
  It was counted, so the limit holds; if it also meets a 429 it only lengthens the pause.
  A task cancelled while its ``acquire`` runs does not stop the worker thread: the task
  ends (no POST), the thread finishes the transaction on its own, and the slot is
  committed and lost — the safe side; a slot is never reused or given twice. A
  cancelled ``pause`` is likewise still recorded.

  Across processes this holds only because every process uses the same database and the
  same lock. Unit tests show it on a fake database;
  ``tests/integration/test_links_budget_postgres.py`` checks it on a disposable PostgreSQL.

Built only by ``PartnerLinksService.from_settings``, which never uses any
other budget; that factory is called only for the projects that are switched on.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Final, Protocol

import anyio.to_thread
from sqlalchemy import BigInteger, CheckConstraint, DateTime, Identity, Index, text
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.errors import ProviderRateLimited, ProviderUnavailable
from app.core.request_budget import refusal
from app.db.base import Base
from app.db.session import Database
from app.modules.flights.partner_links import links_windows

logger = logging.getLogger(__name__)

PROVIDER: Final = "travelpayouts_links"
EXHAUSTED: Final = "links_budget_exhausted"
UNAVAILABLE: Final = "links_budget_unavailable"
PAUSED: Final = "links_paused"
PAUSE_UNAVAILABLE: Final = "links_pause_unavailable"
# Project decision: 80 POSTs per 60 s per marker, 80 % of the provider's
# REQUESTS_PER_MINUTE_PER_MARKER (100). A budget may be built with less, never with more.
MINUTE_LIMIT: Final = 80
# The shared pause after a 429 (seconds): the default when the provider gives no usable
# hint, and the longest one pause may be.
DEFAULT_PAUSE: Final = 60
MAX_PAUSE: Final = 15 * 60
# Key space of the two-int4 advisory lock: "tplk" as ASCII (fits a signed int4).
LINKS_LOCK_SPACE: Final = 0x74706C6B
INT4_MAX: Final = 2**31 - 1
BIGINT_MAX: Final = 2**63 - 1
# Bounded waits inside the budget transaction (milliseconds); then fail closed.
LOCK_TIMEOUT_MS: Final = 5_000
STATEMENT_TIMEOUT_MS: Final = 5_000


# A parsed ``Retry-After``: delay seconds, or an HTTP-date (timezone-aware).
type RetryAfter = int | datetime


class LinksRequestBudget(Protocol):
    """One slot per Partner Links POST and the pause after a 429, per marker, shared by
    all processes."""

    async def acquire(self, marker: int) -> None:
        """Take one slot for ``marker`` or raise ``ProviderRateLimited`` (full window or
        active pause, ``retry_after`` in seconds) / ``ProviderUnavailable`` (storage down:
        fail closed)."""
        ...

    async def pause(self, marker: int, retry_after: RetryAfter | None) -> int:
        """Record the pause after a 429 for ``marker`` (never shortening a longer one) and
        return the seconds until it ends, or raise ``ProviderUnavailable``."""
        ...


def links_pause_seconds(retry_after: object, now: datetime) -> int:
    """Length of the shared pause after a 429, always ``1..MAX_PAUSE`` seconds.

    ``retry_after`` — delay seconds (an ``int``), or a timezone-aware HTTP-date measured
    against ``now`` (the database time). Positive values are rounded up and capped at
    ``MAX_PAUSE``; ``None``, zero, a date not in the future, a naive date, a bool or any
    other type → ``DEFAULT_PAUSE`` (the 429 itself says the limit was reached).
    """
    if isinstance(retry_after, datetime):
        if retry_after.tzinfo is None:
            return DEFAULT_PAUSE
        seconds = (retry_after - now).total_seconds()
    elif type(retry_after) is int:
        seconds = retry_after
    else:
        return DEFAULT_PAUSE
    if not seconds > 0:
        return DEFAULT_PAUSE
    return min(MAX_PAUSE, math.ceil(seconds))


def links_decision(
    now: datetime,
    requested_at: Sequence[datetime],
    per_minute: int = MINUTE_LIMIT,
    paused_until: datetime | None = None,
) -> tuple[str, int] | None:
    """Whether one more request of ONE marker may go at ``now``.

    An active pause (``now < paused_until``) refuses first: ``(PAUSED, seconds left)``.
    ``requested_at`` are the recorded requests of that marker (older ones are ignored: a
    request at ``t`` counts while ``t > now - 60 s``). ``None`` if there is room, else
    ``(EXHAUSTED, seconds until the oldest blocking request leaves the window)``.
    """
    if paused_until is not None and now < paused_until:
        return PAUSED, max(1, math.ceil((paused_until - now).total_seconds()))
    windows = links_windows(per_minute)
    (window,) = windows
    inside = sorted(moment for moment in requested_at if moment > now - window.length)
    blocking = None if len(inside) < window.limit else inside[len(inside) - window.limit]
    refused = refusal(now, windows, [blocking])
    return None if refused is None else (EXHAUSTED, refused[1])


def links_budget_exhausted(retry_after: int) -> ProviderRateLimited:
    return ProviderRateLimited(PROVIDER, EXHAUSTED, max(1, retry_after))


def links_paused(retry_after: int) -> ProviderRateLimited:
    return ProviderRateLimited(PROVIDER, PAUSED, max(1, retry_after))


def links_budget_unavailable() -> ProviderUnavailable:
    return ProviderUnavailable(PROVIDER, UNAVAILABLE)


def links_pause_unavailable() -> ProviderUnavailable:
    return ProviderUnavailable(PROVIDER, PAUSE_UNAVAILABLE)


class TravelpayoutsLinksRequestLog(Base):
    """One row per Partner Links POST allowed to be sent: the marker and the database time
    only (no URL, user or request data). Migration ``0004``."""

    __tablename__ = "travelpayouts_links_request_log"
    __table_args__ = (
        Index("ix_travelpayouts_links_request_log_marker_requested_at", "marker", "requested_at"),
        Index("ix_travelpayouts_links_request_log_requested_at", "requested_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    marker: Mapped[int] = mapped_column(BigInteger, nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TravelpayoutsLinksPause(Base):
    """The shared pause after a 429, one row per marker (no row = no pause). The primary
    key is the only index needed: every statement selects one marker. Migration ``0005``."""

    __tablename__ = "travelpayouts_links_pause"
    __table_args__ = (CheckConstraint("marker > 0", name="marker_positive"),)

    marker: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    paused_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


def marker_lock_key(marker: int) -> int:
    """The second ``int4`` of the advisory lock for ``marker`` (``0 .. 2^31 - 2``)."""
    return marker % INT4_MAX


class PostgresLinksBudget:
    """``LinksRequestBudget`` backed by PostgreSQL (see the module notes)."""

    def __init__(self, database: Database, *, per_minute: int = MINUTE_LIMIT) -> None:
        # The reserve is enforced, not only defaulted: never more than MINUTE_LIMIT.
        if type(per_minute) is not int or not 1 <= per_minute <= MINUTE_LIMIT:
            raise ValueError("per_minute must be 1..80")
        self._database = database
        self._per_minute = per_minute

    def __repr__(self) -> str:
        return "PostgresLinksBudget()"

    async def acquire(self, marker: int) -> None:
        _check_marker(marker)
        failure: str | None = None
        try:
            refused = await anyio.to_thread.run_sync(self._acquire_sync, marker)
        except Exception as exc:
            # Database errors, lock or statement timeouts and an unknown commit outcome all
            # fail closed; only the exception class is logged (no SQL, URL or parameters).
            failure = type(exc).__name__
        if failure is not None:
            # Raised outside the handler: no chained database error (its
            # SQL, parameters or connection details) is kept, not even as __context__.
            logger.warning("Partner Links request budget unavailable: %s", failure)
            raise links_budget_unavailable() from None
        if refused is not None:
            reason, retry_after = refused
            logger.warning("Partner Links request budget refused: %s", reason)
            if reason == PAUSED:
                raise links_paused(retry_after)
            raise links_budget_exhausted(retry_after)

    async def pause(self, marker: int, retry_after: RetryAfter | None) -> int:
        """Share the pause after a 429 with every process; the seconds until it ends (see
        the module notes). Any failure → ``links_pause_unavailable`` (class name logged)."""
        _check_marker(marker)
        failure: str | None = None
        try:
            left = await anyio.to_thread.run_sync(self._pause_sync, marker, retry_after)
        except Exception as exc:
            failure = type(exc).__name__
        if failure is not None:  # raised outside the handler, as in acquire
            logger.warning("Partner Links pause not recorded: %s", failure)
            raise links_pause_unavailable() from None
        logger.warning("Partner Links requests paused for %d s after HTTP 429", left)
        return left

    def _acquire_sync(self, marker: int) -> tuple[str, int] | None:
        with self._database.sessionmaker() as session, session.begin():
            # First statement of the transaction: before any snapshot (see the notes).
            session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            now = self._locked_now(session, marker)
            paused_until = self._paused_until(session, marker)
            if paused_until is not None and now < paused_until:
                return links_decision(now, (), self._per_minute, paused_until)
            window = links_windows(self._per_minute)[0].length
            session.execute(
                text(
                    "DELETE FROM travelpayouts_links_request_log "
                    "WHERE marker = :marker AND requested_at <= :cutoff"
                ),
                {"marker": marker, "cutoff": now - window},
            )
            recent: list[datetime] = list(
                session.execute(
                    text(
                        "SELECT requested_at FROM travelpayouts_links_request_log "
                        "WHERE marker = :marker AND requested_at > :since "
                        "ORDER BY requested_at"
                    ),
                    {"marker": marker, "since": now - window},
                ).scalars()
            )
            refused = links_decision(now, recent, self._per_minute)
            if refused is None:
                session.execute(
                    text(
                        "INSERT INTO travelpayouts_links_request_log (marker, requested_at) "
                        "VALUES (:marker, :now)"
                    ),
                    {"marker": marker, "now": now},
                )
            return refused

    def _pause_sync(self, marker: int, retry_after: RetryAfter | None) -> int:
        with self._database.sessionmaker() as session, session.begin():
            session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            now = self._locked_now(session, marker)
            seconds = links_pause_seconds(retry_after, now)
            until: datetime = session.execute(
                text(
                    "INSERT INTO travelpayouts_links_pause (marker, paused_until) "
                    "VALUES (:marker, :until) "
                    "ON CONFLICT (marker) DO UPDATE SET paused_until = "
                    "GREATEST(travelpayouts_links_pause.paused_until, EXCLUDED.paused_until) "
                    "RETURNING paused_until"
                ),
                {"marker": marker, "until": now + timedelta(seconds=seconds)},
            ).scalar_one()
            return max(1, math.ceil((until - now).total_seconds()))

    @staticmethod
    def _paused_until(session: Session, marker: int) -> datetime | None:
        paused_until: datetime | None = session.execute(
            text("SELECT paused_until FROM travelpayouts_links_pause WHERE marker = :marker"),
            {"marker": marker},
        ).scalar_one_or_none()
        return paused_until

    @staticmethod
    def _locked_now(session: Session, marker: int) -> datetime:
        # SET does not accept bind parameters; the values are integer constants.
        session.execute(text(f"SET LOCAL lock_timeout = {LOCK_TIMEOUT_MS}"))
        session.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))
        session.execute(
            text("SELECT pg_advisory_xact_lock(CAST(:space AS integer), CAST(:key AS integer))"),
            {"space": LINKS_LOCK_SPACE, "key": marker_lock_key(marker)},
        )
        now: datetime = session.execute(text("SELECT clock_timestamp()")).scalar_one()
        return now


def _check_marker(marker: object) -> None:
    if type(marker) is not int or not 0 < marker <= BIGINT_MAX:
        raise ValueError("marker must be a positive bigint")
