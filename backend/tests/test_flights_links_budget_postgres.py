"""``PostgresLinksBudget`` without PostgreSQL.

``FakeLinksPostgres`` is an in-memory stand-in that executes exactly the statements the
budget sends: ``pg_advisory_xact_lock(int4, int4)`` is a lock per key held until the
transaction ends, the pause table is one ``paused_until`` per marker with the
``GREATEST`` upsert, ``SET TRANSACTION ISOLATION LEVEL`` is accepted only as the first
statement of a transaction (as PostgreSQL does) and the lock refuses to run without READ
COMMITTED, the clock is controllable, changes apply only on commit, and a failure can be
injected at any statement or at the commit. That proves the transaction logic (lock
first, database clock, refuse without inserting, one marker's window, parallel callers,
rollback, fail closed, the pause and its extension) without a server. **It does not prove
the limit or the pause across real connections or processes, nor the SQL against
PostgreSQL**: that is ``tests/integration/test_links_budget_postgres.py`` (needs a
disposable database). Migrations 0004 and 0005
are checked offline in ``tests/test_migrations.py``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError

from app.core.errors import ProviderRateLimited, ProviderUnavailable
from app.modules.flights.budget import TRAVELPAYOUTS_BUDGET_LOCK_ID
from app.modules.flights.links_budget import (
    DEFAULT_PAUSE,
    EXHAUSTED,
    INT4_MAX,
    LINKS_LOCK_SPACE,
    LOCK_TIMEOUT_MS,
    MAX_PAUSE,
    MINUTE_LIMIT,
    PAUSE_UNAVAILABLE,
    PAUSED,
    STATEMENT_TIMEOUT_MS,
    UNAVAILABLE,
    PostgresLinksBudget,
    marker_lock_key,
)
from app.modules.flights.links_client import CreatedLink, LinksRateLimited, PartnerLinksClient
from app.modules.flights.links_service import PartnerLinksService
from app.modules.flights.partner_links import (
    REQUESTS_PER_MINUTE_PER_MARKER,
    PartnerLinkCache,
    PartnerLinkError,
)
from app.modules.trains.budget import OJP_BUDGET_LOCK_ID
from tests.fakes import FAKE_DB_PASSWORD, FAKE_SECRETS

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
MARKER = 777001  # test value
OTHER = 777002  # test value
TABLE = "travelpayouts_links_request_log"
PAUSE_TABLE = "travelpayouts_links_pause"
SELECT_PAUSE = "SELECT paused_until FROM travelpayouts_links_pause WHERE marker = :marker"
UPSERT_PAUSE = (
    "INSERT INTO travelpayouts_links_pause (marker, paused_until) VALUES (:marker, :until) "
    "ON CONFLICT (marker) DO UPDATE SET paused_until = "
    "GREATEST(travelpayouts_links_pause.paused_until, EXCLUDED.paused_until) "
    "RETURNING paused_until"
)


# --- an in-memory stand-in for PostgreSQL ------------------------------------------------


class FakeLinksPostgres:
    """Shared state of "the database": journal of (marker, time), clock, advisory locks."""

    def __init__(self) -> None:
        self.now = NOW
        self.journal: list[tuple[int, datetime]] = []
        self.pauses: dict[int, datetime] = {}  # table travelpayouts_links_pause
        self.locks: dict[tuple[int, int], threading.Lock] = {}
        self.locks_taken: list[tuple[int, int]] = []
        self.statements: list[str] = []
        self.fail: Exception | None = None  # at sessionmaker() (connection refused)
        self.fail_at: tuple[str, Exception] | None = None  # at a statement prefix
        self.fail_commit: Exception | None = None  # outcome unknown
        # Stop a transaction at a statement prefix: (prefix, reached, release).
        self.hold_at: tuple[str, threading.Event, threading.Event] | None = None
        self.inside_lock: dict[int, int] = {}
        self.max_inside_lock = 0
        self._guard = threading.Lock()

    def sessionmaker(self) -> FakeSession:
        if self.fail is not None:
            raise self.fail
        return FakeSession(self)

    def lock(self, key: tuple[int, int]) -> threading.Lock:
        with self._guard:
            return self.locks.setdefault(key, threading.Lock())

    def rows(self, marker: int | None = None) -> int:
        return sum(1 for m, _ in self.journal if marker is None or m == marker)


class _Result:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar_one(self) -> Any:
        assert self.value is not None
        return self.value

    def scalar_one_or_none(self) -> Any:
        return self.value

    def scalars(self) -> list[Any]:
        return list(self.value)


class FakeSession:
    def __init__(self, db: FakeLinksPostgres) -> None:
        self.db = db
        self.held: tuple[int, int] | None = None
        self.journal: list[tuple[int, datetime]] = []
        self.pauses: dict[int, datetime] = {}
        self.statements_in_transaction = 0
        self.isolation: str | None = None  # None: the server default (unknown)

    def __enter__(self) -> FakeSession:
        return self

    def __exit__(self, *_: object) -> None:
        self._release()

    @contextmanager
    def begin(self) -> Iterator[None]:
        self.journal = list(self.db.journal)
        self.pauses = dict(self.db.pauses)
        self.statements_in_transaction = 0
        self.isolation = None
        try:
            yield
            if self.db.fail_commit is not None:
                raise self.db.fail_commit
        except BaseException:
            self._release()  # rollback: nothing is applied
            raise
        self._commit()
        self._release()

    def _commit(self) -> None:
        """Only the rows of the locked marker: another marker's transaction may have
        committed meanwhile under its own lock, and PostgreSQL never undoes its rows."""
        if self.held is None:  # nothing is written without the lock (see execute)
            return
        key = self.held[1]
        with self.db._guard:
            others = [row for row in self.db.journal if marker_lock_key(row[0]) != key]
            own = [row for row in self.journal if marker_lock_key(row[0]) == key]
            self.db.journal = others + own
            self.db.pauses = {
                **{m: t for m, t in self.db.pauses.items() if marker_lock_key(m) != key},
                **{m: t for m, t in self.pauses.items() if marker_lock_key(m) == key},
            }

    def _release(self) -> None:
        if self.held is not None:
            with self.db._guard:
                self.db.inside_lock[self.held[1]] -= 1
            self.db.locks[self.held].release()
            self.held = None

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _Result:
        sql = " ".join(str(statement).split())
        params = params or {}
        self.db.statements.append(sql)
        if self.db.hold_at is not None and sql.startswith(self.db.hold_at[0]):
            self.db.hold_at[1].set()
            assert self.db.hold_at[2].wait(10), "the test never released the transaction"
        if self.db.fail_at is not None and sql.startswith(self.db.fail_at[0]):
            raise self.db.fail_at[1]
        first = self.statements_in_transaction == 0
        self.statements_in_transaction += 1
        if sql.startswith("SET TRANSACTION ISOLATION LEVEL"):
            if not first:  # PostgreSQL: "must be called before any query"
                raise _database_error("SET TRANSACTION ISOLATION LEVEL must be called first")
            self.isolation = sql.removeprefix("SET TRANSACTION ISOLATION LEVEL ")
            return _Result(None)
        if sql.startswith("SET LOCAL"):
            assert self.held is None, "timeouts must be set before the lock"
            return _Result(None)
        if sql == "SELECT pg_advisory_xact_lock(CAST(:space AS integer), CAST(:key AS integer))":
            assert self.isolation == "READ COMMITTED", "isolation not fixed before the lock"
            key = (params["space"], params["key"])
            for value in key:  # PostgreSQL would reject a value outside int4
                assert -(2**31) <= value <= INT4_MAX
            self.db.lock(key).acquire()
            self.held = key
            # READ COMMITTED: later statements see what was committed before the lock was
            # granted, not a snapshot from begin() (the snapshot let a thread
            # that began before another's commit count a stale journal - a flaky overshoot).
            self.journal = list(self.db.journal)
            self.pauses = dict(self.db.pauses)
            self.db.locks_taken.append(key)
            with self.db._guard:
                count = self.db.inside_lock.get(key[1], 0) + 1
                self.db.inside_lock[key[1]] = count
                self.db.max_inside_lock = max(self.db.max_inside_lock, count)
            return _Result(None)
        assert self.held is not None, f"statement before the advisory lock: {sql}"
        if sql == "SELECT clock_timestamp()":
            return _Result(self.db.now)
        if sql == SELECT_PAUSE:
            return _Result(self.pauses.get(params["marker"]))
        if sql == UPSERT_PAUSE:
            marker, until = params["marker"], params["until"]
            assert until.tzinfo is not None
            # Re-read the committed value: under the marker lock it is the latest one.
            current = self.db.pauses.get(marker)
            self.pauses[marker] = until if current is None else max(current, until)
            return _Result(self.pauses[marker])
        if sql == (
            "DELETE FROM travelpayouts_links_request_log "
            "WHERE marker = :marker AND requested_at <= :cutoff"
        ):
            self.journal = [
                (m, t)
                for m, t in self.journal
                if not (m == params["marker"] and t <= params["cutoff"])
            ]
            return _Result(None)
        if sql == (
            "SELECT requested_at FROM travelpayouts_links_request_log "
            "WHERE marker = :marker AND requested_at > :since ORDER BY requested_at"
        ):
            return _Result(
                sorted(t for m, t in self.journal if m == params["marker"] and t > params["since"])
            )
        if sql == (
            "INSERT INTO travelpayouts_links_request_log (marker, requested_at) "
            "VALUES (:marker, :now)"
        ):
            self.journal.append((params["marker"], params["now"]))
            return _Result(None)
        raise AssertionError(f"unexpected statement: {sql}")


def make_budget(db: FakeLinksPostgres, per_minute: int = MINUTE_LIMIT) -> PostgresLinksBudget:
    return PostgresLinksBudget(db, per_minute=per_minute)  # type: ignore[arg-type]


def acquire(budget: PostgresLinksBudget, marker: int = MARKER) -> str | None:
    """``None`` if allowed, else the refusal reason."""
    try:
        asyncio.run(budget.acquire(marker))
    except (ProviderRateLimited, ProviderUnavailable) as exc:
        return exc.reason
    return None


def backdate(db: FakeLinksPostgres, marker: int, count: int, age: timedelta) -> None:
    db.journal.extend((marker, db.now - age) for _ in range(count))


def _database_error(message: str = "down") -> OperationalError:
    return OperationalError(
        f"SELECT 1 -- postgresql://user:{FAKE_DB_PASSWORD}@db/x", {}, Exception(message)
    )


# --- limit -------------------------------------------------------------------------------


def test_the_default_limit_is_80_a_20_percent_reserve() -> None:
    """Project decision: 80 POSTs per 60 s per marker under the provider's
    100; the default of the budget and of the decision."""
    assert MINUTE_LIMIT == 80 == REQUESTS_PER_MINUTE_PER_MARKER * 8 // 10
    assert PostgresLinksBudget(FakeLinksPostgres())._per_minute == 80  # type: ignore[arg-type]


def test_80_requests_pass_and_the_81st_is_refused_without_a_row() -> None:
    db = FakeLinksPostgres()
    budget = PostgresLinksBudget(db)  # type: ignore[arg-type]  # the default limit
    assert [acquire(budget) for _ in range(80)] == [None] * 80
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(budget.acquire(MARKER))
    assert (caught.value.provider, caught.value.reason) == ("travelpayouts_links", EXHAUSTED)
    assert caught.value.retry_after == 60
    assert db.rows() == 80  # the refused request was not recorded
    assert sum(s.startswith(f"INSERT INTO {TABLE}") for s in db.statements) == 80


def test_markers_are_counted_independently() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db, per_minute=3)
    assert [acquire(budget, MARKER) for _ in range(4)] == [None, None, None, EXHAUSTED]
    assert [acquire(budget, OTHER) for _ in range(4)] == [None, None, None, EXHAUSTED]
    assert db.rows(MARKER) == 3 and db.rows(OTHER) == 3


def test_one_marker_cleanup_never_removes_another_markers_window() -> None:
    db = FakeLinksPostgres()
    backdate(db, OTHER, 2, timedelta(seconds=30))
    backdate(db, MARKER, 2, timedelta(seconds=61))
    assert acquire(make_budget(db), MARKER) is None
    assert db.rows(OTHER) == 2 and db.rows(MARKER) == 1


def test_old_rows_of_this_marker_are_deleted() -> None:
    db = FakeLinksPostgres()
    backdate(db, MARKER, 5, timedelta(seconds=61))  # outside the window
    backdate(db, MARKER, 3, timedelta(days=2))  # long idle
    assert acquire(make_budget(db)) is None
    assert db.journal == [(MARKER, NOW)]


def test_cleanup_never_touches_another_markers_rows_however_old() -> None:
    """No cross-marker cleanup; each marker cleans its own rows."""
    db = FakeLinksPostgres()
    old = [(OTHER, NOW - timedelta(days=3)), (OTHER, NOW - timedelta(hours=2))]
    db.journal.extend(old)
    backdate(db, MARKER, 2, timedelta(hours=2))
    assert acquire(make_budget(db), MARKER) is None
    assert sorted(db.journal) == sorted([*old, (MARKER, NOW)])
    assert acquire(make_budget(db), OTHER) is None  # OTHER cleans its own rows
    assert sorted(db.journal) == sorted([(MARKER, NOW), (OTHER, NOW)])


def test_every_row_statement_is_limited_to_the_locked_marker() -> None:
    """Rows are touched only under the marker's own lock, so two markers never wait for
    each other's row locks (no deadlock between markers)."""
    db = FakeLinksPostgres()
    acquire(make_budget(db), MARKER)
    acquire(make_budget(db), OTHER)
    row_statements = [
        s for s in db.statements if s.startswith(("DELETE", "SELECT requested_at", "UPDATE"))
    ]
    assert row_statements and all("WHERE marker = :marker" in s for s in row_statements)
    inserts = [s for s in db.statements if s.startswith("INSERT")]
    assert inserts and all("VALUES (:marker, :now)" in s for s in inserts)


