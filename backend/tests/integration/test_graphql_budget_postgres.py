"""Travelpayouts GraphQL request budget against a real, disposable PostgreSQL.

Needs a throwaway database protected by ``guard.py``: skipped unless ``TEST_DATABASE_URL`` is set.
Each test migrates the test
database ``base → head`` (0006 included) and back. These are the only tests that prove,
on PostgreSQL itself, the SQL of ``PostgresGraphqlBudget``, the advisory lock across
connections and processes, the database clock, migration 0006 up and down, and that the
GraphQL budget and the ``month-matrix`` budget never share a row or a lock. They also
cover independent engines and processes over the full window, faults inside the transaction
and during ``COMMIT`` (temporary triggers, always dropped), and the real client over
``httpx.MockTransport`` (no request leaves the process).
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

import httpx
import pytest
from alembic.config import Config
from sqlalchemy import inspect, text

from app.core.config import load_settings
from app.core.errors import ProviderRateLimited, ProviderUnavailable
from app.db import Database
from app.modules.flights.budget import PostgresTravelpayoutsBudget
from app.modules.flights.graphql_budget import (
    EXHAUSTED,
    GRAPHQL_BUDGET_LOCK_ID,
    MINUTE_LIMIT,
    PAUSE_UNAVAILABLE,
    PAUSED,
    UNAVAILABLE,
    PostgresGraphqlBudget,
)
from app.modules.flights.graphql_client import TravelpayoutsGraphqlClient
from tests.integration.alembic_guard import downgrade, upgrade
from tests.test_flights_graphql import MARKET, ONE_WAY, TOKEN_SECRET, Provider

pytestmark = pytest.mark.integration

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

if not TEST_DATABASE_URL:
    pytest.skip("TEST_DATABASE_URL is not set", allow_module_level=True)

LOG = "travelpayouts_graphql_request_log"
PAUSE = "travelpayouts_graphql_pause"


def _database() -> Database:
    assert TEST_DATABASE_URL is not None
    return Database.from_settings(load_settings(_env_file=None, database_url=TEST_DATABASE_URL))


@pytest.fixture
def database(alembic_config: Config) -> Iterator[Database]:
    config = alembic_config
    downgrade(config, "base")
    upgrade(config, "head")
    db = _database()
    yield db
    db.dispose()
    downgrade(config, "base")


def acquire(budget: PostgresGraphqlBudget) -> str | None:
    try:
        asyncio.run(budget.acquire())
    except (ProviderRateLimited, ProviderUnavailable) as exc:
        return exc.reason
    return None


COUNTS = {
    LOG: f"SELECT count(*) FROM {LOG}",  # noqa: S608 - constant table names only
    PAUSE: f"SELECT count(*) FROM {PAUSE}",  # noqa: S608
    "travelpayouts_request_log": "SELECT count(*) FROM travelpayouts_request_log",
}


def count(database: Database, table: str) -> int:
    with database.engine.connect() as connection:
        return int(connection.execute(text(COUNTS[table])).scalar_one())


def backdate(database: Database, rows: int, age: str) -> None:
    with database.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO travelpayouts_graphql_request_log (requested_at) "
                "SELECT clock_timestamp() - CAST(:age AS interval) FROM generate_series(1, :n)"
            ),
            {"age": age, "n": rows},
        )


def test_migration_0006_up_and_down(database: Database, alembic_config: Config) -> None:
    tables = set(inspect(database.engine).get_table_names())
    assert {LOG, PAUSE} <= tables
    config = alembic_config
    downgrade(config, "0005")
    after = set(inspect(database.engine).get_table_names())
    assert LOG not in after and PAUSE not in after
    assert after == tables - {LOG, PAUSE}  # every other table is still there
    upgrade(config, "head")


def test_the_pause_table_holds_one_row_only(database: Database) -> None:
    with pytest.raises(Exception, match="single_row"), database.engine.begin() as connection:
        connection.execute(
            text("INSERT INTO travelpayouts_graphql_pause (id, paused_until) VALUES (2, now())")
        )


def test_limit_window_and_database_clock(database: Database) -> None:
    budget = PostgresGraphqlBudget(database, per_minute=3)
    assert [acquire(budget) for _ in range(4)] == [None, None, None, EXHAUSTED]
    assert count(database, LOG) == 3
    with database.engine.connect() as connection:
        newest = connection.execute(
            text("SELECT max(requested_at) FROM travelpayouts_graphql_request_log")
        ).scalar_one()
        now = connection.execute(text("SELECT clock_timestamp()")).scalar_one()
    assert newest.tzinfo is not None and abs((now - newest).total_seconds()) < 60


def test_old_rows_leave_the_window(database: Database) -> None:
    backdate(database, 3, "61 seconds")
    budget = PostgresGraphqlBudget(database, per_minute=3)
    assert acquire(budget) is None
    assert count(database, LOG) == 1


def test_parallel_connections_never_exceed_the_limit(database: Database) -> None:
    outcomes: list[str | None] = []
    guard = threading.Lock()

    def worker() -> None:
        db = _database()
        try:
            outcome = acquire(PostgresGraphqlBudget(db, per_minute=5))
        finally:
            db.dispose()
        with guard:
            outcomes.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert outcomes.count(None) == 5 and count(database, LOG) == 5


def test_the_full_48_window(database: Database) -> None:
    budget = PostgresGraphqlBudget(database)
    outcomes = [acquire(budget) for _ in range(MINUTE_LIMIT + 1)]
    assert outcomes == [None] * 48 + [EXHAUSTED]


def test_a_pause_is_shared_never_shortened_and_ends(database: Database) -> None:
    budget = PostgresGraphqlBudget(database)
    assert 29 <= asyncio.run(budget.pause(30)) <= 30
    assert 25 <= asyncio.run(budget.pause(1)) <= 30  # never shortened
    other = _database()
    try:
        assert acquire(PostgresGraphqlBudget(other)) == PAUSED
    finally:
        other.dispose()
    assert count(database, PAUSE) == 1
    with database.engine.begin() as connection:  # let the pause end
        connection.execute(
            text("UPDATE travelpayouts_graphql_pause SET paused_until = clock_timestamp()")
        )
    assert acquire(budget) is None


def test_the_lock_is_held_by_another_connection(database: Database) -> None:
    """While another transaction holds the GraphQL lock, acquire waits, then fails
    closed after lock_timeout (5 s); the month-matrix lock is a different key."""
    with database.engine.begin() as holder:
        holder.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": GRAPHQL_BUDGET_LOCK_ID})
        other = _database()
        try:
            assert acquire(PostgresGraphqlBudget(other)) == UNAVAILABLE
            # The month-matrix budget is not blocked by the GraphQL lock.
            asyncio.run(PostgresTravelpayoutsBudget(other).acquire())
        finally:
            other.dispose()
    assert count(database, LOG) == 0 and count(database, "travelpayouts_request_log") == 1


# --- concurrency over the full window, faults, the client ----------------------


def _process_worker(attempts: int, queue: multiprocessing.Queue[list[str | None]]) -> None:
    db = _database()
    try:
        budget = PostgresGraphqlBudget(db)
        queue.put([acquire(budget) for _ in range(attempts)])
    finally:
        db.dispose()


def test_parallel_processes_share_the_48_slots(database: Database) -> None:
    context = multiprocessing.get_context("spawn")
    queue: multiprocessing.Queue[list[str | None]] = context.Queue()
    workers = [context.Process(target=_process_worker, args=(20, queue)) for _ in range(4)]
    for worker in workers:
        worker.start()
    outcomes = [outcome for _ in workers for outcome in queue.get(timeout=120)]
    for worker in workers:
        worker.join(timeout=30)
        assert worker.exitcode == 0
    assert outcomes.count(None) == MINUTE_LIMIT and outcomes.count(EXHAUSTED) == 32
    assert count(database, LOG) == MINUTE_LIMIT


def test_two_instances_racing_in_one_loop_share_the_48_slots(database: Database) -> None:
    second = _database()

    async def one(budget: PostgresGraphqlBudget) -> str | None:
        try:
            await budget.acquire()
        except ProviderRateLimited as exc:
            return exc.reason
        return None

    async def race() -> list[str | None]:
        budgets = (PostgresGraphqlBudget(database), PostgresGraphqlBudget(second))
        return await asyncio.gather(*(one(budgets[n % 2]) for n in range(100)))

    try:
        outcomes = asyncio.run(race())
    finally:
        second.dispose()
    assert outcomes.count(None) == MINUTE_LIMIT and outcomes.count(EXHAUSTED) == 52
    assert count(database, LOG) == MINUTE_LIMIT


def test_the_window_slides_and_says_when_to_come_back(database: Database) -> None:
    backdate(database, 1, "50 seconds")
    backdate(database, 2, "20 seconds")
    budget = PostgresGraphqlBudget(database, per_minute=3)
    with pytest.raises(ProviderRateLimited) as refused:
        asyncio.run(budget.acquire())
    assert refused.value.reason == EXHAUSTED
    assert refused.value.retry_after is not None and 1 <= refused.value.retry_after <= 10
    assert count(database, LOG) == 3


def test_an_http_date_is_measured_against_the_database_clock(database: Database) -> None:
    with database.engine.connect() as connection:
        now: datetime = connection.execute(text("SELECT clock_timestamp()")).scalar_one()
    budget = PostgresGraphqlBudget(database)
    assert 25 <= asyncio.run(budget.pause(now + timedelta(seconds=30))) <= 30


def test_parallel_429s_keep_the_longest_pause(database: Database) -> None:
    def pause(seconds: int) -> None:
        db = _database()
        try:
            asyncio.run(PostgresGraphqlBudget(db).pause(seconds))
        finally:
            db.dispose()

    threads = [threading.Thread(target=pause, args=(n,)) for n in (5, 50, 10, 20, 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    with database.engine.connect() as connection:
        left = connection.execute(
            text(
                "SELECT EXTRACT(EPOCH FROM paused_until - clock_timestamp()) "
                "FROM travelpayouts_graphql_pause"
            )
        ).scalar_one()
    assert count(database, PAUSE) == 1 and 30 < float(left) <= 50


@contextmanager
def fault(database: Database, table: str, body: str, *, at_commit: bool = False) -> Iterator[None]:
    """A temporary trigger on ``table`` running ``body`` for each written row, or during
    ``COMMIT`` (deferred). Always dropped: the postflight allows no leftover."""
    kind = "CONSTRAINT TRIGGER" if at_commit else "TRIGGER"
    when = "AFTER" if at_commit else "BEFORE"
    deferred = "DEFERRABLE INITIALLY DEFERRED " if at_commit else ""
    with database.engine.begin() as connection:
        connection.execute(
            text(
                "CREATE FUNCTION graphql_fault_for_test() RETURNS trigger LANGUAGE plpgsql "
                f"AS $fault$ BEGIN {body} RETURN NEW; END $fault$"
            )
        )
        connection.execute(
            text(
                f"CREATE {kind} graphql_fault_for_test {when} INSERT OR UPDATE ON {table} "
                f"{deferred}FOR EACH ROW EXECUTE FUNCTION graphql_fault_for_test()"
            )
        )
    try:
        yield
    finally:
        with database.engine.begin() as connection:
            connection.execute(text("DROP FUNCTION IF EXISTS graphql_fault_for_test() CASCADE"))


RAISE = "RAISE EXCEPTION 'fault for test';"
# Ends only this budget session, as if the connection was lost.
TERMINATE = "PERFORM pg_terminate_backend(pg_backend_pid()); PERFORM pg_sleep(5);"


@pytest.mark.parametrize(
    ("body", "at_commit"),
    [(RAISE, False), (RAISE, True), (TERMINATE, False), (TERMINATE, True)],
    ids=["insert", "commit", "lost-connection", "lost-during-commit"],
)
def test_a_failed_transaction_takes_no_slot_and_recovers(
    database: Database, body: str, at_commit: bool
) -> None:
    backdate(database, 2, "61 seconds")  # the cleanup is rolled back with the insert
    budget = PostgresGraphqlBudget(database)
    with fault(database, LOG, body, at_commit=at_commit):
        assert acquire(budget) == UNAVAILABLE
    assert count(database, LOG) == 2
    assert acquire(budget) is None
    assert count(database, LOG) == 1


def test_statement_timeout_fails_closed(database: Database) -> None:
    budget = PostgresGraphqlBudget(database)
    started = time.monotonic()
    with fault(database, LOG, "PERFORM pg_sleep(8);"):
        assert acquire(budget) == UNAVAILABLE
    assert time.monotonic() - started < 8
    assert count(database, LOG) == 0


def test_a_pause_that_cannot_be_recorded_fails_closed(database: Database) -> None:
    budget = PostgresGraphqlBudget(database)
    with fault(database, PAUSE, RAISE), pytest.raises(ProviderUnavailable) as caught:
        asyncio.run(budget.pause(30))
    assert caught.value.reason == PAUSE_UNAVAILABLE and caught.value.__cause__ is None
    assert count(database, PAUSE) == 0


def test_without_migration_0006_nothing_is_allowed(
    database: Database, alembic_config: Config
) -> None:
    config = alembic_config
    downgrade(config, "0005")
    assert acquire(PostgresGraphqlBudget(database)) == UNAVAILABLE
    upgrade(config, "head")
    assert acquire(PostgresGraphqlBudget(database)) is None


def test_the_client_sends_only_with_a_committed_slot(database: Database) -> None:
    provider = Provider()
    slots: list[int] = []

    def answer(_: httpx.Request) -> httpx.Response:
        slots.append(count(database, LOG))
        if len(slots) == 3:
            return httpx.Response(429, headers={"Retry-After": "30"})
        return httpx.Response(200, json=provider.payload)

    provider.handler = answer

    async def run() -> list[str | None]:
        outcomes: list[str | None] = []
        async with TravelpayoutsGraphqlClient(
            TOKEN_SECRET,
            market=MARKET,
            budget=PostgresGraphqlBudget(database),
            transport=httpx.MockTransport(provider),
        ) as client:
            for _ in range(5):
                try:
                    await client.prices(ONE_WAY)
                    outcomes.append(None)
                except ProviderRateLimited as exc:
                    outcomes.append(exc.reason)
        return outcomes

    assert asyncio.run(run()) == [None, None, "http_429", PAUSED, PAUSED]
    assert slots == [1, 2, 3] and len(provider.requests) == 3
