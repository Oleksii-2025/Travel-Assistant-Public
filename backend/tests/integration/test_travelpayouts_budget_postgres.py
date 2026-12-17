"""Shared Travelpayouts request budget against a real, disposable PostgreSQL.

Skipped unless
``TEST_DATABASE_URL`` points to a throwaway database protected by ``guard.py`` (its schema
is dropped and recreated by the migrations, 0003 included). These are the only tests that
prove the guarantees across connections and processes: advisory lock, database clock,
journal and pause surviving restarts, migration 0003 applying and reverting. Small limits
keep them fast; the window logic is the same as for 240 per 60 s. Also covered: the
advisory lock against another connection, the bounded lock wait, the client's 429 path
(pause visible to another engine, HTTP-date against the database clock, a repeated 429
never shortening the pause), the pause write failing closed, and the full 240 window.
Run them only with ``tests/integration/run_travelpayouts_budget.ps1`` (read-only checks
before and after).
"""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import os
import threading
from collections.abc import Iterator
from datetime import UTC, date, timedelta
from email.utils import format_datetime

import httpx
import pytest
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import inspect, make_url, text

from app.core.config import load_settings
from app.core.errors import ProviderRateLimited, ProviderUnavailable
from app.db import Database
from app.modules.flights.budget import (
    MINUTE_LIMIT,
    TRAVELPAYOUTS_BUDGET_LOCK_ID,
    PostgresTravelpayoutsBudget,
    TravelpayoutsRequestLog,
)
from app.modules.flights.client import TravelpayoutsClient
from app.modules.flights.schemas import MonthMatrixQuery
from app.modules.flights.service import FlightsService
from tests.fakes import FAKE_SECRETS
from tests.integration.alembic_guard import downgrade, upgrade

pytestmark = pytest.mark.integration

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

if not TEST_DATABASE_URL:
    pytest.skip("TEST_DATABASE_URL is not set", allow_module_level=True)


def _database() -> Database:
    assert TEST_DATABASE_URL is not None
    return Database.from_settings(load_settings(_env_file=None, database_url=TEST_DATABASE_URL))


@pytest.fixture
def database(alembic_config: Config) -> Iterator[Database]:
    assert TEST_DATABASE_URL is not None
    config = alembic_config
    downgrade(config, "base")
    upgrade(config, "head")
    db = _database()
    yield db
    db.dispose()
    downgrade(config, "base")


def acquire(budget: PostgresTravelpayoutsBudget) -> str | None:
    """``None`` if allowed, else the refusal reason."""
    try:
        asyncio.run(budget.acquire())
    except ProviderRateLimited as exc:
        return exc.reason
    return None


def rows(database: Database) -> int:
    with database.engine.connect() as connection:
        return int(
            connection.execute(text("SELECT count(*) FROM travelpayouts_request_log")).scalar_one()
        )


def backdate(database: Database, count: int, age: str) -> None:
    """Insert ``count`` journal rows ``age`` (an SQL interval) before the database time."""
    with database.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO travelpayouts_request_log (requested_at) "
                "SELECT clock_timestamp() - CAST(:age AS interval) FROM generate_series(1, :n)"
            ),
            {"age": age, "n": count},
        )


def test_migration_0003_up_and_down(database: Database, alembic_config: Config) -> None:
    tables = set(inspect(database.engine).get_table_names())
    assert {"travelpayouts_request_log", "travelpayouts_pause"} <= tables
    config = alembic_config
    downgrade(config, "0002")
    after = set(inspect(database.engine).get_table_names())
    assert "travelpayouts_request_log" not in after and "travelpayouts_pause" not in after
    assert {"users", "ojp_request_log"} <= after  # existing tables untouched
    upgrade(config, "head")


def test_pause_table_holds_one_row_only(database: Database) -> None:
    with pytest.raises(Exception, match="single_row"), database.engine.begin() as connection:
        connection.execute(
            text("INSERT INTO travelpayouts_pause (id, paused_until) VALUES (2, now())")
        )


def test_journal_and_limit(database: Database) -> None:
    budget = PostgresTravelpayoutsBudget(database, per_minute=3)
    assert [acquire(budget) for _ in range(5)] == [
        None,
        None,
        None,
        "budget_minute",
        "budget_minute",
    ]
    assert rows(database) == 3  # refused requests are not journaled