def test_cleanup_per_marker_keeps_each_window_independent() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db, per_minute=2)
    backdate(db, MARKER, 2, timedelta(seconds=30))
    backdate(db, OTHER, 2, timedelta(seconds=61))
    assert acquire(budget, OTHER) is None  # its old rows left; MARKER's untouched
    assert acquire(budget, MARKER) == EXHAUSTED
    assert db.rows(MARKER) == 2 and db.rows(OTHER) == 1


def test_window_boundary_exactly_60_seconds_is_outside_everywhere() -> None:
    """A row exactly 60 s old is deleted (``<= now - 60 s``), not counted
    (``> now - 60 s``), and not counted by ``links_decision`` either: one boundary."""
    db = FakeLinksPostgres()
    budget = make_budget(db, per_minute=2)
    backdate(db, MARKER, 2, timedelta(seconds=60))
    assert acquire(budget) is None
    assert db.journal == [(MARKER, NOW)]


def test_window_boundary_just_inside_60_seconds_still_counts() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db, per_minute=2)
    backdate(db, MARKER, 2, timedelta(seconds=59, microseconds=999_999))
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(budget.acquire(MARKER))
    assert caught.value.retry_after == 1  # leaves the window in 1 µs → at least 1 s
    assert db.rows() == 2


def test_sliding_window_frees_slots_as_requests_age() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db, per_minute=2)
    acquire(budget)
    db.now = NOW + timedelta(seconds=20)
    acquire(budget)
    db.now = NOW + timedelta(seconds=30)
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(budget.acquire(MARKER))
    assert caught.value.retry_after == 30  # the request of NOW leaves at NOW + 60
    db.now = NOW + timedelta(seconds=60)
    assert acquire(budget) is None
    assert acquire(budget) == EXHAUSTED


