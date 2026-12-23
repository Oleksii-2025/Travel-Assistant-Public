"""Shared Travelpayouts request budget without PostgreSQL.

The decisions (240 in any 60 s, the shared pause after a 429, ``Retry-After``) are pure
functions. ``PostgresTravelpayoutsBudget`` itself is exercised here over ``FakePostgres``:
an in-memory stand-in that executes exactly the statements the budget sends, with
``pg_advisory_xact_lock`` as a lock held until the transaction ends, a controllable
database clock and changes applied only on commit. That proves the transaction logic
(lock first, refuse without inserting, parallel callers, several users, restarts, the
database unavailable) without a server. What needs real PostgreSQL (the advisory lock
across connections and processes, the real clock, migration 0003) is in
``tests/integration/test_travelpayouts_budget_postgres.py`` (needs a disposable PostgreSQL).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from app.core.errors import ProviderRateLimited, ProviderUnavailable
from app.modules.flights.budget import (
    MAX_PAUSE,
    MINUTE_LIMIT,
    PROVIDER_MINUTE_LIMIT,
    TRAVELPAYOUTS_BUDGET_LOCK_ID,
    PostgresTravelpayoutsBudget,
    decision,
    minute_windows,
    pause_seconds,
)
from app.modules.trains.budget import OJP_BUDGET_LOCK_ID
from tests.fakes import FAKE_DB_PASSWORD

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
WINDOWS = minute_windows()


# --- pure decisions ---------------------------------------------------------------------


def test_project_limit_is_240_per_60_seconds() -> None:
    assert (PROVIDER_MINUTE_LIMIT, MINUTE_LIMIT) == (300, 240)
    assert MINUTE_LIMIT == PROVIDER_MINUTE_LIMIT * 80 // 100  # a 20 % reserve
    (minute,) = WINDOWS
    assert (minute.reason, minute.limit, minute.length) == (
        "budget_minute",
        240,
        timedelta(seconds=60),
    )


def test_lock_id_is_a_fixed_bigint_of_its_own() -> None:
    assert TRAVELPAYOUTS_BUDGET_LOCK_ID == 0x74705F6275646774
    assert 0 < TRAVELPAYOUTS_BUDGET_LOCK_ID < 2**63
    assert TRAVELPAYOUTS_BUDGET_LOCK_ID != OJP_BUDGET_LOCK_ID


def test_room_in_the_window() -> None:
    assert decision(NOW, None, WINDOWS, [None]) is None


@pytest.mark.parametrize(
    ("age", "retry_after"),
    [(timedelta(seconds=10), 50), (timedelta(seconds=59.2), 1), (timedelta(0), 60)],
)
def test_full_window_retry_after(age: timedelta, retry_after: int) -> None:
    assert decision(NOW, None, WINDOWS, [NOW - age]) == ("budget_minute", retry_after)


@pytest.mark.parametrize(
    ("left", "retry_after"), [(timedelta(seconds=30), 30), (timedelta(milliseconds=200), 1)]
)
def test_active_pause_refuses_first(left: timedelta, retry_after: int) -> None:
    assert decision(NOW, NOW + left, WINDOWS, [None]) == ("provider_paused", retry_after)
    # Even with a full window, the pause is the reason given.
    assert decision(NOW, NOW + left, WINDOWS, [NOW])[0] == "provider_paused"


@pytest.mark.parametrize("ended", [NOW, NOW - timedelta(seconds=1)])
def test_ended_pause_no_longer_refuses(ended: datetime) -> None:
    assert decision(NOW, ended, WINDOWS, [None]) is None


@pytest.mark.parametrize(
    ("hint", "seconds"),
    [
        (None, 60),
        (0, 1),
        (-5, 1),
        (1, 1),
        (17, 17),
        (59, 59),
        (60, 60),
        (61, 60),
        (86_400, 60),
        (10**30, 60),
        (True, 60),
        (1.5, 60),
        ("10", 60),
        (NOW + timedelta(seconds=25), 25),
        (NOW + timedelta(seconds=24.2), 25),  # rounded up: never too early
        (NOW + timedelta(seconds=1), 1),
        (NOW + timedelta(seconds=60), 60),
        (NOW + timedelta(hours=5), 60),
        (NOW, 1),
        (NOW - timedelta(days=3650), 1),  # an HTTP-date in the past
        (NOW.replace(tzinfo=None) + timedelta(seconds=25), 60),  # naive: unusable
    ],
)
def test_pause_after_429_is_bounded_to_one_minute(hint: Any, seconds: int) -> None:
    assert pause_seconds(hint, NOW) == seconds
    assert MAX_PAUSE == 60


@pytest.mark.parametrize(
    ("retry_after", "reset", "seconds"),
    [
        (5, 40, 40),  # X-Rate-Limit-Reset may lengthen the pause...
        (40, 5, 40),  # ...but never shorten it
        (None, 5, 60),  # alone it cannot go below the safe default
        (None, 600, 60),
        (NOW + timedelta(seconds=10), 30, 30),
        (5, 0, 5),
        (5, None, 5),
        (5, True, 5),
    ],
)
def test_rate_limit_reset_only_lengthens(retry_after: Any, reset: Any, seconds: int) -> None:
    assert pause_seconds(retry_after, NOW, reset) == seconds


def test_limit_must_be_positive() -> None:
    with pytest.raises(ValueError):
        minute_windows(0)


# --- an in-memory stand-in for PostgreSQL ------------------------------------------------


class FakePostgres:
    """Shared state of "the database": journal, pause row, clock, advisory lock."""

    def __init__(self) -> None:
        self.now = NOW
        self.journal: list[datetime] = []
        self.paused_until: datetime | None = None
        self.advisory = threading.Lock()
        self.locks_taken: list[int] = []
        self.statements: list[str] = []
        self.fail: Exception | None = None
        self.inside_lock = 0
        self.max_inside_lock = 0
        self._count = threading.Lock()

    def sessionmaker(self) -> FakeSession:
        if self.fail is not None:
            raise self.fail
        return FakeSession(self)


class _Result:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar_one(self) -> Any:
        assert self.value is not None
        return self.value

    def scalar_one_or_none(self) -> Any:
        return self.value


class FakeSession:
    def __init__(self, db: FakePostgres) -> None:
        self.db = db
        self.locked = False
        self.journal: list[datetime] = []
        self.paused_until: datetime | None = None

    def __enter__(self) -> FakeSession:
        return self

    def __exit__(self, *_: object) -> None:
        self._release()

    @contextmanager
    def begin(self) -> Iterator[None]:
        self.journal = list(self.db.journal)
        self.paused_until = self.db.paused_until
        try:
            yield
        except BaseException:
            self._release()  # rollback: nothing is applied
            raise
        self.db.journal = self.journal  # commit
        self.db.paused_until = self.paused_until
        self._release()

    def _release(self) -> None:
        if self.locked:
            self.locked = False
            with self.db._count:
                self.db.inside_lock -= 1
            self.db.advisory.release()

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _Result:
        sql = " ".join(str(statement).split())
        params = params or {}
        self.db.statements.append(sql)
        if sql.startswith("SET LOCAL"):
            return _Result(None)
        if sql == "SELECT pg_advisory_xact_lock(:key)":
            self.db.advisory.acquire()
            self.locked = True
            # READ COMMITTED: later statements see what was committed before the lock was
            # granted, not a snapshot from begin() (a stale journal made a flaky overshoot).
            self.journal = list(self.db.journal)
            self.paused_until = self.db.paused_until
            self.db.locks_taken.append(params["key"])
            with self.db._count:
                self.db.inside_lock += 1
                self.db.max_inside_lock = max(self.db.max_inside_lock, self.db.inside_lock)
            return _Result(None)
        # Every other statement must come after the lock (one transaction at a time).
        assert self.locked, f"statement before the advisory lock: {sql}"
        if sql == "SELECT clock_timestamp()":
            return _Result(self.db.now)
        if sql.startswith("SELECT paused_until FROM travelpayouts_pause"):
            return _Result(self.paused_until)
        if sql.startswith("DELETE FROM travelpayouts_request_log"):
            self.journal = [t for t in self.journal if t > params["cutoff"]]
            return _Result(None)
        if sql.startswith("SELECT count(*) FROM travelpayouts_request_log"):
            return _Result(sum(1 for t in self.journal if t > params["since"]))
        if sql.startswith("SELECT requested_at FROM travelpayouts_request_log"):
            inside = sorted(t for t in self.journal if t > params["since"])
            return _Result(inside[params["skip"]])
        if sql.startswith("INSERT INTO travelpayouts_request_log"):
            self.journal.append(params["now"])
            return _Result(None)
        if sql.startswith("INSERT INTO travelpayouts_pause"):
            assert "GREATEST" in sql and sql.endswith("RETURNING paused_until")
            until = params["until"]
            if self.paused_until is None or until > self.paused_until:
                self.paused_until = until
            return _Result(self.paused_until)
        raise AssertionError(f"unexpected statement: {sql}")


def make_budget(db: FakePostgres, per_minute: int = MINUTE_LIMIT) -> PostgresTravelpayoutsBudget:
    return PostgresTravelpayoutsBudget(db, per_minute=per_minute)  # type: ignore[arg-type]


def acquire(budget: PostgresTravelpayoutsBudget) -> str | None:
    """``None`` if allowed, else the refusal reason."""
    try:
        asyncio.run(budget.acquire())
    except ProviderRateLimited as exc:
        return exc.reason
    return None


# --- PostgresTravelpayoutsBudget over FakePostgres --------------------------------------


def test_240_requests_pass_and_the_241st_is_refused_without_a_row() -> None:
    db = FakePostgres()
    budget = make_budget(db)
    assert [acquire(budget) for _ in range(240)] == [None] * 240
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(budget.acquire())
    assert (caught.value.provider, caught.value.reason) == ("travelpayouts", "budget_minute")
    assert caught.value.retry_after == 60
    assert len(db.journal) == 240  # the refused request was not recorded


def test_the_window_frees_up_after_60_seconds() -> None:
    db = FakePostgres()
    budget = make_budget(db, per_minute=3)
    assert [acquire(budget) for _ in range(4)] == [None, None, None, "budget_minute"]
    db.now = NOW + timedelta(seconds=59)
    assert acquire(budget) == "budget_minute"
    db.now = NOW + timedelta(seconds=60)  # the first requests leave the window
    assert [acquire(budget) for _ in range(4)] == [None, None, None, "budget_minute"]
    assert len(db.journal) == 3  # rows older than the window were deleted


def test_sliding_window_retry_after_counts_from_the_oldest_request_inside() -> None:
    db = FakePostgres()
    budget = make_budget(db, per_minute=2)
    acquire(budget)
    db.now = NOW + timedelta(seconds=20)
    acquire(budget)
    db.now = NOW + timedelta(seconds=30)
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(budget.acquire())
    assert caught.value.retry_after == 30  # the request of NOW leaves at NOW + 60


def test_lock_is_taken_first_and_time_comes_from_the_database() -> None:
    db = FakePostgres()
    acquire(make_budget(db))
    assert db.locks_taken == [TRAVELPAYOUTS_BUDGET_LOCK_ID]
    assert db.statements[:4] == [
        "SET LOCAL lock_timeout = 5000",
        "SET LOCAL statement_timeout = 5000",
        "SELECT pg_advisory_xact_lock(:key)",
        "SELECT clock_timestamp()",
    ]
    assert db.journal == [NOW]  # the database clock, not the process clock


def test_the_fake_reads_the_journal_after_the_lock_like_postgresql() -> None:
    """Both transactions begin before either commits; the second to get the lock must see
    the row (and the pause) of the first. Fixed order, no threads."""
    db = FakePostgres()
    lock = "SELECT pg_advisory_xact_lock(:key)"
    until = NOW + timedelta(seconds=20)
    with db.sessionmaker() as first, db.sessionmaker() as second, second.begin():
        with first.begin():
            first.execute(lock, {"key": TRAVELPAYOUTS_BUDGET_LOCK_ID})
            first.execute("INSERT INTO travelpayouts_request_log", {"now": NOW})
            first.paused_until = until
        second.execute(lock, {"key": TRAVELPAYOUTS_BUDGET_LOCK_ID})
        assert second.journal == [NOW] and second.paused_until == until
        second.execute("INSERT INTO travelpayouts_request_log", {"now": NOW})
    assert db.journal == [NOW, NOW] and db.paused_until == until


def test_parallel_requests_never_overshoot_the_limit() -> None:
    """60 threads (as many users) share ONE budget state: exactly the limit passes, the
    lock serializes every transaction."""
    db = FakePostgres()
    limit = 25
    budgets = [make_budget(db, per_minute=limit) for _ in range(6)]  # 6 "processes"
    results: list[str | None] = []
    guard = threading.Lock()
    start = threading.Barrier(60)

    def worker(index: int) -> None:
        start.wait()
        outcome = acquire(budgets[index % len(budgets)])
        with guard:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(60)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(None) == limit
    assert results.count("budget_minute") == 60 - limit
    assert len(db.journal) == limit
    assert db.max_inside_lock == 1


def test_budget_survives_a_restart() -> None:
    """Nothing is kept in the process: a new budget object (a restart, another worker)
    sees the same journal and the same pause."""
    db = FakePostgres()
    for _ in range(3):
        acquire(make_budget(db, per_minute=3))
    assert acquire(make_budget(db, per_minute=3)) == "budget_minute"
    asyncio.run(make_budget(db).pause(10))
    db.now = NOW + timedelta(seconds=61)
    assert acquire(make_budget(db, per_minute=3)) is None  # pause over, window free


def test_shared_pause_refuses_every_process_until_it_ends() -> None:
    db = FakePostgres()
    first, other = make_budget(db), make_budget(db)
    asyncio.run(first.pause(20))
    assert db.paused_until == NOW + timedelta(seconds=20)
    db.now = NOW + timedelta(seconds=5)
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(other.acquire())
    assert (caught.value.reason, caught.value.retry_after) == ("provider_paused", 15)
    assert db.journal == []  # a paused request is not counted
    db.now = NOW + timedelta(seconds=20)
    assert acquire(other) is None


def test_a_shorter_pause_never_shortens_a_longer_one() -> None:
    """A repeated 429 with a shorter hint keeps the longer pause; the answer is the time
    left of the pause that is really in force."""
    db = FakePostgres()
    budget = make_budget(db)
    assert asyncio.run(budget.pause(60)) == 60
    db.now = NOW + timedelta(seconds=10)
    assert asyncio.run(budget.pause(5)) == 50
    assert db.paused_until == NOW + timedelta(seconds=60)
    assert asyncio.run(budget.pause(None)) == 60  # a longer one extends it
    assert db.paused_until == NOW + timedelta(seconds=70)


def test_http_date_is_measured_against_the_database_clock() -> None:
    db = FakePostgres()
    db.now = NOW + timedelta(seconds=30)  # the database clock, whatever this machine says
    left = asyncio.run(make_budget(db).pause(NOW + timedelta(seconds=50)))
    assert left == 20 and db.paused_until == NOW + timedelta(seconds=50)


@pytest.mark.parametrize(
    ("hint", "seconds"), [(0, 1), (-1, 1), (61, 60), (3600, 60), (None, 60), ("x", 60)]
)
def test_pause_is_always_within_one_minute(hint: Any, seconds: int) -> None:
    db = FakePostgres()
    assert asyncio.run(make_budget(db).pause(hint)) == seconds
    assert db.paused_until == NOW + timedelta(seconds=seconds)


def _database_error() -> OperationalError:
    return OperationalError(
        f"SELECT 1 -- postgresql://user:{FAKE_DB_PASSWORD}@db/x", {}, Exception("down")
    )


def test_database_unavailable_fails_closed(caplog: pytest.LogCaptureFixture) -> None:
    db = FakePostgres()
    db.fail = _database_error()
    with caplog.at_level(logging.WARNING), pytest.raises(ProviderUnavailable) as caught:
        asyncio.run(make_budget(db).acquire())
    assert (caught.value.provider, caught.value.reason) == ("travelpayouts", "budget_unavailable")
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert "OperationalError" in caplog.text
    assert FAKE_DB_PASSWORD not in caplog.text and "SELECT" not in caplog.text


def test_pause_with_the_database_unavailable_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = FakePostgres()
    db.fail = _database_error()
    with caplog.at_level(logging.WARNING), pytest.raises(ProviderUnavailable) as caught:
        asyncio.run(make_budget(db).pause(30))
    assert caught.value.reason == "pause_unavailable"
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert FAKE_DB_PASSWORD not in caplog.text


def test_a_failing_statement_rolls_back_and_releases_the_lock() -> None:
    db = FakePostgres()
    budget = make_budget(db)

    original = FakeSession.execute

    def failing(self: FakeSession, statement: Any, params: dict[str, Any] | None = None) -> Any:
        if str(statement).startswith("INSERT INTO travelpayouts_request_log"):
            raise _database_error()
        return original(self, statement, params)

    FakeSession.execute = failing  # type: ignore[method-assign]
    try:
        with pytest.raises(ProviderUnavailable):
            asyncio.run(budget.acquire())
    finally:
        FakeSession.execute = original  # type: ignore[method-assign]
    assert db.journal == [] and not db.advisory.locked()
    assert acquire(budget) is None


def test_repr_hides_the_database() -> None:
    assert repr(make_budget(FakePostgres())) == "PostgresTravelpayoutsBudget()"