def test_shared_between_instances_and_restarts(database: Database) -> None:
    first = PostgresTravelpayoutsBudget(database, per_minute=4)
    assert acquire(first) is None and acquire(first) is None
    other_engine = _database()  # another "process": its own engine and pool
    try:
        second = PostgresTravelpayoutsBudget(other_engine, per_minute=4)
        assert acquire(second) is None and acquire(second) is None
        assert acquire(second) == "budget_minute"
    finally:
        other_engine.dispose()
    restarted_engine = _database()  # "restart": nothing in memory survives
    try:
        restarted = PostgresTravelpayoutsBudget(restarted_engine, per_minute=4)
        assert acquire(restarted) == "budget_minute"
    finally:
        restarted_engine.dispose()


def test_parallel_threads_never_exceed_the_limit(database: Database) -> None:
    budget = PostgresTravelpayoutsBudget(database, per_minute=7)
    results: list[str | None] = []
    lock = threading.Lock()

    def worker() -> None:
        outcome = acquire(budget)
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(30)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(None) == 7 and rows(database) == 7


def _process_worker(attempts: int, queue: multiprocessing.Queue[int]) -> None:
    db = _database()
    try:
        budget = PostgresTravelpayoutsBudget(db, per_minute=9)
        queue.put(sum(acquire(budget) is None for _ in range(attempts)))
    finally:
        db.dispose()


def test_parallel_processes_never_exceed_the_limit(database: Database) -> None:
    context = multiprocessing.get_context("spawn")
    queue: multiprocessing.Queue[int] = context.Queue()
    processes = [context.Process(target=_process_worker, args=(6, queue)) for _ in range(4)]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=120)
        assert process.exitcode == 0
    allowed = sum(queue.get(timeout=5) for _ in processes)
    assert allowed == 9 and rows(database) == 9  # 24 attempts, one shared limit


def test_minute_window_slides(database: Database) -> None:
    budget = PostgresTravelpayoutsBudget(database, per_minute=3)
    backdate(database, 3, "61 seconds")  # outside the minute: deleted
    assert acquire(budget) is None
    backdate(database, 2, "50 seconds")  # now 3 inside the minute, oldest 50 s ago
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(budget.acquire())
    assert caught.value.reason == "budget_minute"
    assert 9 <= (caught.value.retry_after or 0) <= 11
    assert rows(database) == 3


def test_shared_pause_stops_other_processes(database: Database) -> None:
    first = PostgresTravelpayoutsBudget(database)
    asyncio.run(first.pause(30))
    asyncio.run(first.pause(5))  # never shortens the longer pause
    other_engine = _database()
    try:
        other = PostgresTravelpayoutsBudget(other_engine)
        with pytest.raises(ProviderRateLimited) as caught:
            asyncio.run(other.acquire())
        assert caught.value.reason == "provider_paused"
        assert 28 <= (caught.value.retry_after or 0) <= 30
    finally:
        other_engine.dispose()
    assert rows(database) == 0
    with database.engine.begin() as connection:  # the pause has ended
        connection.execute(
            text("UPDATE travelpayouts_pause SET paused_until = clock_timestamp() - interval '1s'")
        )
    assert acquire(first) is None


def test_database_clock_is_used(database: Database) -> None:
    budget = PostgresTravelpayoutsBudget(database)
    assert acquire(budget) is None
    with database.engine.connect() as connection:
        skew = connection.execute(
            text(
                "SELECT abs(extract(epoch FROM clock_timestamp() - max(requested_at))) "
                "FROM travelpayouts_request_log"
            )
        ).scalar_one()
    assert float(skew) < 5