# --- transaction shape -------------------------------------------------------------------


def test_isolation_then_timeouts_then_lock_then_database_clock() -> None:
    db = FakeLinksPostgres()
    acquire(make_budget(db))
    assert db.statements[:5] == [
        "SET TRANSACTION ISOLATION LEVEL READ COMMITTED",
        f"SET LOCAL lock_timeout = {LOCK_TIMEOUT_MS}",
        f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}",
        "SELECT pg_advisory_xact_lock(CAST(:space AS integer), CAST(:key AS integer))",
        "SELECT clock_timestamp()",
    ]
    assert db.statements[5] == SELECT_PAUSE  # the pause is read first, under the lock
    assert LOCK_TIMEOUT_MS == STATEMENT_TIMEOUT_MS == 5_000
    assert db.locks_taken == [(LINKS_LOCK_SPACE, MARKER)]
    assert db.journal == [(MARKER, NOW)]  # the database clock, not the process clock


def test_every_transaction_starts_with_read_committed() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db, per_minute=2)
    for marker in (MARKER, MARKER, MARKER, OTHER):
        acquire(budget, marker)
    starts = [i for i, s in enumerate(db.statements) if s.startswith("SET TRANSACTION")]
    assert len(starts) == 4
    for i in starts:
        assert db.statements[i] == "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"
        assert db.statements[i + 3].startswith("SELECT pg_advisory_xact_lock")


def test_isolation_set_after_a_query_fails_closed(caplog: pytest.LogCaptureFixture) -> None:
    """If a query ever ran first in the transaction (a snapshot may exist), PostgreSQL
    refuses SET TRANSACTION; the budget then refuses too and records nothing."""
    db = FakeLinksPostgres()
    original = FakeSession.begin

    @contextmanager
    def begin_after_a_query(self: FakeSession) -> Iterator[None]:
        with original(self):
            self.statements_in_transaction = 1  # as if "SELECT 1" had run in it
            yield

    FakeSession.begin = begin_after_a_query  # type: ignore[method-assign]
    try:
        _unavailable(db, caplog)
    finally:
        FakeSession.begin = original  # type: ignore[method-assign]
    assert db.journal == [] and db.locks_taken == []


def test_the_isolation_is_set_only_by_this_transaction() -> None:
    """Nothing global: no SET SESSION, ALTER or engine option in the budget's code."""
    from app.modules.flights import links_budget

    with open(links_budget.__file__, encoding="utf-8") as handle:
        source = handle.read()
    for forbidden in ("SET SESSION", "ALTER ROLE", "ALTER DATABASE", "ALTER SYSTEM"):
        assert forbidden not in source
    assert "isolation_level=" not in source and "execution_options" not in source
    # doc + acquire + pause
    assert source.count("SET TRANSACTION ISOLATION LEVEL READ COMMITTED") == 3


def test_lock_key_space_is_its_own() -> None:
    """Two-int4 advisory keys never meet one-bigint keys (OJP, Data API) in PostgreSQL;
    the space itself is "tplk" in ASCII and fits int4."""
    assert LINKS_LOCK_SPACE.to_bytes(4, "big") == b"tplk"
    assert 0 < LINKS_LOCK_SPACE <= INT4_MAX
    assert LINKS_LOCK_SPACE not in (TRAVELPAYOUTS_BUDGET_LOCK_ID, OJP_BUDGET_LOCK_ID)


@pytest.mark.parametrize(
    ("marker", "key"),
    [(1, 1), (MARKER, MARKER), (INT4_MAX - 1, INT4_MAX - 1), (INT4_MAX, 0), (2**63 - 1, 1)],
)
def test_marker_lock_key_always_fits_int4(marker: int, key: int) -> None:
    assert marker_lock_key(marker) == key and 0 <= key < INT4_MAX


