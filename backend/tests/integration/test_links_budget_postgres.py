"""Partner Links budget and service against a real, temporary PostgreSQL.

Covers the limit of 80, migration 0005 and the shared pause, real fail-closed
faults (section 9) and Service -> Budget -> Client end to end (section 10).
Run it only with
``tests/integration/run_links_budget.ps1`` (read-only checks before and after).

**Target database.** Only ``travel_assistant_links_tmp`` with its paired role
``ta_links_tmp`` (``links_target.py``). The check below runs at IMPORT time, from the
environment alone: if it refuses, ``pytest.exit`` stops the run during collection — before
the integration ``conftest`` opens its read-only guard connection, before any fixture,
migration or SQL statement. Without ``TEST_DATABASE_URL`` the module is skipped. Every
migration then goes through ``alembic_guard`` (the general guard again, before each one).
The schema is dropped and recreated by the migrations (0004 and 0005 included).

**What only PostgreSQL can show** (the unit tests over ``FakeLinksPostgres`` cannot):

1. ``SHOW transaction_isolation`` inside the budget's own transaction is
   ``read committed`` — also when the session default is ``serializable``;
2. the limit of 80 per 60 s (the budget refuses more) is atomic:
   sequentially and in parallel;
3. parallel attempts through several independent engines, connections and processes
   never pass the limit;
4. two markers are counted independently, lock each other out never, and do not deadlock
   when both clean old rows at the same time;
5. cleanup removes only the acquiring marker's old rows; the window slides;
6. fail closed: lock wait (advisory lock and row lock) bounded by ``lock_timeout``, a
   failing ``INSERT`` rolls back the cleanup, a missing table — nothing recorded;
7. migration 0004: exact columns, identity, indexes; downgrade to 0003 removes only its
   table; upgrade back;
8. migration 0005 (``travelpayouts_links_pause``) and the shared pause
   after a 429: it blocks every engine and process, ends on the database clock, is never
   shortened, keeps the maximum under parallel 429s, is per marker, is separate from the
   Data API pause, and fails closed (missing table, held lock);
9. real faults, all fail closed: ``statement_timeout`` (SQLSTATE 57014),
   the session lost during ``COMMIT`` (outcome unknown to the client; the server rolled
   back), an unreachable server, a session terminated mid-transaction: no slot, no
   pause, typed errors, recovery afterwards. Faults are temporary triggers of this
   database (dropped in ``finally``) and terminations of this role's own test sessions;
10. the real ``PartnerLinksService`` + ``PostgresLinksBudget`` +
   ``PartnerLinksClient`` with ``httpx.MockTransport`` (no network): one slot per POST of
   1..10 links (more than 10 in one call refused before any slot), cache
   and single-flight, no POST whenever the budget refuses or its state is unknown, a 429
   recorded as the shared pause (never retried), cancellation.
"""

from __future__ import annotations

import asyncio
import email.utils
import json
import multiprocessing
import os
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import BigInteger, DateTime, create_engine, event, inspect, pool, text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import load_settings
from app.core.errors import ProviderError, ProviderRateLimited, ProviderUnavailable
from app.db import Database
from app.db.url import to_sqlalchemy_url
from app.modules.flights.budget import PostgresTravelpayoutsBudget
from app.modules.flights.links_budget import (
    DEFAULT_PAUSE,
    EXHAUSTED,
    LINKS_LOCK_SPACE,
    MAX_PAUSE,
    MINUTE_LIMIT,
    PAUSE_UNAVAILABLE,
    PAUSED,
    UNAVAILABLE,
    PostgresLinksBudget,
    marker_lock_key,
)
from app.modules.flights.links_client import (
    LINK_FAILED,
    PARTNER_URL_REJECTED,
    CreatedLink,
    FailedLink,
    LinksRateLimited,
    PartnerLinksClient,
)
from app.modules.flights.links_service import PartnerLinksService
from app.modules.flights.partner_links import PartnerLinkCache, PartnerLinkError
from tests.fakes import FAKE_SECRETS
from tests.integration.alembic_guard import downgrade, upgrade
from tests.integration.guard import DISPOSABLE_ENV
from tests.integration.links_target import LINKS_DATABASE, LINKS_ROLE, refusal

pytestmark = pytest.mark.integration

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

if not TEST_DATABASE_URL:
    pytest.skip("TEST_DATABASE_URL is not set", allow_module_level=True)

# Before anything else of this module can run: no connection, no SQL (links_target.py).
_REFUSED = refusal(
    TEST_DATABASE_URL,
    os.environ.get(DISPOSABLE_ENV),
    os.environ.get("DATABASE_URL"),
    os.environ,
)
if _REFUSED is not None:
    pytest.exit(f"Partner Links integration test refused: {_REFUSED}", returncode=3)

TABLE = "travelpayouts_links_request_log"
PAUSE_TABLE = "travelpayouts_links_pause"
MARKER = 777001  # test value
OTHER = 777002  # test value


def _database() -> Database:
    assert TEST_DATABASE_URL is not None
    return Database.from_settings(load_settings(_env_file=None, database_url=TEST_DATABASE_URL))


def _engine_database(options: str | None = None) -> Database:
    """Its own engine without a pool: every session is a new, independent connection."""
    assert TEST_DATABASE_URL is not None
    connect_args: dict[str, Any] = {"connect_timeout": 5}
    if options is not None:
        connect_args["options"] = options
    engine = create_engine(
        to_sqlalchemy_url(TEST_DATABASE_URL),
        poolclass=pool.NullPool,
        hide_parameters=True,
        connect_args=connect_args,
    )
    return Database(engine)


@pytest.fixture
def database(alembic_config: Config) -> Iterator[Database]:
    config = alembic_config
    downgrade(config, "base")
    upgrade(config, "head")
    db = _database()
    yield db
    db.dispose()
    downgrade(config, "base")


def acquire(budget: PostgresLinksBudget, marker: int = MARKER) -> str | None:
    try:
        asyncio.run(budget.acquire(marker))
    except (ProviderRateLimited, ProviderUnavailable) as exc:
        return exc.reason
    return None


def rows(database: Database, marker: int | None = None) -> int:
    sql = f"SELECT count(*) FROM {TABLE}"  # noqa: S608 - constant table name
    params: dict[str, int] = {}
    if marker is not None:
        sql += " WHERE marker = :marker"
        params["marker"] = marker
    with database.engine.connect() as connection:
        return int(connection.execute(text(sql), params).scalar_one())


def backdate(database: Database, marker: int, count: int, age: str) -> None:
    """Insert ``count`` rows of ``marker`` ``age`` (an SQL interval) before database time."""
    with database.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO travelpayouts_links_request_log (marker, requested_at) "
                "SELECT :marker, clock_timestamp() - CAST(:age AS interval) "
                "FROM generate_series(1, :n)"
            ),
            {"marker": marker, "age": age, "n": count},
        )


def _scalar(database: Database, sql: str, **params: object) -> Any:
    with database.engine.connect() as connection:
        return connection.execute(text(sql), params).scalar_one()


def _threads(count: int, work: Callable[[int], None]) -> None:
    start = threading.Barrier(count)

    def run(index: int) -> None:
        start.wait()
        work(index)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
        assert not thread.is_alive()


# --- the target ---------------------------------------------------------------------------


def test_connected_to_the_temporary_links_database_only(database: Database) -> None:
    assert _scalar(database, "SELECT current_database()") == LINKS_DATABASE
    assert _scalar(database, "SELECT current_user") == LINKS_ROLE