def test_sql_error_after_connecting_fails_closed(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """PostgreSQL is reachable, but the budget SQL fails (its table is gone): the service
    raises ``budget_unavailable``, Travelpayouts gets nothing, nothing leaks."""
    assert TEST_DATABASE_URL is not None
    caplog.set_level(logging.DEBUG)
    sent: list[httpx.Request] = []

    def provider(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not run
        sent.append(request)
        return httpx.Response(500)

    settings = load_settings(
        _env_file=None,
        database_url=TEST_DATABASE_URL,
        travelpayouts_api_token=FAKE_SECRETS["travelpayouts_api_token"],
        travelpayouts_market="ch",
    )
    query = MonthMatrixQuery(
        origin="ZRH",
        destination="PAR",
        month=date(2027, 1, 1),
        currency="CHF",
        one_way=True,
        limit=31,
    )

    async def search() -> None:
        service = FlightsService.from_settings(
            settings, database, transport=httpx.MockTransport(provider)
        )
        assert service is not None
        async with service:
            await service._month_matrix(query)

    with database.engine.begin() as connection:  # only in the disposable test database
        connection.execute(text("DROP TABLE travelpayouts_request_log"))
    try:
        with pytest.raises(ProviderUnavailable) as caught:
            asyncio.run(search())
    finally:  # back to the migrated schema, so the fixture can downgrade it
        TravelpayoutsRequestLog.__table__.create(database.engine)

    error = caught.value
    assert (error.provider, error.reason) == ("travelpayouts", "budget_unavailable")
    assert error.__cause__ is None and error.__suppress_context__
    assert sent == []  # fail closed: no request reached Travelpayouts
    url = make_url(TEST_DATABASE_URL)
    secrets = [
        TEST_DATABASE_URL,
        url.password,
        url.username,
        url.host,
        FAKE_SECRETS["travelpayouts_api_token"],
        "travelpayouts_request_log",
    ]
    for leaked in (str(error), repr(error), caplog.text):
        for secret in secrets:
            if secret:
                assert str(secret) not in leaked
    assert "budget unavailable: ProgrammingError" in caplog.text  # class name only


# --- lock, the client's 429 path and pause failures on real PostgreSQL ------


def _client(database: Database, handler: object) -> TravelpayoutsClient:
    return TravelpayoutsClient(
        SecretStr(FAKE_SECRETS["travelpayouts_api_token"]),
        market="ch",
        budget=PostgresTravelpayoutsBudget(database),
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
    )


def _query() -> MonthMatrixQuery:
    return MonthMatrixQuery(
        origin="ZRH",
        destination="PAR",
        month=date(2027, 1, 1),
        currency="CHF",
        one_way=True,
        limit=31,
    )


def _send(client: TravelpayoutsClient) -> BaseException | None:
    async def main() -> BaseException | None:
        async with client:
            try:
                await client.month_matrix(_query())
            except Exception as exc:  # noqa: BLE001 - returned for the assertions
                return exc
        return None

    return asyncio.run(main())


def _paused_left(database: Database) -> float | None:
    with database.engine.connect() as connection:
        left = connection.execute(
            text(
                "SELECT extract(epoch FROM paused_until - clock_timestamp()) "
                "FROM travelpayouts_pause WHERE id = 1"
            )
        ).scalar_one_or_none()
    return None if left is None else float(left)


def test_advisory_lock_serializes_other_connections(database: Database) -> None:
    """While another connection holds the budget's advisory lock, ``acquire`` waits; it
    goes on as soon as that transaction ends."""
    done = threading.Event()
    outcome: list[str | None] = []
    other = _database()
    try:
        with other.engine.connect() as holder:
            transaction = holder.begin()
            holder.execute(
                text("SELECT pg_advisory_xact_lock(:key)"), {"key": TRAVELPAYOUTS_BUDGET_LOCK_ID}
            )

            def work() -> None:
                outcome.append(acquire(PostgresTravelpayoutsBudget(database)))
                done.set()

            worker = threading.Thread(target=work)
            worker.start()
            assert not done.wait(1.5)  # blocked by the lock of the other connection
            assert rows(database) == 0
            transaction.commit()  # releases the transaction-level lock
            assert done.wait(10)
            worker.join()
    finally:
        other.dispose()
    assert outcome == [None] and rows(database) == 1


def test_lock_wait_is_bounded_and_fails_closed(database: Database) -> None:
    """A lock held longer than ``lock_timeout`` (5 s) → ``budget_unavailable``, nothing
    journaled."""
    other = _database()
    try:
        with other.engine.connect() as holder:
            transaction = holder.begin()
            holder.execute(
                text("SELECT pg_advisory_xact_lock(:key)"), {"key": TRAVELPAYOUTS_BUDGET_LOCK_ID}
            )
            with pytest.raises(ProviderUnavailable) as caught:
                asyncio.run(PostgresTravelpayoutsBudget(database).acquire())
            transaction.rollback()
    finally:
        other.dispose()
    assert caught.value.reason == "budget_unavailable" and rows(database) == 0


def test_client_429_records_a_pause_seen_by_another_connection(database: Database) -> None:
    sent: list[httpx.Request] = []

    def limited(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(429, headers={"Retry-After": "40"})

    error = _send(_client(database, limited))
    assert isinstance(error, ProviderRateLimited) and error.retry_after == 40
    assert len(sent) == 1  # never retried
    other = _database()  # another process: its own engine
    try:
        left = _paused_left(other)
        assert left is not None and 38 <= left <= 40
        refused = _send(_client(other, limited))
        assert isinstance(refused, ProviderRateLimited) and refused.reason == "provider_paused"
    finally:
        other.dispose()
    assert len(sent) == 1 and rows(database) == 1


def test_http_date_retry_after_uses_the_database_clock(database: Database) -> None:
    with database.engine.connect() as connection:
        now = connection.execute(text("SELECT clock_timestamp()")).scalar_one()
    # The driver returns the session's time zone; an HTTP-date is GMT (usegmt needs UTC).
    target = format_datetime((now + timedelta(seconds=30)).astimezone(UTC), usegmt=True)

    def limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": target})

    error = _send(_client(database, limited))
    assert isinstance(error, ProviderRateLimited)
    assert error.retry_after is not None and 28 <= error.retry_after <= 31


def test_repeated_429_keeps_the_longer_pause(database: Database) -> None:
    def limited(seconds: str) -> object:
        return lambda request: httpx.Response(429, headers={"Retry-After": seconds})

    first = _send(_client(database, limited("50")))
    second = _send(_client(database, limited("2")))
    assert isinstance(first, ProviderRateLimited) and isinstance(second, ProviderRateLimited)
    assert second.retry_after is not None and second.retry_after >= 48
    left = _paused_left(database)
    assert left is not None and left > 45


# A temporary constraint that makes every write of the pause fail (test only).
BLOCK_PAUSE_WRITE = "ck_test_block_pause_write"
ADD_BLOCK = (
    f"ALTER TABLE travelpayouts_pause ADD CONSTRAINT {BLOCK_PAUSE_WRITE} CHECK (false) NOT VALID"
)
DROP_BLOCK = f"ALTER TABLE travelpayouts_pause DROP CONSTRAINT IF EXISTS {BLOCK_PAUSE_WRITE}"


def _scalar(database: Database, sql: str, **params: object) -> object:
    with database.engine.connect() as connection:
        return connection.execute(text(sql), params).scalar_one()


def test_pause_write_failure_fails_closed(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """Writing the pause fails (a temporary ``CHECK (false) NOT VALID`` constraint, only in
    this disposable database; reading the table still works, so the request is sent): the
    429 becomes ``pause_unavailable``, nothing is retried, nothing leaks. The constraint is
    added and dropped in their own committed transactions, never while the budget's
    transaction is open, and it is always dropped."""
    assert TEST_DATABASE_URL is not None
    caplog.set_level(logging.DEBUG)
    sent: list[httpx.Request] = []

    def limited(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(429, headers={"Retry-After": "30"})

    with database.engine.begin() as connection:
        connection.execute(text(ADD_BLOCK))
    try:
        assert _scalar(database, "SELECT count(*) FROM travelpayouts_pause") == 0  # readable
        error = _send(_client(database, limited))
    finally:
        with database.engine.begin() as connection:
            connection.execute(text(DROP_BLOCK))
    # No temporary object is left, and the failed write left no row.
    leftover = "SELECT count(*) FROM pg_constraint WHERE conname = :name"
    assert _scalar(database, leftover, name=BLOCK_PAUSE_WRITE) == 0
    assert _scalar(database, "SELECT count(*) FROM travelpayouts_pause") == 0
    assert isinstance(error, ProviderUnavailable) and not isinstance(error, ProviderRateLimited)
    assert error.reason == "pause_unavailable" and len(sent) == 1
    url = make_url(TEST_DATABASE_URL)
    for secret in (TEST_DATABASE_URL, url.password, FAKE_SECRETS["travelpayouts_api_token"]):
        if secret:
            assert str(secret) not in caplog.text and str(secret) not in repr(error)

    # The database is back: the budget and the pause work again.
    def ok(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"success": True, "data": [], "currency": "chf"})

    assert _send(_client(database, ok)) is None and len(sent) == 2


def test_exhausted_budget_sends_nothing(database: Database) -> None:
    backdate(database, MINUTE_LIMIT, "1 second")  # the whole real window, 240
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not run
        sent.append(request)
        return httpx.Response(200)

    error = _send(_client(database, handler))
    assert isinstance(error, ProviderRateLimited) and error.reason == "budget_minute"
    assert error.retry_after is not None and 58 <= error.retry_after <= 60
    assert sent == [] and rows(database) == MINUTE_LIMIT