def test_markers_sharing_a_lock_key_still_count_separately() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db, per_minute=1)
    colliding = MARKER + INT4_MAX
    assert marker_lock_key(colliding) == marker_lock_key(MARKER)
    assert [acquire(budget, MARKER), acquire(budget, colliding)] == [None, None]
    assert acquire(budget, MARKER) == EXHAUSTED and db.rows() == 2


@pytest.mark.parametrize("marker", [0, -1, 2**63, "777001", 777001.0, True])
def test_an_invalid_marker_is_refused_before_the_database(marker: Any) -> None:
    db = FakeLinksPostgres()
    with pytest.raises(ValueError, match="marker"):
        asyncio.run(make_budget(db).acquire(marker))
    assert db.statements == []


@pytest.mark.parametrize("per_minute", [0, 81, 100, 101, "80", 80.0, True])
def test_the_limit_is_bounded_by_the_provider_limit(per_minute: Any) -> None:
    with pytest.raises(ValueError):
        PostgresLinksBudget(FakeLinksPostgres(), per_minute=per_minute)  # type: ignore[arg-type]


def test_repr_hides_the_database() -> None:
    assert repr(make_budget(FakeLinksPostgres())) == "PostgresLinksBudget()"


# --- concurrency -------------------------------------------------------------------------


def test_parallel_attempts_never_overshoot_the_limit() -> None:
    """120 threads over 6 budget objects ("processes") sharing one database: exactly the
    limit passes; the marker lock serialises every transaction of that marker."""
    db = FakeLinksPostgres()
    budgets = [make_budget(db, per_minute=40) for _ in range(6)]
    results: list[str | None] = []
    guard = threading.Lock()
    start = threading.Barrier(120)

    def worker(index: int) -> None:
        start.wait()
        outcome = acquire(budgets[index % len(budgets)])
        with guard:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(120)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(None) == 40 and results.count(EXHAUSTED) == 80
    assert db.rows() == 40 and db.max_inside_lock == 1


def test_the_fake_keeps_rows_another_marker_committed_meanwhile() -> None:
    """Two markers inside their own locks at once: the later commit must not undo the
    earlier one, as in PostgreSQL. Fixed order, no threads."""
    db = FakeLinksPostgres()
    insert = (
        "INSERT INTO travelpayouts_links_request_log (marker, requested_at) VALUES (:marker, :now)"
    )
    until = NOW + timedelta(seconds=60)

    def write(session: FakeSession, marker: int) -> None:
        session.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        session.execute(
            "SELECT pg_advisory_xact_lock(CAST(:space AS integer), CAST(:key AS integer))",
            {"space": LINKS_LOCK_SPACE, "key": marker_lock_key(marker)},
        )
        session.execute(insert, {"marker": marker, "now": NOW})
        session.execute(UPSERT_PAUSE, {"marker": marker, "until": until})

    with db.sessionmaker() as first, db.sessionmaker() as second, second.begin():
        with first.begin():
            write(first, MARKER)
            write(second, OTHER)
    assert sorted(db.journal) == [(MARKER, NOW), (OTHER, NOW)]
    assert db.pauses == {MARKER: until, OTHER: until}


def test_parallel_markers_do_not_block_each_others_count() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db, per_minute=5)
    results: dict[int, list[str | None]] = {MARKER: [], OTHER: []}
    guard = threading.Lock()

    def worker(marker: int) -> None:
        outcome = acquire(budget, marker)
        with guard:
            results[marker].append(outcome)

    threads = [threading.Thread(target=worker, args=(m,)) for m in (MARKER, OTHER) * 10]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results[MARKER].count(None) == 5 and results[OTHER].count(None) == 5
    assert db.rows(MARKER) == 5 and db.rows(OTHER) == 5


# --- fail closed and rollback -------------------------------------------------------------


def _unavailable(db: FakeLinksPostgres, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING), pytest.raises(ProviderUnavailable) as caught:
        asyncio.run(make_budget(db).acquire(MARKER))
    assert (caught.value.provider, caught.value.reason) == ("travelpayouts_links", UNAVAILABLE)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert FAKE_DB_PASSWORD not in caplog.text and "SELECT" not in caplog.text
    assert str(MARKER) not in caplog.text


def test_database_unavailable_fails_closed(caplog: pytest.LogCaptureFixture) -> None:
    db = FakeLinksPostgres()
    db.fail = _database_error()
    _unavailable(db, caplog)
    assert "OperationalError" in caplog.text and db.journal == []


def test_lock_timeout_fails_closed(caplog: pytest.LogCaptureFixture) -> None:
    """``lock_timeout`` ends the wait with an error (psycopg ``LockNotAvailable``, an
    ``OperationalError`` in SQLAlchemy): nothing is recorded, the budget refuses."""
    db = FakeLinksPostgres()
    db.fail_at = ("SELECT pg_advisory_xact_lock", _database_error("lock timeout"))
    _unavailable(db, caplog)
    assert db.journal == []


@pytest.mark.parametrize(
    "statement", ["SELECT clock_timestamp", "SELECT paused_until", "DELETE", "SELECT requested_at"]
)
def test_statement_timeout_fails_closed(statement: str, caplog: pytest.LogCaptureFixture) -> None:
    """``statement_timeout`` cancels a statement (psycopg ``QueryCanceled``)."""
    db = FakeLinksPostgres()
    backdate(db, MARKER, 1, timedelta(seconds=10))
    before = list(db.journal)
    db.fail_at = (statement, _database_error("canceling statement due to statement timeout"))
    _unavailable(db, caplog)
    assert db.journal == before and not any(lock.locked() for lock in db.locks.values())