# --- 7. migration 0004 ----------------------------------------------------------------------


def test_migration_0004_schema(database: Database) -> None:
    inspector = inspect(database.engine)
    columns = {column["name"]: column for column in inspector.get_columns(TABLE)}
    assert set(columns) == {"id", "marker", "requested_at"}
    assert isinstance(columns["id"]["type"], BigInteger)
    assert columns["id"].get("identity", {}).get("always") is True
    assert isinstance(columns["marker"]["type"], BigInteger)
    requested = columns["requested_at"]["type"]
    assert isinstance(requested, DateTime) and requested.timezone is True
    assert not any(column["nullable"] for column in columns.values())
    primary_key = inspector.get_pk_constraint(TABLE)
    assert primary_key["name"] == "pk_travelpayouts_links_request_log"
    assert primary_key["constrained_columns"] == ["id"]
    indexes = {index["name"]: index["column_names"] for index in inspector.get_indexes(TABLE)}
    assert indexes == {
        "ix_travelpayouts_links_request_log_marker_requested_at": ["marker", "requested_at"],
        "ix_travelpayouts_links_request_log_requested_at": ["requested_at"],
    }
    assert inspector.get_foreign_keys(TABLE) == []
    assert _scalar(database, "SELECT version_num FROM alembic_version") == "0005"


def test_migration_0004_down_and_up(database: Database, alembic_config: Config) -> None:
    backdate(database, MARKER, 3, "10 seconds")
    config = alembic_config
    downgrade(config, "0003")
    after = set(inspect(database.engine).get_table_names())
    assert TABLE not in after and PAUSE_TABLE not in after
    assert {
        "users",
        "ojp_request_log",
        "travelpayouts_request_log",
        "travelpayouts_pause",
        "alembic_version",
    } == after
    assert _scalar(database, "SELECT version_num FROM alembic_version") == "0003"
    upgrade(config, "head")
    assert TABLE in set(inspect(database.engine).get_table_names())
    assert rows(database) == 0  # a fresh table
    assert _scalar(database, "SELECT version_num FROM alembic_version") == "0005"


# --- 1. isolation ---------------------------------------------------------------------------