def test_a_failing_insert_rolls_back_the_cleanup_and_releases_the_lock(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = FakeLinksPostgres()
    backdate(db, MARKER, 3, timedelta(seconds=61))  # would be deleted by this transaction
    before = list(db.journal)
    db.fail_at = (f"INSERT INTO {TABLE}", _database_error())
    _unavailable(db, caplog)
    assert db.journal == before  # the DELETE was rolled back with the transaction
    assert not any(lock.locked() for lock in db.locks.values())
    db.fail_at = None
    assert acquire(make_budget(db)) is None and db.rows(MARKER) == 1


def test_an_unknown_commit_outcome_fails_closed(caplog: pytest.LogCaptureFixture) -> None:
    db = FakeLinksPostgres()
    db.fail_commit = _database_error("connection lost during commit")
    _unavailable(db, caplog)
    assert not any(lock.locked() for lock in db.locks.values())


@pytest.mark.parametrize("error", [RuntimeError("x"), TimeoutError(), ValueError("x")])
def test_any_unexpected_error_fails_closed(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    db = FakeLinksPostgres()
    db.fail_at = ("SELECT clock_timestamp", error)
    _unavailable(db, caplog)
    assert type(error).__name__ in caplog.text


# --- separation from the Data API budget --------------------------------------------------


def test_only_the_links_table_and_lock_are_used() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db)
    acquire(budget)
    acquire(budget, OTHER)
    tables = {"travelpayouts_request_log", "travelpayouts_pause", "ojp_request_log", "users"}
    for statement in db.statements:
        words = set(statement.replace("(", " ").split())
        assert not words & tables, statement
    assert {space for space, _ in db.locks_taken} == {LINKS_LOCK_SPACE}


def test_the_data_api_budget_never_touches_the_links_table() -> None:
    from app.modules.flights import budget as data_api_budget

    source = data_api_budget.__file__
    with open(source, encoding="utf-8") as handle:
        assert TABLE not in handle.read()


# --- with PartnerLinksService: no slot, no POST -------------------------------------------


SOURCE_HOST = "www.aviasales.com"  # test value only; not an approved host
PARTNER_HOST = "partner.example"  # test value only


def _service(db: FakeLinksPostgres, posts: list[int], per_minute: int = MINUTE_LIMIT) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        links = json.loads(request.content)["links"]
        posts.append(len(links))
        answer = [
            {"url": item["url"], "code": "success", "partner_url": f"https://{PARTNER_HOST}/x"}
            for item in links
        ]
        return httpx.Response(200, json={"result": {"links": answer}, "code": "success"})

    hosts = {"source_hosts": frozenset({SOURCE_HOST}), "partner_hosts": frozenset({PARTNER_HOST})}
    client = PartnerLinksClient(
        SecretStr(FAKE_SECRETS["travelpayouts_api_token"]),
        trs=4242,
        marker=str(MARKER),
        transport=httpx.MockTransport(handler),
        **hosts,
    )
    return PartnerLinksService(client, make_budget(db, per_minute), PartnerLinkCache(**hosts))


def _url(n: int) -> str:
    return f"https://{SOURCE_HOST}/search/ZRH{n + 1:02d}01PAR1"


def test_service_spends_one_slot_per_post_and_none_for_cache_hits() -> None:
    db, posts = FakeLinksPostgres(), []
    service = _service(db, posts)

    async def main() -> None:
        await service.get_links([_url(n) for n in range(10)], sub_id="telegram_miniapp")
        await service.get_links([_url(n) for n in range(10)], sub_id="telegram_miniapp")
        with pytest.raises(PartnerLinkError, match="too_many_links"):
            await service.get_links([_url(n) for n in range(11)], sub_id="telegram_miniapp")
        await service.get_links([_url(n) for n in range(11)][-1:], sub_id="telegram_miniapp")

    asyncio.run(main())
    assert posts == [10, 1] and db.rows(MARKER) == 2


def test_service_sends_nothing_when_the_budget_is_exhausted() -> None:
    db, posts = FakeLinksPostgres(), []
    service = _service(db, posts, per_minute=1)

    async def main() -> None:
        await service.get_links([_url(0)], sub_id="telegram_miniapp")
        with pytest.raises(ProviderRateLimited):
            await service.get_links([_url(1)], sub_id="telegram_miniapp")

    asyncio.run(main())
    assert posts == [1] and db.rows() == 1


def test_service_sends_nothing_when_the_database_is_unavailable() -> None:
    db, posts = FakeLinksPostgres(), []
    db.fail = _database_error()
    service = _service(db, posts)
    with pytest.raises(ProviderUnavailable) as caught:
        asyncio.run(service.get_links([_url(0)], sub_id="telegram_miniapp"))
    assert caught.value.reason == UNAVAILABLE and posts == []


@pytest.mark.parametrize("operation", ["acquire", "pause"])
def test_a_database_error_is_not_kept_in_the_exception_chain(operation: str) -> None:
    """The database error (SQL, URL with password, parameters) is dropped
    entirely — no ``__cause__`` and no ``__context__``, not only hidden from tracebacks."""
    db = FakeLinksPostgres()
    db.fail = _database_error()
    budget = PostgresLinksBudget(db)  # type: ignore[arg-type]
    with pytest.raises(ProviderUnavailable) as caught:
        if operation == "acquire":
            asyncio.run(budget.acquire(MARKER))
        else:
            asyncio.run(budget.pause(MARKER, 30))
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert FAKE_DB_PASSWORD not in repr(vars(caught.value))


def test_the_service_keeps_no_chained_budget_error() -> None:
    db, posts = FakeLinksPostgres(), []
    db.fail = _database_error()
    with pytest.raises(ProviderUnavailable) as caught:
        asyncio.run(_service(db, posts).get_links([_url(0)], sub_id="telegram_miniapp"))
    assert caught.value.__cause__ is None and caught.value.__context__ is None


# --- the shared pause after a 429 -----------------------------------------------


def pause(budget: PostgresLinksBudget, retry_after: Any, marker: int = MARKER) -> int:
    return asyncio.run(budget.pause(marker, retry_after))


def refusal(budget: PostgresLinksBudget, marker: int = MARKER) -> ProviderRateLimited:
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(budget.acquire(marker))
    return caught.value


def test_a_pause_blocks_without_a_row_or_a_cleanup() -> None:
    db = FakeLinksPostgres()
    backdate(db, MARKER, 2, timedelta(seconds=61))  # would be deleted by a normal acquire
    budget = make_budget(db)
    assert pause(budget, 120) == 120
    db.statements.clear()
    refused = refusal(budget)
    assert (refused.provider, refused.reason, refused.retry_after) == (
        "travelpayouts_links",
        PAUSED,
        120,
    )
    assert db.rows(MARKER) == 2  # nothing inserted, nothing deleted
    assert not any(s.startswith(("DELETE", "INSERT", "SELECT requested_at")) for s in db.statements)
    assert db.pauses == {MARKER: NOW + timedelta(seconds=120)}


def test_a_pause_is_seen_by_every_other_budget_instance() -> None:
    db = FakeLinksPostgres()
    pause(make_budget(db), 90)
    others = [make_budget(db) for _ in range(3)]
    assert [acquire(other) for other in others] == [PAUSED] * 3
    assert db.rows() == 0


def test_a_pause_ends_exactly_at_its_end_on_the_database_clock() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db)
    pause(budget, 30)
    db.now = NOW + timedelta(seconds=29, microseconds=999_999)
    assert refusal(budget).retry_after == 1  # 1 µs left → at least 1 s
    db.now = NOW + timedelta(seconds=30)
    assert acquire(budget) is None and db.rows(MARKER) == 1
    assert db.pauses == {MARKER: NOW + timedelta(seconds=30)}  # expired, kept, ignored


def test_after_a_pause_the_normal_limit_applies_again() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db, per_minute=2)
    pause(budget, 10)
    db.now = NOW + timedelta(seconds=10)
    assert [acquire(budget) for _ in range(3)] == [None, None, EXHAUSTED]


def test_a_new_429_extends_a_shorter_pause() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db)
    assert pause(budget, 30) == 30
    db.now = NOW + timedelta(seconds=10)
    assert pause(budget, 300) == 300
    assert db.pauses[MARKER] == NOW + timedelta(seconds=310)


def test_a_shorter_pause_never_shortens_a_longer_one() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db)
    assert pause(budget, 600) == 600
    db.now = NOW + timedelta(seconds=100)
    assert pause(budget, 5) == 500  # the time left of the longer pause
    assert pause(budget, None) == 500
    assert db.pauses[MARKER] == NOW + timedelta(seconds=600)


def test_a_missing_retry_after_gives_60_seconds() -> None:
    db = FakeLinksPostgres()
    assert pause(make_budget(db), None) == DEFAULT_PAUSE == 60
    assert db.pauses[MARKER] == NOW + timedelta(seconds=60)


@pytest.mark.parametrize(
    "hint",
    [
        0,
        -5,
        True,
        False,
        1.5,
        "120",
        b"120",
        object(),
        datetime(2026, 12, 18, 13, 0),  # noqa: DTZ001 - naive on purpose
        NOW,  # not in the future
        NOW - timedelta(days=1),
    ],
)
def test_an_unusable_retry_after_gives_the_safe_60_seconds(hint: Any) -> None:
    db = FakeLinksPostgres()
    assert pause(make_budget(db), hint) == 60
    assert db.pauses[MARKER] == NOW + timedelta(seconds=60)


@pytest.mark.parametrize(
    ("hint", "seconds"),
    [
        (1, 1),
        (120, 120),
        (900, 900),
        (901, 900),
        (86_400, 900),
        (NOW + timedelta(milliseconds=1), 1),
        (NOW + timedelta(seconds=45), 45),
        (NOW + timedelta(days=30), 900),
    ],
)
def test_a_retry_after_is_used_rounded_up_and_capped_at_15_minutes(hint: Any, seconds: int) -> None:
    db = FakeLinksPostgres()
    assert pause(make_budget(db), hint) == seconds
    assert MAX_PAUSE == 900
    assert db.pauses[MARKER] == NOW + timedelta(seconds=seconds)


def test_an_http_date_is_measured_against_the_database_clock() -> None:
    """The process clock is never read: the database clock is set far from real time."""
    db = FakeLinksPostgres()
    db.now = datetime(2031, 5, 5, 8, 0, tzinfo=UTC)
    assert pause(make_budget(db), db.now + timedelta(seconds=75)) == 75


def test_different_markers_never_block_each_other() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db)
    pause(budget, 300, MARKER)
    assert acquire(budget, OTHER) is None
    assert acquire(budget, MARKER) == PAUSED
    assert set(db.pauses) == {MARKER}


def test_markers_sharing_a_lock_key_still_have_separate_pauses() -> None:
    db = FakeLinksPostgres()
    budget = make_budget(db)
    colliding = MARKER + INT4_MAX
    pause(budget, 300, MARKER)
    assert acquire(budget, colliding) is None


def test_the_pause_transaction_takes_the_same_marker_lock_and_the_database_clock() -> None:
    db = FakeLinksPostgres()
    pause(make_budget(db), 60)
    assert db.statements == [
        "SET TRANSACTION ISOLATION LEVEL READ COMMITTED",
        f"SET LOCAL lock_timeout = {LOCK_TIMEOUT_MS}",
        f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}",
        "SELECT pg_advisory_xact_lock(CAST(:space AS integer), CAST(:key AS integer))",
        "SELECT clock_timestamp()",
        UPSERT_PAUSE,
    ]
    assert db.locks_taken == [(LINKS_LOCK_SPACE, marker_lock_key(MARKER))]


def test_no_statement_ever_deletes_or_lowers_a_pause() -> None:
    """No process can lift a pause another one recorded: the pause table is only read and
    upserted with GREATEST."""
    from app.modules.flights import links_budget

    with open(links_budget.__file__, encoding="utf-8") as handle:
        source = handle.read()
    assert "DELETE FROM travelpayouts_links_pause" not in source
    assert "UPDATE travelpayouts_links_pause" not in source
    assert source.count("INSERT INTO travelpayouts_links_pause") == 1
    assert "GREATEST(travelpayouts_links_pause.paused_until, EXCLUDED.paused_until)" in source


@pytest.mark.parametrize("marker", [0, -1, 2**63, "777001", True])
def test_an_invalid_marker_is_refused_before_the_pause_is_written(marker: Any) -> None:
    db = FakeLinksPostgres()
    with pytest.raises(ValueError, match="marker"):
        pause(make_budget(db), 60, marker)
    assert db.statements == [] and db.pauses == {}


# --- the pause: concurrency ---------------------------------------------------------------


def test_parallel_429s_keep_the_longest_pause() -> None:
    """40 threads over 5 budget objects record pauses of 10..400 s at once: the end is the
    latest, whatever order the lock gives them; never two inside the lock."""
    db = FakeLinksPostgres()
    budgets = [make_budget(db) for _ in range(5)]
    answers: list[int] = []
    guard = threading.Lock()
    start = threading.Barrier(40)

    def worker(index: int) -> None:
        start.wait()
        left = pause(budgets[index % 5], 10 * (index + 1))
        with guard:
            answers.append(left)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(answers) == 40 and max(answers) == 400
    assert db.pauses == {MARKER: NOW + timedelta(seconds=400)}
    assert db.max_inside_lock == 1