def _isolation_inside_the_budget(db: Database) -> list[str]:
    """``SHOW transaction_isolation`` run on the budget's own connection, inside its
    transaction, right after the advisory lock statement."""
    seen: list[str] = []

    @event.listens_for(db.engine, "after_cursor_execute")
    def probe(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        if "pg_advisory_xact_lock" in statement:
            with cursor.connection.cursor() as extra:
                extra.execute("SHOW transaction_isolation")
                seen.append(extra.fetchone()[0])

    try:
        assert acquire(PostgresLinksBudget(db)) is None
    finally:
        event.remove(db.engine, "after_cursor_execute", probe)
    return seen


def test_budget_transaction_is_read_committed(database: Database) -> None:
    assert _isolation_inside_the_budget(database) == ["read committed"]


@pytest.mark.parametrize("level", ["serializable", "repeatable\\ read"])
def test_read_committed_even_when_the_session_default_is_stricter(
    database: Database, level: str
) -> None:
    strict = _engine_database(f"-c default_transaction_isolation={level}")
    try:
        default = _scalar(strict, "SHOW default_transaction_isolation")
        assert default == level.replace("\\", "")
        assert _isolation_inside_the_budget(strict) == ["read committed"]
    finally:
        strict.dispose()
    assert rows(database) == 1


# --- 2. limit of 80 -------------------------------------------------------------------------


def test_limit_and_no_row_for_a_refusal(database: Database) -> None:
    budget = PostgresLinksBudget(database, per_minute=3)
    assert [acquire(budget) for _ in range(5)] == [None, None, None, EXHAUSTED, EXHAUSTED]
    assert rows(database) == 3


def test_full_window_of_80(database: Database) -> None:
    budget = PostgresLinksBudget(database)  # the default: MINUTE_LIMIT = 80
    results = [acquire(budget) for _ in range(81)]
    assert results.count(None) == MINUTE_LIMIT == 80 and results[-1] == EXHAUSTED
    assert rows(database) == 80


# --- 3. parallel, independent engines / connections / processes ----------------------------


def test_80_in_parallel_through_independent_engines(database: Database) -> None:
    """5 engines without a pool (every attempt its own connection), 6 threads each, 5
    attempts per thread: 150 attempts, exactly 80 pass, none fails closed."""
    engines = [_engine_database() for _ in range(5)]
    results: list[str | None] = []
    guard = threading.Lock()

    def work(index: int) -> None:
        budget = PostgresLinksBudget(engines[index % len(engines)])
        outcomes = [acquire(budget) for _ in range(5)]
        with guard:
            results.extend(outcomes)

    try:
        _threads(30, work)
    finally:
        for engine in engines:
            engine.dispose()
    assert results.count(None) == 80 and results.count(EXHAUSTED) == 70
    assert UNAVAILABLE not in results and rows(database) == 80


def _process_worker(attempts: int, per_minute: int, queue: multiprocessing.Queue[int]) -> None:
    # Started without DATABASE_URL (see the test below); the import-time refusal of this
    # module has already run in this process with the same environment.
    assert "DATABASE_URL" not in os.environ
    db = _database()
    try:
        budget = PostgresLinksBudget(db, per_minute=per_minute)
        queue.put(sum(acquire(budget) is None for _ in range(attempts)))
    finally:
        db.dispose()


@pytest.mark.parametrize(("processes", "attempts", "limit"), [(4, 6, 9), (4, 30, 80)])
def test_parallel_processes_never_exceed_the_limit(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    processes: int,
    attempts: int,
    limit: int,
) -> None:
    # The alembic_config fixture sets DATABASE_URL to the test URL (migrations/env.py reads
    # the settings). A spawned worker inherits the environment and re-imports this module,
    # whose import-time refusal (guard rule 3) rightly stops it when DATABASE_URL is the
    # test URL. The workers need only TEST_DATABASE_URL and TEST_DATABASE_DISPOSABLE: they
    # are started without DATABASE_URL, which is restored at once for the fixture's
    # teardown migration. The refusal itself is unchanged and still runs in every worker.
    assert os.environ.get("TEST_DATABASE_URL") == TEST_DATABASE_URL
    assert os.environ.get(DISPOSABLE_ENV) == LINKS_DATABASE
    context = multiprocessing.get_context("spawn")
    queue: multiprocessing.Queue[int] = context.Queue()
    workers = [
        context.Process(target=_process_worker, args=(attempts, limit, queue))
        for _ in range(processes)
    ]
    with monkeypatch.context() as without_app_url:
        without_app_url.delenv("DATABASE_URL", raising=False)
        for worker in workers:
            worker.start()
    assert os.environ.get("DATABASE_URL") == TEST_DATABASE_URL  # restored for Alembic
    for worker in workers:
        worker.join(timeout=180)
        assert worker.exitcode == 0
    allowed = sum(queue.get(timeout=5) for _ in workers)
    assert allowed == limit and rows(database) == limit


# --- 4. two markers -------------------------------------------------------------------------


def test_markers_are_independent(database: Database) -> None:
    budget = PostgresLinksBudget(database, per_minute=2)
    assert [acquire(budget, MARKER) for _ in range(3)] == [None, None, EXHAUSTED]
    assert [acquire(budget, OTHER) for _ in range(3)] == [None, None, EXHAUSTED]


def test_two_markers_in_parallel_each_get_their_own_limit(database: Database) -> None:
    engines = [_engine_database() for _ in range(2)]
    results: dict[int, list[str | None]] = {MARKER: [], OTHER: []}
    guard = threading.Lock()

    def work(index: int) -> None:
        marker = (MARKER, OTHER)[index % 2]
        budget = PostgresLinksBudget(engines[index % 2], per_minute=20)
        outcomes = [acquire(budget, marker) for _ in range(3)]
        with guard:
            results[marker].extend(outcomes)

    try:
        _threads(20, work)
    finally:
        for engine in engines:
            engine.dispose()
    for marker in (MARKER, OTHER):
        assert results[marker].count(None) == 20 and UNAVAILABLE not in results[marker]
        assert rows(database, marker) == 20


def test_two_markers_cleaning_old_rows_at_once_do_not_deadlock(database: Database) -> None:
    """Each transaction touches only its own marker's rows."""
    backdate(database, MARKER, 50, "2 days")
    backdate(database, OTHER, 50, "2 days")
    engines = [_engine_database() for _ in range(2)]
    results: list[str | None] = []
    guard = threading.Lock()

    def work(index: int) -> None:
        marker = (MARKER, OTHER)[index % 2]
        outcome = acquire(PostgresLinksBudget(engines[index % 2]), marker)
        with guard:
            results.append(outcome)

    try:
        _threads(16, work)
    finally:
        for engine in engines:
            engine.dispose()
    assert results == [None] * 16
    assert rows(database, MARKER) == 8 and rows(database, OTHER) == 8  # old rows gone


def test_a_held_marker_lock_does_not_block_another_marker(database: Database) -> None:
    other = _database()
    try:
        with other.engine.connect() as holder:
            transaction = holder.begin()
            holder.execute(
                text(
                    "SELECT pg_advisory_xact_lock(CAST(:space AS integer), CAST(:key AS integer))"
                ),
                {"space": LINKS_LOCK_SPACE, "key": marker_lock_key(MARKER)},
            )
            assert acquire(PostgresLinksBudget(database), OTHER) is None  # not blocked
            transaction.rollback()
    finally:
        other.dispose()
    assert rows(database, OTHER) == 1 and rows(database, MARKER) == 0


# --- 5. cleanup and window ------------------------------------------------------------------


def test_cleanup_removes_only_the_acquiring_markers_old_rows(database: Database) -> None:
    backdate(database, MARKER, 3, "61 seconds")
    backdate(database, MARKER, 2, "2 days")
    backdate(database, OTHER, 4, "2 days")  # another marker: never touched by MARKER
    assert acquire(PostgresLinksBudget(database), MARKER) is None
    assert rows(database, MARKER) == 1 and rows(database, OTHER) == 4
    assert acquire(PostgresLinksBudget(database), OTHER) is None
    assert rows(database, OTHER) == 1


def test_window_slides_and_retry_after(database: Database) -> None:
    budget = PostgresLinksBudget(database, per_minute=2)
    backdate(database, MARKER, 2, "61 seconds")  # outside: deleted
    assert acquire(budget) is None
    backdate(database, MARKER, 1, "50 seconds")
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(budget.acquire(MARKER))
    assert 9 <= (caught.value.retry_after or 0) <= 11
    assert rows(database, MARKER) == 2


def test_database_clock_is_used(database: Database) -> None:
    acquire(PostgresLinksBudget(database))
    age = _scalar(
        database,
        "SELECT extract(epoch FROM clock_timestamp() - max(requested_at)) "
        "FROM travelpayouts_links_request_log",
    )
    assert 0 <= float(age) < 5


# --- 6. fail closed -------------------------------------------------------------------------


def test_advisory_lock_wait_is_bounded_and_fails_closed(database: Database) -> None:
    other = _database()
    try:
        with other.engine.connect() as holder:
            transaction = holder.begin()
            holder.execute(
                text(
                    "SELECT pg_advisory_xact_lock(CAST(:space AS integer), CAST(:key AS integer))"
                ),
                {"space": LINKS_LOCK_SPACE, "key": marker_lock_key(MARKER)},
            )
            assert acquire(PostgresLinksBudget(database)) == UNAVAILABLE  # after ~5 s
            transaction.rollback()
    finally:
        other.dispose()
    assert rows(database, MARKER) == 0
    assert acquire(PostgresLinksBudget(database)) is None  # the lock was released


def test_row_lock_wait_is_bounded_and_fails_closed(database: Database) -> None:
    """Old rows locked by another transaction: the budget's DELETE waits at most
    ``lock_timeout``, then fails closed; nothing changes."""
    backdate(database, MARKER, 2, "61 seconds")
    other = _database()
    try:
        with other.engine.connect() as holder:
            transaction = holder.begin()
            holder.execute(
                text(f"SELECT id FROM {TABLE} WHERE marker = :marker FOR UPDATE"),  # noqa: S608
                {"marker": MARKER},
            )
            assert acquire(PostgresLinksBudget(database)) == UNAVAILABLE
            transaction.rollback()
    finally:
        other.dispose()
    assert rows(database, MARKER) == 2  # the old rows are still there: rolled back


BLOCK_INSERT = "block_links_insert_for_test"


def test_a_failing_insert_rolls_back_the_cleanup(database: Database) -> None:
    backdate(database, MARKER, 3, "61 seconds")  # the budget's DELETE would remove them
    with database.engine.begin() as connection:
        connection.execute(
            text(
                f"ALTER TABLE {TABLE} ADD CONSTRAINT {BLOCK_INSERT} "
                f"CHECK (marker <> {MARKER}) NOT VALID"
            )
        )
    try:
        assert acquire(PostgresLinksBudget(database)) == UNAVAILABLE
        assert rows(database, MARKER) == 3  # DELETE and INSERT rolled back together
    finally:
        with database.engine.begin() as connection:
            connection.execute(
                text(f"ALTER TABLE {TABLE} DROP CONSTRAINT IF EXISTS {BLOCK_INSERT}")
            )
    assert acquire(PostgresLinksBudget(database)) is None and rows(database, MARKER) == 1


def test_a_missing_table_fails_closed(database: Database, alembic_config: Config) -> None:
    config = alembic_config
    downgrade(config, "0003")
    try:
        assert acquire(PostgresLinksBudget(database)) == UNAVAILABLE
    finally:
        upgrade(config, "head")
    assert rows(database) == 0


# --- separation from the Data API budget ----------------------------------------------------


def test_the_data_api_budget_is_not_shared(database: Database) -> None:
    links = PostgresLinksBudget(database, per_minute=1)
    data_api = PostgresTravelpayoutsBudget(database, per_minute=1)
    assert acquire(links) is None
    asyncio.run(data_api.acquire())  # its own table and lock: still has room
    assert rows(database) == 1
    assert _scalar(database, "SELECT count(*) FROM travelpayouts_request_log") == 1


# --- 8. Migration 0005 and the shared pause after a 429 ----------------------


def pause(budget: PostgresLinksBudget, retry_after: Any, marker: int = MARKER) -> int:
    return asyncio.run(budget.pause(marker, retry_after))


def pause_left(database: Database, marker: int = MARKER) -> float:
    """Seconds from the database clock to the recorded end (negative if over)."""
    return float(
        _scalar(
            database,
            "SELECT extract(epoch FROM paused_until - clock_timestamp()) "
            "FROM travelpayouts_links_pause WHERE marker = :marker",
            marker=marker,
        )
    )


def test_migration_0005_schema(database: Database) -> None:
    inspector = inspect(database.engine)
    columns = {column["name"]: column for column in inspector.get_columns(PAUSE_TABLE)}
    assert set(columns) == {"marker", "paused_until"}
    assert isinstance(columns["marker"]["type"], BigInteger)
    assert columns["marker"].get("identity") is None
    until = columns["paused_until"]["type"]
    assert isinstance(until, DateTime) and until.timezone is True
    assert not any(column["nullable"] for column in columns.values())
    primary_key = inspector.get_pk_constraint(PAUSE_TABLE)
    assert primary_key["name"] == "pk_travelpayouts_links_pause"
    assert primary_key["constrained_columns"] == ["marker"]
    checks = {c["name"]: c["sqltext"] for c in inspector.get_check_constraints(PAUSE_TABLE)}
    assert list(checks) == ["ck_travelpayouts_links_pause_marker_positive"]
    assert inspector.get_indexes(PAUSE_TABLE) == []  # the primary key serves every query
    assert inspector.get_foreign_keys(PAUSE_TABLE) == []
    assert _scalar(database, "SELECT version_num FROM alembic_version") == "0005"


def test_migration_0005_down_and_up(database: Database, alembic_config: Config) -> None:
    backdate(database, MARKER, 2, "10 seconds")
    pause(PostgresLinksBudget(database), 30)
    config = alembic_config
    downgrade(config, "0004")
    after = set(inspect(database.engine).get_table_names())
    assert PAUSE_TABLE not in after and TABLE in after
    assert rows(database, MARKER) == 2  # 0004's table and rows untouched
    assert _scalar(database, "SELECT version_num FROM alembic_version") == "0004"
    upgrade(config, "head")
    assert _scalar(database, f"SELECT count(*) FROM {PAUSE_TABLE}") == 0  # noqa: S608
    assert _scalar(database, "SELECT version_num FROM alembic_version") == "0005"


def test_the_pause_table_refuses_a_non_positive_marker(database: Database) -> None:
    with pytest.raises(SQLAlchemyError), database.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO travelpayouts_links_pause (marker, paused_until) "
                "VALUES (0, clock_timestamp())"
            )
        )