def test_acquires_racing_a_pause_never_pass_after_it() -> None:
    """Acquires and one pause in parallel threads: every acquire ordered after the pause
    is refused; only those before it hold a slot (each recorded exactly once)."""
    db = FakeLinksPostgres()
    budgets = [make_budget(db) for _ in range(4)]
    order: list[str] = []
    guard = threading.Lock()
    start = threading.Barrier(31)

    def acquirer(index: int) -> None:
        start.wait()
        outcome = acquire(budgets[index % 4])
        with guard:
            order.append("slot" if outcome is None else str(outcome))

    def pauser() -> None:
        start.wait()
        pause(budgets[0], 300)
        with guard:
            order.append("pause")

    threads = [threading.Thread(target=acquirer, args=(i,)) for i in range(30)]
    threads.append(threading.Thread(target=pauser))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert set(order) <= {"slot", PAUSED, "pause"} and order.count("pause") == 1
    assert order.count("slot") == db.rows(MARKER) <= 30
    assert all(moment == NOW for _, moment in db.journal)
    assert acquire(budgets[1]) == PAUSED and db.max_inside_lock == 1


# --- the pause: fail closed ---------------------------------------------------------------


def _pause_unavailable(db: FakeLinksPostgres, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING), pytest.raises(ProviderUnavailable) as caught:
        pause(make_budget(db), 120)
    assert (caught.value.provider, caught.value.reason) == (
        "travelpayouts_links",
        PAUSE_UNAVAILABLE,
    )
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert FAKE_DB_PASSWORD not in caplog.text and "INSERT" not in caplog.text
    assert str(MARKER) not in caplog.text and db.pauses == {}
    assert not any(lock.locked() for lock in db.locks.values())


def test_a_pause_with_the_database_down_fails_closed(caplog: pytest.LogCaptureFixture) -> None:
    db = FakeLinksPostgres()
    db.fail = _database_error()
    _pause_unavailable(db, caplog)
    assert "OperationalError" in caplog.text


@pytest.mark.parametrize(
    "statement",
    ["SELECT pg_advisory_xact_lock", "SELECT clock_timestamp", "INSERT INTO travelpayouts_links"],
)
def test_a_pause_with_a_lock_or_statement_timeout_fails_closed(
    statement: str, caplog: pytest.LogCaptureFixture
) -> None:
    db = FakeLinksPostgres()
    db.fail_at = (statement, _database_error("canceling statement due to statement timeout"))
    _pause_unavailable(db, caplog)


def test_a_pause_with_an_unknown_commit_outcome_fails_closed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = FakeLinksPostgres()
    db.fail_commit = _database_error("connection lost during commit")
    _pause_unavailable(db, caplog)


def test_an_unreadable_pause_gives_no_slot(caplog: pytest.LogCaptureFixture) -> None:
    db = FakeLinksPostgres()
    db.fail_at = ("SELECT paused_until", _database_error())
    _unavailable(db, caplog)
    assert db.journal == []


def test_the_pause_table_is_not_the_data_api_pause() -> None:
    from app.modules.flights import budget as data_api_budget

    with open(data_api_budget.__file__, encoding="utf-8") as handle:
        data_api = handle.read()
    assert PAUSE_TABLE not in data_api
    db = FakeLinksPostgres()
    pause(make_budget(db), 60)
    for statement in db.statements:
        assert "travelpayouts_pause " not in statement and "travelpayouts_pause." not in statement


# --- the pause with PartnerLinksService: 429 → shared pause --------------------------------


def _limited_service(
    db: FakeLinksPostgres, posts: list[int], headers: dict[str, str]
) -> PartnerLinksService:
    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(len(json.loads(request.content)["links"]))
        return httpx.Response(429, json={"code": "rate_limited"}, headers=headers)

    hosts = {"source_hosts": frozenset({SOURCE_HOST}), "partner_hosts": frozenset({PARTNER_HOST})}
    client = PartnerLinksClient(
        SecretStr(FAKE_SECRETS["travelpayouts_api_token"]),
        trs=4242,
        marker=str(MARKER),
        transport=httpx.MockTransport(handler),
        **hosts,
    )
    return PartnerLinksService(client, make_budget(db), PartnerLinkCache(**hosts))


@pytest.mark.parametrize(
    ("headers", "seconds"),
    [
        ({"Retry-After": "120"}, 120),
        ({}, 60),
        ({"Retry-After": "soon"}, 60),
        ({"Retry-After": "0"}, 60),
        ({"Retry-After": "86400"}, 900),
        ({"Retry-After": "Fri, 18 Dec 2026 12:02:00 GMT"}, 120),  # the fake database clock
    ],
)
def test_a_429_records_the_shared_pause_and_blocks_the_next_post(
    headers: dict[str, str], seconds: int
) -> None:
    db, posts = FakeLinksPostgres(), []
    service = _limited_service(db, posts, headers)
    with pytest.raises(LinksRateLimited) as caught:
        asyncio.run(service.get_links([_url(0)], sub_id="telegram_miniapp"))
    assert caught.value.reason == "http_429" and caught.value.retry_after == seconds
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert db.pauses == {MARKER: NOW + timedelta(seconds=seconds)}
    assert posts == [1] and db.rows(MARKER) == 1  # one POST, one slot, no retry
    other = _service(db, posts)  # another process sharing the database
    with pytest.raises(ProviderRateLimited) as blocked:
        asyncio.run(other.get_links([_url(1)], sub_id="telegram_miniapp"))
    assert blocked.value.reason == PAUSED and posts == [1]


def test_a_call_of_fifteen_links_takes_no_slot_and_sends_nothing() -> None:
    """One call is one request at most, refused before the budget (a 429
    stopping a later request of one cache call: tests/test_flights_links_security.py)."""
    db, posts = FakeLinksPostgres(), []
    service = _limited_service(db, posts, {"Retry-After": "30"})
    with pytest.raises(PartnerLinkError, match="too_many_links"):
        asyncio.run(service.get_links([_url(n) for n in range(15)], sub_id="telegram_miniapp"))
    assert posts == [] and db.rows(MARKER) == 0 and db.pauses == {}


def test_a_429_is_not_cached_and_the_link_is_requested_after_the_pause() -> None:
    db, posts = FakeLinksPostgres(), []
    limited = _limited_service(db, posts, {"Retry-After": "30"})
    with pytest.raises(LinksRateLimited):
        asyncio.run(limited.get_links([_url(0)], sub_id="telegram_miniapp"))
    db.now = NOW + timedelta(seconds=30)
    ok_posts: list[int] = []
    (outcome,) = asyncio.run(_service(db, ok_posts).get_links([_url(0)], sub_id="telegram_miniapp"))
    assert isinstance(outcome, CreatedLink) and ok_posts == [1]