def test_a_pause_blocks_every_engine_and_takes_no_slot(database: Database) -> None:
    assert 119 <= pause(PostgresLinksBudget(database), 120) <= 120
    other = _engine_database()
    try:
        assert acquire(PostgresLinksBudget(other)) == PAUSED
        with pytest.raises(ProviderRateLimited) as caught:
            asyncio.run(PostgresLinksBudget(database).acquire(MARKER))
        assert caught.value.reason == PAUSED and 118 <= (caught.value.retry_after or 0) <= 120
    finally:
        other.dispose()
    assert rows(database) == 0
    assert acquire(PostgresLinksBudget(database), OTHER) is None  # per marker


def test_a_pause_ends_on_the_database_clock(database: Database) -> None:
    budget = PostgresLinksBudget(database)
    assert pause(budget, 1) == 1
    assert acquire(budget) == PAUSED
    time.sleep(1.3)
    assert pause_left(database) < 0
    assert acquire(budget) is None and rows(database) == 1  # the expired row is ignored
    assert _scalar(database, f"SELECT count(*) FROM {PAUSE_TABLE}") == 1  # noqa: S608


def test_a_longer_pause_extends_and_a_shorter_never_shortens(database: Database) -> None:
    budget = PostgresLinksBudget(database)
    assert pause(budget, 30) <= 30
    assert 299 <= pause(budget, 300) <= 300  # extended
    assert 298 <= pause(budget, 5) <= 300  # the longer one is kept
    assert 297 <= pause_left(database) <= 300


@pytest.mark.parametrize(
    "hint",
    [None, 0, "120", 1.5, True, datetime(2030, 1, 1)],  # noqa: DTZ001 - naive on purpose
)
def test_a_missing_or_unusable_hint_gives_60_seconds(database: Database, hint: Any) -> None:
    assert pause(PostgresLinksBudget(database), hint) == DEFAULT_PAUSE == 60
    assert 58 <= pause_left(database) <= 60


def test_a_huge_hint_is_capped_at_15_minutes(database: Database) -> None:
    assert pause(PostgresLinksBudget(database), 86_400) == MAX_PAUSE == 900
    assert 898 <= pause_left(database) <= 900


def test_an_http_date_is_measured_against_the_database_clock(database: Database) -> None:
    now: datetime = _scalar(database, "SELECT clock_timestamp()")
    assert 118 <= pause(PostgresLinksBudget(database), now + timedelta(seconds=120)) <= 120
    assert pause(PostgresLinksBudget(database), now - timedelta(hours=1), OTHER) == 60


def test_parallel_429s_keep_the_longest_pause(database: Database) -> None:
    """20 threads over 5 independent engines record pauses of 10..200 s at once: the end
    is the latest of them, whatever the order."""
    engines = [_engine_database() for _ in range(5)]
    answers: list[int] = []
    guard = threading.Lock()

    def work(index: int) -> None:
        left = pause(PostgresLinksBudget(engines[index % len(engines)]), 10 * (index + 1))
        with guard:
            answers.append(left)

    try:
        _threads(20, work)
    finally:
        for engine in engines:
            engine.dispose()
    assert len(answers) == 20 and max(answers) >= 199
    assert 195 <= pause_left(database) <= 200
    assert _scalar(database, f"SELECT count(*) FROM {PAUSE_TABLE}") == 1  # noqa: S608


def test_acquires_racing_a_pause_never_pass_after_it(database: Database) -> None:
    """Acquires through independent engines while another thread records a pause: every
    acquire that commits after the pause is refused; only earlier ones hold a slot."""
    engines = [_engine_database() for _ in range(4)]
    results: list[str | None] = []
    guard = threading.Lock()

    def work(index: int) -> None:
        if index == 0:
            pause(PostgresLinksBudget(engines[0]), 300)
            return
        budget = PostgresLinksBudget(engines[index % len(engines)])
        outcomes = [acquire(budget) for _ in range(3)]
        with guard:
            results.extend(outcomes)

    try:
        _threads(12, work)
    finally:
        for engine in engines:
            engine.dispose()
    assert UNAVAILABLE not in results
    assert results.count(None) == rows(database) <= MINUTE_LIMIT
    late = _scalar(
        database,
        "SELECT count(*) FROM travelpayouts_links_request_log r, travelpayouts_links_pause p "
        "WHERE p.marker = r.marker AND r.requested_at > p.paused_until - interval '300 s'",
    )
    assert late == 0  # no slot was given after the pause was recorded
    assert acquire(PostgresLinksBudget(database)) == PAUSED


def _pause_worker(seconds: int, queue: multiprocessing.Queue[int]) -> None:
    assert "DATABASE_URL" not in os.environ  # see test_parallel_processes_never_exceed_the_limit
    db = _database()
    try:
        queue.put(pause(PostgresLinksBudget(db), seconds))
    finally:
        db.dispose()


def _start_without_app_url(
    monkeypatch: pytest.MonkeyPatch, workers: list[multiprocessing.process.BaseProcess]
) -> None:
    with monkeypatch.context() as without_app_url:
        without_app_url.delenv("DATABASE_URL", raising=False)
        for worker in workers:
            worker.start()
    assert os.environ.get("DATABASE_URL") == TEST_DATABASE_URL  # restored for Alembic


def test_a_pause_recorded_by_one_process_blocks_the_others(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = multiprocessing.get_context("spawn")
    queue: multiprocessing.Queue[int] = context.Queue()
    pauser = [context.Process(target=_pause_worker, args=(120, queue))]
    _start_without_app_url(monkeypatch, pauser)
    pauser[0].join(timeout=180)
    assert pauser[0].exitcode == 0 and 119 <= queue.get(timeout=5) <= 120
    workers = [
        context.Process(target=_process_worker, args=(10, MINUTE_LIMIT, queue)) for _ in range(3)
    ]
    _start_without_app_url(monkeypatch, workers)
    for worker in workers:
        worker.join(timeout=180)
        assert worker.exitcode == 0
    assert sum(queue.get(timeout=5) for _ in workers) == 0 and rows(database) == 0


def test_parallel_processes_keep_the_longest_pause(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = multiprocessing.get_context("spawn")
    queue: multiprocessing.Queue[int] = context.Queue()
    workers = [
        context.Process(target=_pause_worker, args=(seconds, queue)) for seconds in (20, 240, 90)
    ]
    _start_without_app_url(monkeypatch, workers)
    for worker in workers:
        worker.join(timeout=180)
        assert worker.exitcode == 0
    assert max(queue.get(timeout=5) for _ in workers) >= 239
    assert 230 <= pause_left(database) <= 240


def test_a_missing_pause_table_fails_closed(database: Database, alembic_config: Config) -> None:
    config = alembic_config
    downgrade(config, "0004")
    try:
        with pytest.raises(ProviderUnavailable) as caught:
            pause(PostgresLinksBudget(database), 60)
        assert caught.value.reason == PAUSE_UNAVAILABLE
        assert acquire(PostgresLinksBudget(database)) == UNAVAILABLE  # the pause unreadable
        assert rows(database) == 0  # no slot while the pause state is unknown
    finally:
        upgrade(config, "head")


def test_a_held_marker_lock_bounds_the_pause_and_fails_closed(database: Database) -> None:
    other = _database()
    try:
        with other.engine.connect() as holder:
            transaction = holder.begin()
            holder.execute(
                text(
                    "SELECT pg_advisory_xact_lock(CAST(:space AS integer), CAST(:key AS integer))"
                ),
                {"space": LINKS_LOCK_SPACE, "key": marker_lock_key(MARKER)},
            )
            with pytest.raises(ProviderUnavailable) as caught:
                pause(PostgresLinksBudget(database), 60)  # after ~5 s
            assert caught.value.reason == PAUSE_UNAVAILABLE
            transaction.rollback()
    finally:
        other.dispose()
    assert _scalar(database, f"SELECT count(*) FROM {PAUSE_TABLE}") == 0  # noqa: S608


def test_the_data_api_pause_is_not_shared(database: Database) -> None:
    data_api = PostgresTravelpayoutsBudget(database)
    asyncio.run(data_api.pause(60))  # the Data API's own pause
    assert acquire(PostgresLinksBudget(database)) is None  # Partner Links unaffected
    pause(PostgresLinksBudget(database), 60)
    assert _scalar(database, "SELECT count(*) FROM travelpayouts_pause") == 1
    assert _scalar(database, f"SELECT count(*) FROM {PAUSE_TABLE}") == 1  # noqa: S608


# --- 9. Fail closed on real PostgreSQL faults ----------------------------------
#
# Faults are made only inside this temporary database, by this role: a trigger function
# created for one test and dropped in ``finally`` (the postflight also counts functions),
# ``pg_terminate_backend`` of this role's own test sessions, and a loopback port with no
# server. PostgreSQL itself, its configuration and other databases are never touched.

FAULT = "links_fault_for_test"
VICTIM = "links_test_victim"  # application_name of a session a test terminates
SLEEP_PAST_THE_TIMEOUT = "PERFORM pg_sleep(8);"  # statement_timeout is 5 s
# Ends this very session while the trigger runs; the sleep is where the interrupt lands.
TERMINATE_SELF = "PERFORM pg_terminate_backend(pg_backend_pid()); PERFORM pg_sleep(5);"
RAISE = "RAISE EXCEPTION 'links fault for test';"


@contextmanager
def fault(database: Database, table: str, body: str, *, at_commit: bool = False) -> Iterator[None]:
    """A temporary plpgsql trigger on ``table`` running ``body`` for each inserted or
    updated row: ``BEFORE`` the row, or — ``at_commit`` — a deferred constraint trigger,
    which PostgreSQL runs during ``COMMIT``. Function and trigger are dropped afterwards,
    also when the test fails."""
    function = (
        f"CREATE FUNCTION {FAULT}() RETURNS trigger LANGUAGE plpgsql "
        f"AS $fault$ BEGIN {body} RETURN NEW; END $fault$"
    )
    if at_commit:
        trigger = (
            f"CREATE CONSTRAINT TRIGGER {FAULT} AFTER INSERT OR UPDATE ON {table} "
            f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {FAULT}()"
        )
    else:
        trigger = (
            f"CREATE TRIGGER {FAULT} BEFORE INSERT OR UPDATE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {FAULT}()"
        )
    with database.engine.begin() as connection:
        connection.execute(text(function))
        connection.execute(text(trigger))
    try:
        yield
    finally:
        with database.engine.begin() as connection:
            connection.execute(text(f"DROP FUNCTION IF EXISTS {FAULT}() CASCADE"))
        assert _scalar(database, "SELECT count(*) FROM pg_proc WHERE proname = :n", n=FAULT) == 0


@contextmanager
def database_errors(db: Database) -> Iterator[list[tuple[str | None, bool]]]:
    """(SQLSTATE, is_disconnect) of every database error ``db``'s engine reports."""
    seen: list[tuple[str | None, bool]] = []

    def record(context: Any) -> None:
        state = getattr(context.original_exception, "sqlstate", None)
        seen.append((state, bool(context.is_disconnect)))

    event.listen(db.engine, "handle_error", record)
    try:
        yield seen
    finally:
        event.remove(db.engine, "handle_error", record)


@contextmanager
def held_marker_lock(marker: int = MARKER) -> Iterator[None]:
    """Another session holds the budget's advisory lock of ``marker`` until the end."""
    other = _database()
    try:
        with other.engine.connect() as holder:
            transaction = holder.begin()
            holder.execute(
                text(
                    "SELECT pg_advisory_xact_lock(CAST(:space AS integer), CAST(:key AS integer))"
                ),
                {"space": LINKS_LOCK_SPACE, "key": marker_lock_key(marker)},
            )
            try:
                yield
            finally:
                transaction.rollback()
    finally:
        other.dispose()


def _single_database() -> Database:
    """One pooled connection, reused while it lives (to see the same session again)."""
    assert TEST_DATABASE_URL is not None
    engine = create_engine(
        to_sqlalchemy_url(TEST_DATABASE_URL),
        pool_size=1,
        max_overflow=0,
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={"connect_timeout": 5},
    )
    return Database(engine)


def _unreachable_database() -> Database:
    """The test URL on a loopback port where nothing listens (no server is reached)."""
    assert TEST_DATABASE_URL is not None
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = to_sqlalchemy_url(TEST_DATABASE_URL).set(host="127.0.0.1", port=port)
    engine = create_engine(
        url, poolclass=pool.NullPool, hide_parameters=True, connect_args={"connect_timeout": 3}
    )
    return Database(engine)


def pauses(database: Database) -> int:
    return int(_scalar(database, f"SELECT count(*) FROM {PAUSE_TABLE}"))  # noqa: S608


def test_statement_timeout_fails_closed_rolls_back_and_recovers(database: Database) -> None:
    """3.1: the budget's INSERT runs past ``statement_timeout`` (5 s): SQLSTATE 57014,
    ``links_budget_unavailable``, no slot, the cleanup rolled back; the same session then
    has its own timeout back (``SET LOCAL``) and grants the next slot."""
    backdate(database, MARKER, 3, "61 seconds")  # the budget's DELETE would remove them
    single = _single_database()
    try:
        session = _scalar(single, "SELECT pg_backend_pid()")
        timeout_before = _scalar(single, "SHOW statement_timeout")
        with fault(database, TABLE, SLEEP_PAST_THE_TIMEOUT), database_errors(single) as seen:
            started = time.monotonic()
            assert acquire(PostgresLinksBudget(single)) == UNAVAILABLE
            elapsed = time.monotonic() - started
        assert ("57014", False) in seen  # query_canceled by statement_timeout
        assert 4.5 <= elapsed < 8
        assert rows(database, MARKER) == 3  # nothing inserted, DELETE rolled back
        assert _scalar(single, "SELECT pg_backend_pid()") == session  # the same session
        assert _scalar(single, "SHOW statement_timeout") == timeout_before
        assert acquire(PostgresLinksBudget(single)) is None
    finally:
        single.dispose()
    assert rows(database, MARKER) == 1


def test_statement_timeout_of_the_pause_fails_closed(database: Database) -> None:
    with fault(database, PAUSE_TABLE, SLEEP_PAST_THE_TIMEOUT), database_errors(database) as seen:
        with pytest.raises(ProviderUnavailable) as caught:
            pause(PostgresLinksBudget(database), 60)
    assert caught.value.reason == PAUSE_UNAVAILABLE and caught.value.__cause__ is None
    assert ("57014", False) in seen
    assert pauses(database) == 0
    assert 59 <= pause(PostgresLinksBudget(database), 60) <= 60  # recovered


@pytest.mark.parametrize("operation", ["acquire", "pause"])
def test_a_connection_lost_during_commit_fails_closed(database: Database, operation: str) -> None:
    """3.2: the session dies during ``COMMIT`` (a deferred trigger terminates it), so the
    client cannot know the outcome: fail closed, never counted as a success. A safe check
    afterwards shows the server rolled back. (The other unknown case — committed on the
    server, answer lost — cannot be made safely here; there the slot is spent unused.)"""
    single = _single_database()
    table = TABLE if operation == "acquire" else PAUSE_TABLE
    try:
        session = _scalar(single, "SELECT pg_backend_pid()")
        with (
            fault(database, table, TERMINATE_SELF, at_commit=True),
            database_errors(single) as seen,
        ):
            if operation == "acquire":
                assert acquire(PostgresLinksBudget(single)) == UNAVAILABLE
            else:
                with pytest.raises(ProviderUnavailable) as caught:
                    pause(PostgresLinksBudget(single), 60)
                assert caught.value.reason == PAUSE_UNAVAILABLE
        assert any(state == "57P01" or lost for state, lost in seen)  # admin_shutdown
        assert rows(database) == 0 and pauses(database) == 0  # rolled back on the server
        assert _scalar(single, "SELECT pg_backend_pid()") != session  # a new session
        assert acquire(PostgresLinksBudget(single)) is None  # recovered
    finally:
        single.dispose()
    assert rows(database) == 1


def test_an_unreachable_server_fails_closed(database: Database) -> None:
    """3.3: no server at the address: typed errors without a database detail."""
    down = _unreachable_database()
    try:
        with pytest.raises(ProviderUnavailable) as refused:
            asyncio.run(PostgresLinksBudget(down).acquire(MARKER))
        with pytest.raises(ProviderUnavailable) as unrecorded:
            pause(PostgresLinksBudget(down), 60)
    finally:
        down.dispose()
    assert refused.value.reason == UNAVAILABLE and refused.value.__cause__ is None
    assert unrecorded.value.reason == PAUSE_UNAVAILABLE and unrecorded.value.__cause__ is None
    assert rows(database) == 0 and pauses(database) == 0
    assert acquire(PostgresLinksBudget(database)) is None  # the real server: works


def _terminate_the_waiting_victim(database: Database, timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with database.engine.connect() as connection:
            pid = connection.execute(
                text(
                    "SELECT pid FROM pg_stat_activity WHERE application_name = :name "
                    "AND datname = current_database() AND wait_event_type = 'Lock'"
                ),
                {"name": VICTIM},
            ).scalar_one_or_none()
            if pid is not None:
                assert connection.execute(
                    text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}
                ).scalar_one()
                return
        time.sleep(0.05)
    raise AssertionError("the budget session never waited for the lock")


@pytest.mark.parametrize("operation", ["acquire", "pause"])
def test_a_connection_killed_mid_transaction_fails_closed(
    database: Database, operation: str
) -> None:
    """3.3: the budget's own session is terminated while it waits for the marker lock (a
    test session of this role only): it fails closed at once — not after lock_timeout —
    records nothing, and the budget works again afterwards."""
    victim = _engine_database(f"-c application_name={VICTIM}")
    outcome: dict[str, Any] = {}

    def run() -> None:
        budget = PostgresLinksBudget(victim)
        started = time.monotonic()
        if operation == "acquire":
            outcome["reason"] = acquire(budget)
        else:
            try:
                outcome["reason"] = pause(budget, 60)
            except ProviderUnavailable as exc:
                outcome["reason"] = exc.reason
        outcome["elapsed"] = time.monotonic() - started

    try:
        with held_marker_lock():
            worker = threading.Thread(target=run)
            worker.start()
            _terminate_the_waiting_victim(database)
            worker.join(timeout=30)
            assert not worker.is_alive()
        assert outcome["reason"] == (UNAVAILABLE if operation == "acquire" else PAUSE_UNAVAILABLE)
        assert outcome["elapsed"] < 4.5  # ended by the lost session, not by lock_timeout
        assert rows(database) == 0 and pauses(database) == 0
        assert acquire(PostgresLinksBudget(victim)) is None  # a new session: recovered
    finally:
        victim.dispose()


# --- 10. Service -> PostgresLinksBudget -> Client (MockTransport) ------------
#
# The real PartnerLinksService, PostgresLinksBudget and PartnerLinksClient; only the network
# is replaced (httpx.MockTransport: no request leaves the process). Hosts, trs, marker and
# token are test values. The service is built with the constructor: the factory's own hosts
# (SOURCE_HOSTS) are empty by design, so it could create nothing.

TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
TRS = 4242  # test value
SOURCE_HOST = "www.aviasales.com"  # test value only; not an approved host
PARTNER_HOST = "partner.example"  # test value only
SOURCES = frozenset({SOURCE_HOST})
PARTNERS = frozenset({PARTNER_HOST})
SUB_ID = "telegram_miniapp"


def src(n: int) -> str:
    return f"https://{SOURCE_HOST}/search/ZRH{n % 28 + 1:02d}{n // 28 % 12 + 1:02d}PAR1"


def partner_for(url: str) -> str:
    return f"https://{PARTNER_HOST}/click?u={url.rsplit('/', 1)[1]}"


class Provider:
    """The Links API stand-in: counts POSTs and, for each, the slots already committed in
    PostgreSQL when it arrived (a POST must find its own slot there)."""

    def __init__(self, database: Database) -> None:
        self._database = database
        self._lock = threading.Lock()
        self.posts: list[tuple[str, ...]] = []
        self.slots_seen: list[tuple[int, int]] = []  # (POST number, committed slots)
        self.status = 200
        self.retry_after: str | None = None
        self.fail: set[str] = set()
        self.foreign: set[str] = set()
        self.gate: asyncio.Event | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        urls = tuple(link["url"] for link in json.loads(request.content)["links"])
        with self._lock:
            self.posts.append(urls)
            number = len(self.posts)
        self.slots_seen.append((number, rows(self._database, MARKER)))
        if self.gate is not None:
            await self.gate.wait()
        if self.status != 200:
            headers = {} if self.retry_after is None else {"Retry-After": self.retry_after}
            return httpx.Response(self.status, headers=headers, json={})
        links = []
        for url in urls:
            if url in self.fail:
                links.append({"url": url, "code": "failed", "partner_url": ""})
            elif url in self.foreign:
                links.append({"url": url, "code": "success", "partner_url": "https://x.test/"})
            else:
                links.append({"url": url, "code": "success", "partner_url": partner_for(url)})
        return httpx.Response(200, json={"result": {"links": links}, "code": "success"})

    def every_post_had_its_slot(self) -> bool:
        return all(slots >= number for number, slots in self.slots_seen)


def links_service(
    budget_database: Database,
    provider: Provider,
    *,
    per_minute: int = MINUTE_LIMIT,
    cache: PartnerLinkCache | None = None,
) -> PartnerLinksService:
    client = PartnerLinksClient(
        SecretStr(TOKEN),
        trs=TRS,
        marker=str(MARKER),
        source_hosts=SOURCES,
        partner_hosts=PARTNERS,
        transport=httpx.MockTransport(provider),
    )
    budget = PostgresLinksBudget(budget_database, per_minute=per_minute)
    if cache is None:
        cache = PartnerLinkCache(source_hosts=SOURCES, partner_hosts=PARTNERS)
    return PartnerLinksService(client, budget, cache)


def get_links(service: PartnerLinksService, urls: list[str]) -> Any:
    return service.get_links(urls, sub_id=SUB_ID)


def test_end_to_end_one_slot_one_post_then_the_cache(database: Database) -> None:
    """4.1: one slot, one POST, the result cached; the repeat costs neither."""
    provider = Provider(database)

    async def main() -> tuple[Any, Any]:
        async with links_service(database, provider) as service:
            first = await get_links(service, [src(1)])
            return first, await get_links(service, [src(1)])

    first, repeat = asyncio.run(main())
    assert first == repeat == (CreatedLink(src(1), partner_for(src(1))),)
    assert provider.posts == [(src(1),)] and rows(database) == 1
    assert provider.every_post_had_its_slot()


def test_end_to_end_batches_take_one_slot_per_post(database: Database) -> None:
    """4.2: 1 link = 1 slot, 10 links = 1 slot; 11 links in one call are refused before
    any slot or POST (one call is one request at most), by the service and
    by the client alone."""
    provider = Provider(database)
    eleven = [src(n) for n in range(20, 31)]

    async def main() -> None:
        async with links_service(database, provider) as service:
            await get_links(service, [src(1)])
            assert rows(database) == 1 and len(provider.posts) == 1
            await get_links(service, [src(n) for n in range(2, 12)])
            assert rows(database) == 2 and [len(p) for p in provider.posts] == [1, 10]
            with pytest.raises(PartnerLinkError, match="too_many_links"):
                await get_links(service, eleven)
            assert rows(database) == 2 and [len(p) for p in provider.posts] == [1, 10]
            client = PartnerLinksClient(
                SecretStr(TOKEN),
                trs=TRS,
                marker=str(MARKER),
                source_hosts=SOURCES,
                partner_hosts=PARTNERS,
                transport=httpx.MockTransport(provider),
            )
            async with client:
                with pytest.raises(PartnerLinkError, match="too_many_links"):
                    await client.create_links([src(n) for n in range(40, 51)], sub_id=SUB_ID)

    asyncio.run(main())
    assert len(provider.posts) == 2 and rows(database) == 2
    assert provider.every_post_had_its_slot()


def test_end_to_end_per_link_failures_stay_failures(database: Database) -> None:
    """4.2: a partial answer keeps its per-link refusals (never a success, never cached):
    asking again sends only the failed links, in one POST with one slot."""
    provider = Provider(database)
    provider.fail = {src(2)}
    provider.foreign = {src(3)}
    urls = [src(1), src(2), src(3), src(4)]

    async def main() -> tuple[Any, Any]:
        async with links_service(database, provider) as service:
            first = await get_links(service, urls)
            return first, await get_links(service, urls)

    first, again = asyncio.run(main())
    expected = (
        CreatedLink(src(1), partner_for(src(1))),
        FailedLink(src(2), LINK_FAILED),
        FailedLink(src(3), PARTNER_URL_REJECTED),
        CreatedLink(src(4), partner_for(src(4))),
    )
    assert first == again == expected
    assert provider.posts == [tuple(urls), (src(2), src(3))] and rows(database) == 2


@contextmanager
def _no_change() -> Iterator[None]:
    yield


@pytest.mark.parametrize(
    "case",
    [
        "server_unreachable",
        "paused",
        "database_error",
        "lock_timeout",
        "statement_timeout",
        "commit_outcome_unknown",
        "pause_state_unreadable",
    ],
)
def test_end_to_end_no_post_while_the_budget_says_no_or_is_unknown(
    database: Database, alembic_config: Config, case: str
) -> None:
    """4.3 and 7: whenever the budget refuses, fails or cannot know its outcome, the
    client sends nothing (POST counter 0) and no slot is recorded."""
    config = alembic_config
    provider = Provider(database)
    budget_database = database
    expected = UNAVAILABLE
    situation: Any = _no_change()
    if case == "server_unreachable":
        budget_database = _unreachable_database()
    elif case == "paused":
        pause(PostgresLinksBudget(database), 120)
        expected = PAUSED
    elif case == "database_error":
        situation = fault(database, TABLE, RAISE)
    elif case == "lock_timeout":
        situation = held_marker_lock()
    elif case == "statement_timeout":
        situation = fault(database, TABLE, SLEEP_PAST_THE_TIMEOUT)
    elif case == "commit_outcome_unknown":
        situation = fault(database, TABLE, TERMINATE_SELF, at_commit=True)
    else:
        downgrade(config, "0004")  # the pause table is gone: its state unknown

    async def main() -> ProviderError:
        async with links_service(budget_database, provider) as service:
            with pytest.raises(ProviderError) as caught:
                await get_links(service, [src(1)])
            return caught.value

    try:
        with situation:
            error = asyncio.run(main())
    finally:
        if budget_database is not database:
            budget_database.dispose()
        if case == "pause_state_unreadable":
            upgrade(config, "head")
    assert error.reason == expected
    assert isinstance(error, ProviderRateLimited if case == "paused" else ProviderUnavailable)
    assert provider.posts == [] and rows(database) == 0


def _http_date_in(database: Database, seconds: int) -> str:
    now: datetime = _scalar(database, "SELECT clock_timestamp()")
    return email.utils.format_datetime((now + timedelta(seconds=seconds)).astimezone(UTC), True)


@pytest.mark.parametrize(
    ("retry_after", "low", "high"),
    [
        ("120", 119, 120),  # seconds
        ("in 200 s", 197, 200),  # replaced below by an HTTP-date 200 s ahead
        (None, 59, 60),  # missing: 60 s
        ("soon", 59, 60),  # invalid: 60 s
        ("-5", 59, 60),  # signed: invalid
        ("86400", 899, 900),  # capped at 15 minutes
    ],
)
def test_end_to_end_429_records_the_shared_pause_and_is_never_retried(
    database: Database, retry_after: str | None, low: int, high: int
) -> None:
    """4.4: Client 429 -> LinksRateLimited -> Service -> budget.pause(): one POST, no
    retry; the pause is in PostgreSQL; the next request and every other budget instance
    are refused with links_paused and send nothing."""
    provider = Provider(database)
    provider.status = 429
    provider.retry_after = (
        _http_date_in(database, 200) if retry_after == "in 200 s" else retry_after
    )

    async def main() -> tuple[LinksRateLimited, ProviderRateLimited]:
        async with links_service(database, provider) as service:
            with pytest.raises(LinksRateLimited) as limited:
                await get_links(service, [src(1)])
            with pytest.raises(ProviderRateLimited) as next_one:
                await get_links(service, [src(2)])
            return limited.value, next_one.value

    limited, next_one = asyncio.run(main())
    assert limited.status_code == 429 and low <= (limited.retry_after or 0) <= high
    assert next_one.reason == PAUSED and not isinstance(next_one, LinksRateLimited)
    assert provider.posts == [(src(1),)] and rows(database) == 1  # one slot, no retry
    assert low - 2 <= pause_left(database) <= high
    other = _engine_database()
    try:
        assert acquire(PostgresLinksBudget(other)) == PAUSED  # another instance and engine
    finally:
        other.dispose()
    assert len(provider.posts) == 1 and rows(database) == 1


def test_end_to_end_requests_pass_again_when_the_pause_ends(database: Database) -> None:
    provider = Provider(database)
    provider.status, provider.retry_after = 429, "1"

    async def main() -> Any:
        async with links_service(database, provider) as service:
            with pytest.raises(LinksRateLimited):
                await get_links(service, [src(1)])
            with pytest.raises(ProviderRateLimited) as paused:
                await get_links(service, [src(1)])
            assert paused.value.reason == PAUSED
            await asyncio.sleep(1.3)
            provider.status = 200
            return await get_links(service, [src(1)])

    assert asyncio.run(main()) == (CreatedLink(src(1), partner_for(src(1))),)
    assert len(provider.posts) == 2 and rows(database) == 2


def test_end_to_end_429_without_a_recorded_pause_fails_closed(database: Database) -> None:
    """4.4: the pause cannot be written: links_pause_unavailable, the bare 429 as
    ``__cause__``, no second POST, no pause row."""
    provider = Provider(database)
    provider.status, provider.retry_after = 429, "120"

    async def main() -> ProviderUnavailable:
        async with links_service(database, provider) as service:
            with pytest.raises(ProviderUnavailable) as caught:
                await get_links(service, [src(1)])
            return caught.value

    with fault(database, PAUSE_TABLE, RAISE):
        error = asyncio.run(main())
    assert error.reason == PAUSE_UNAVAILABLE
    cause = error.__cause__
    assert isinstance(cause, LinksRateLimited) and cause.status_code == 429
    assert cause.retry_after is None and cause.retry_after_hint is None
    assert provider.posts == [(src(1),)] and rows(database) == 1 and pauses(database) == 0


def test_end_to_end_parallel_requests_never_post_without_a_slot(database: Database) -> None:
    """4.5: 12 different requests at once against a limit of 5: exactly 5 POSTs, each
    after its own committed slot; the 7 others are refused before any POST."""
    provider = Provider(database)

    async def main() -> list[Any]:
        async with links_service(database, provider, per_minute=5) as service:
            return await asyncio.gather(
                *(get_links(service, [src(n)]) for n in range(12)), return_exceptions=True
            )

    results = asyncio.run(main())
    created = [r for r in results if isinstance(r, tuple)]
    refused = [r for r in results if isinstance(r, ProviderRateLimited)]
    assert len(created) == 5 and len(refused) == 7 and len(results) == 12
    assert all(error.reason == EXHAUSTED for error in refused)
    assert len(provider.posts) == rows(database) == 5 and provider.every_post_had_its_slot()


def test_end_to_end_overlapping_requests_share_one_post(database: Database) -> None:
    """4.5 single-flight: 10 callers of one link while its POST is held: 1 POST, 1 slot."""
    provider = Provider(database)

    async def main() -> list[Any]:
        provider.gate = asyncio.Event()
        async with links_service(database, provider) as service:
            callers = [asyncio.create_task(get_links(service, [src(1)])) for _ in range(10)]
            while not provider.posts:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            provider.gate.set()
            return await asyncio.gather(*callers)

    results = asyncio.run(main())
    assert all(r == (CreatedLink(src(1), partner_for(src(1))),) for r in results)
    assert provider.posts == [(src(1),)] and rows(database) == 1


def test_end_to_end_a_cancelled_waiter_changes_nothing(database: Database) -> None:
    """4.5: a waiting caller is cancelled during the shared POST: only it ends; the POST
    (one slot) completes for the other caller and is cached."""
    provider = Provider(database)

    async def main() -> Any:
        provider.gate = asyncio.Event()
        async with links_service(database, provider) as service:
            owner = asyncio.create_task(get_links(service, [src(1)]))
            waiter = asyncio.create_task(get_links(service, [src(1)]))
            while not provider.posts:
                await asyncio.sleep(0.01)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            provider.gate.set()
            result = await owner
            assert await get_links(service, [src(1)]) == result  # cached
            return result

    assert asyncio.run(main()) == (CreatedLink(src(1), partner_for(src(1))),)
    assert provider.posts == [(src(1),)] and rows(database) == 1


def test_end_to_end_callers_cancelled_during_acquire_spend_one_slot_at_most(
    database: Database,
) -> None:
    """4.5, existing semantics kept: the shared creation is shielded, so cancelling every
    caller while the budget waits for its lock does not stop it — it takes its slot and
    sends exactly one POST with it; never a POST without a slot, never two for one."""
    provider = Provider(database)
    cache = PartnerLinkCache(source_hosts=SOURCES, partner_hosts=PARTNERS)

    async def main() -> None:
        async with links_service(database, provider, cache=cache) as service:
            with held_marker_lock():
                callers = [asyncio.create_task(get_links(service, [src(1)])) for _ in range(3)]
                await asyncio.sleep(0.5)  # the budget waits for the held lock
                for caller in callers:
                    caller.cancel()
                for caller in callers:
                    with pytest.raises(asyncio.CancelledError):
                        await caller
                assert provider.posts == []  # nothing sent while the slot is not granted
            deadline = time.monotonic() + 10
            while cache.in_flight and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert cache.in_flight == 0

    asyncio.run(main())
    assert len(provider.posts) == rows(database) == 1 and provider.every_post_had_its_slot()


def test_end_to_end_services_in_threads_share_one_limit(database: Database) -> None:
    """4.5: four services (own event loop, cache and engine each) in parallel threads, 10
    requests each, limit 15: exactly 15 POSTs, each with its own slot."""
    provider = Provider(database)
    engines = [_engine_database() for _ in range(4)]
    created: list[int] = []
    guard = threading.Lock()

    def work(index: int) -> None:
        async def main() -> int:
            async with links_service(engines[index], provider, per_minute=15) as service:
                done = 0
                for n in range(10):
                    try:
                        await get_links(service, [src(100 + 10 * index + n)])
                        done += 1
                    except ProviderRateLimited as refused:
                        assert refused.reason == EXHAUSTED
                return done

        count = asyncio.run(main())
        with guard:
            created.append(count)

    try:
        _threads(4, work)
    finally:
        for engine in engines:
            engine.dispose()
    assert sum(created) == 15 == len(provider.posts) == rows(database)
    assert provider.every_post_had_its_slot()