def test_a_429_whose_pause_cannot_be_recorded_fails_closed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    db, posts = FakeLinksPostgres(), []
    db.fail_at = ("INSERT INTO travelpayouts_links_pause", _database_error())
    service = _limited_service(db, posts, {"Retry-After": "120"})
    with pytest.raises(ProviderUnavailable) as caught:
        asyncio.run(service.get_links([_url(0)], sub_id="telegram_miniapp"))
    assert caught.value.reason == PAUSE_UNAVAILABLE
    assert isinstance(caught.value.__cause__, LinksRateLimited)  # the 429 stays visible
    assert caught.value.__cause__.retry_after is None  # no invented end of the limit
    assert posts == [1] and db.pauses == {} and db.rows(MARKER) == 1  # never retried
    token = FAKE_SECRETS["travelpayouts_api_token"]
    for secret in (token, FAKE_DB_PASSWORD, SOURCE_HOST, "telegram_miniapp", str(MARKER)):
        assert secret not in caplog.text
    assert "OperationalError" in caplog.text


def test_logs_of_a_429_carry_no_secret_url_sub_id_or_marker(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    db, posts = FakeLinksPostgres(), []
    service = _limited_service(db, posts, {"Retry-After": "45"})
    with pytest.raises(LinksRateLimited):
        asyncio.run(service.get_links([_url(0)], sub_id="telegram_miniapp"))
    with pytest.raises(ProviderRateLimited):
        asyncio.run(service.get_links([_url(1)], sub_id="telegram_miniapp"))
    token = FAKE_SECRETS["travelpayouts_api_token"]
    for secret in (token, SOURCE_HOST, "/search/", "telegram_miniapp", str(MARKER)):
        assert secret not in caplog.text, secret
    # Only the length of the shared pause and fixed reason codes are logged.
    assert "paused for 45 s after HTTP 429" in caplog.text and "links_paused" in caplog.text


def test_a_batch_with_failed_links_takes_one_slot() -> None:
    db, posts = FakeLinksPostgres(), []

    def handler(request: httpx.Request) -> httpx.Response:
        links = json.loads(request.content)["links"]
        posts.append(len(links))
        good = f"https://{PARTNER_HOST}/x"
        answer = [
            {"url": item["url"], "code": "failed" if i % 2 else "success", "partner_url": good}
            for i, item in enumerate(links)
        ]
        return httpx.Response(200, json={"result": {"links": answer}, "code": "success"})

    hosts = {"source_hosts": frozenset({SOURCE_HOST}), "partner_hosts": frozenset({PARTNER_HOST})}
    client = PartnerLinksClient(
        SecretStr(FAKE_SECRETS["travelpayouts_api_token"]),
        trs=4242,
        marker=str(MARKER),
        transport=httpx.MockTransport(handler),
        **hosts,
    )
    service = PartnerLinksService(client, make_budget(db), PartnerLinkCache(**hosts))
    urls = [_url(n) for n in range(10)]
    outcomes = asyncio.run(service.get_links(urls, sub_id="telegram_miniapp"))
    assert sum(isinstance(o, CreatedLink) for o in outcomes) == 5
    assert posts == [10] and db.rows(MARKER) == 1


# --- cancellation: no bypass, no reused slot -----------------------------------------------


def _hold(db: FakeLinksPostgres, prefix: str) -> tuple[threading.Event, threading.Event]:
    reached, release = threading.Event(), threading.Event()
    db.hold_at = (prefix, reached, release)
    return reached, release


async def _until(condition: Any, seconds: float = 10.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def test_a_cancelled_acquire_loses_its_slot_and_never_reuses_it() -> None:
    """The caller is cancelled while the budget transaction is in the worker thread. The
    caller ends at once (so whatever it would have sent is never sent); the thread is not
    stopped and finishes the transaction on its own: the slot is committed and lost (the
    safe side). The next acquire takes a new slot of its own."""
    db = FakeLinksPostgres()
    budget = make_budget(db, per_minute=2)
    reached, release = _hold(db, "SELECT pg_advisory_xact_lock")
    sent: list[int] = []

    async def caller() -> None:
        await budget.acquire(MARKER)
        sent.append(1)  # stands for the POST after the slot

    async def main() -> None:
        task = asyncio.create_task(caller())
        await _until(reached.is_set)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        await _until(lambda: db.rows(MARKER) == 1 and not db.inside_lock.get(MARKER))

    asyncio.run(main())
    assert sent == [] and db.rows(MARKER) == 1  # the lost slot, recorded once
    db.hold_at = None
    assert [acquire(budget), acquire(budget)] == [None, EXHAUSTED]  # never reused
    assert db.rows(MARKER) == 2


def test_cancelling_a_waiting_caller_never_sends_without_a_slot() -> None:
    """The cache's shared creation is shielded from a waiter's cancellation:
    it goes on, so a POST may still be sent — but only after its own slot."""
    db, posts = FakeLinksPostgres(), []
    service = _service(db, posts)
    reached, release = _hold(db, "SELECT pg_advisory_xact_lock")

    async def main() -> None:
        task = asyncio.create_task(service.get_links([_url(0)], sub_id="telegram_miniapp"))
        await _until(reached.is_set)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        await _until(lambda: service._cache.in_flight == 0)

    asyncio.run(main())
    assert len(posts) == db.rows(MARKER) <= 1  # every POST holds exactly one slot
    db.hold_at = None
    asyncio.run(service.get_links([_url(1)], sub_id="telegram_miniapp"))
    assert len(posts) == db.rows(MARKER)


def test_a_task_cancelled_while_recording_a_pause_still_records_it() -> None:
    db, posts = FakeLinksPostgres(), []
    service = _limited_service(db, posts, {"Retry-After": "200"})
    reached, release = _hold(db, "INSERT INTO travelpayouts_links_pause")

    async def main() -> None:
        task = asyncio.create_task(service.get_links([_url(0)], sub_id="telegram_miniapp"))
        await _until(reached.is_set)  # the 429 arrived; its pause is being written
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        await _until(lambda: MARKER in db.pauses)

    asyncio.run(main())
    assert db.pauses == {MARKER: NOW + timedelta(seconds=200)} and posts == [1]
    db.hold_at = None
    assert acquire(make_budget(db)) == PAUSED  # every process now waits


def test_an_unknown_commit_outcome_never_sends_and_never_retries() -> None:
    db, posts = FakeLinksPostgres(), []
    db.fail_commit = _database_error("connection lost during commit")
    service = _service(db, posts)
    for _ in range(3):
        with pytest.raises(ProviderUnavailable):
            asyncio.run(service.get_links([_url(0)], sub_id="telegram_miniapp"))
    assert posts == []
    lock = "SELECT pg_advisory_xact_lock(CAST(:space AS integer), CAST(:key AS integer))"
    assert db.statements.count(lock) == 3  # one transaction per call, never repeated
