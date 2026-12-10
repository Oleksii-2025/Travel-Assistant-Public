"""Shared OJP request budget against a real, disposable PostgreSQL.

Skipped unless ``TEST_DATABASE_URL`` points to a throwaway database (its schema is
dropped and recreated by the migrations). These are the only tests that prove the
guarantees across connections and processes: advisory lock, database clock, journal
surviving restarts. Small limits keep them fast; the window logic is the same.
"""

from __future__ import annotations

import asyncio
import io
import logging
import multiprocessing
import os
import threading
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import make_url, text

from app.core.config import get_settings, load_settings
from app.core.errors import ProviderRateLimited, ProviderUnavailable
from app.db import Database
from app.modules.trains.budget import OjpRequestLog, PostgresOjpBudget
from app.modules.trains.service import TrainsService
from tests.fakes import FAKE_OJP_REQUESTOR_REF, FAKE_SECRETS

pytestmark = pytest.mark.integration

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
BACKEND_DIR = Path(__file__).resolve().parents[2]

if not TEST_DATABASE_URL:
    pytest.skip("TEST_DATABASE_URL is not set", allow_module_level=True)


def _database() -> Database:
    assert TEST_DATABASE_URL is not None
    return Database.from_settings(load_settings(_env_file=None, database_url=TEST_DATABASE_URL))


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[Database]:
    assert TEST_DATABASE_URL is not None
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    get_settings.cache_clear()
    config = Config(str(BACKEND_DIR / "alembic.ini"), stdout=io.StringIO())
    config.attributes["configure_logger"] = False
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    db = _database()
    yield db
    db.dispose()
    command.downgrade(config, "base")


def acquire(budget: PostgresOjpBudget) -> str | None:
    """``None`` if allowed, else the refusal reason."""
    try:
        asyncio.run(budget.acquire())
    except ProviderRateLimited as exc:
        return exc.reason
    return None


def rows(database: Database) -> int:
    with database.engine.connect() as connection:
        return int(connection.execute(text("SELECT count(*) FROM ojp_request_log")).scalar_one())


def backdate(database: Database, count: int, age: str) -> None:
    """Insert ``count`` journal rows ``age`` (an SQL interval) before the database time."""
    with database.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO ojp_request_log (requested_at) "
                "SELECT clock_timestamp() - CAST(:age AS interval) FROM generate_series(1, :n)"
            ),
            {"age": age, "n": count},
        )


def test_journal_and_limit(database: Database) -> None:
    budget = PostgresOjpBudget(database, per_minute=3, per_day=100)
    assert [acquire(budget) for _ in range(5)] == [
        None,
        None,
        None,
        "budget_minute",
        "budget_minute",
    ]
    assert rows(database) == 3  # refused requests are not journaled


def test_shared_between_instances_and_restarts(database: Database) -> None:
    first = PostgresOjpBudget(database, per_minute=4, per_day=100)
    assert acquire(first) is None and acquire(first) is None
    other_engine = _database()  # another "process": its own engine and pool
    try:
        second = PostgresOjpBudget(other_engine, per_minute=4, per_day=100)
        assert acquire(second) is None and acquire(second) is None
        assert acquire(second) == "budget_minute"
    finally:
        other_engine.dispose()
    restarted_engine = _database()  # "restart": nothing in memory survives
    try:
        restarted = PostgresOjpBudget(restarted_engine, per_minute=4, per_day=100)
        assert acquire(restarted) == "budget_minute"
    finally:
        restarted_engine.dispose()


def test_parallel_threads_never_exceed_the_limit(database: Database) -> None:
    budget = PostgresOjpBudget(database, per_minute=7, per_day=100)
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
        budget = PostgresOjpBudget(db, per_minute=9, per_day=100)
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
    budget = PostgresOjpBudget(database, per_minute=3, per_day=100)
    backdate(database, 3, "61 seconds")  # outside the minute
    assert acquire(budget) is None
    backdate(database, 2, "50 seconds")  # now 3 inside the minute, oldest 50 s ago
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(budget.acquire())
    assert caught.value.reason == "budget_minute"
    assert 9 <= (caught.value.retry_after or 0) <= 11


def test_day_window_slides_and_old_rows_are_deleted(database: Database) -> None:
    budget = PostgresOjpBudget(database, per_minute=100, per_day=3)
    backdate(database, 5, "24 hours 1 second")  # outside the day: deleted on next acquire
    backdate(database, 3, "23 hours 59 minutes")
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(budget.acquire())
    assert caught.value.reason == "budget_day"
    assert 55 <= (caught.value.retry_after or 0) <= 61
    assert rows(database) == 3


def test_database_clock_is_used(database: Database) -> None:
    budget = PostgresOjpBudget(database, per_minute=100, per_day=100)
    assert acquire(budget) is None
    with database.engine.connect() as connection:
        skew = connection.execute(
            text(
                "SELECT abs(extract(epoch FROM clock_timestamp() - max(requested_at))) "
                "FROM ojp_request_log"
            )
        ).scalar_one()
    assert float(skew) < 5


def test_sql_error_after_connecting_fails_closed(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """PostgreSQL is reachable, but the budget SQL fails (its table is gone): the service
    raises ``budget_unavailable``, OJP gets nothing, nothing about the database leaks."""
    assert TEST_DATABASE_URL is not None
    caplog.set_level(logging.DEBUG)
    query = "Zürich Altstetten user-query-0042"  # user data that must not be logged
    sent: list[httpx.Request] = []

    def ojp(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not run
        sent.append(request)
        return httpx.Response(500)

    settings = load_settings(
        _env_file=None,
        database_url=TEST_DATABASE_URL,
        ojp_api_key=FAKE_SECRETS["ojp_api_key"],
        ojp_requestor_ref=FAKE_OJP_REQUESTOR_REF,
    )

    async def search() -> None:
        service = TrainsService.from_settings(
            settings, database, transport=httpx.MockTransport(ojp)
        )
        assert service is not None
        async with service:
            await service.search_stations(query, language="de")

    with database.engine.begin() as connection:  # only in the disposable test database
        connection.execute(text("DROP TABLE ojp_request_log"))
    try:
        with pytest.raises(ProviderUnavailable) as caught:
            asyncio.run(search())
    finally:  # back to the migrated schema, so the fixture can downgrade it
        OjpRequestLog.__table__.create(database.engine)

    error = caught.value
    assert (error.provider, error.reason) == ("ojp", "budget_unavailable")
    assert error.__cause__ is None and error.__suppress_context__
    assert sent == []  # fail closed: no request reached OJP
    url = make_url(TEST_DATABASE_URL)
    secrets = [TEST_DATABASE_URL, url.password, url.username, url.host, query, "ojp_request_log"]
    for leaked in (str(error), repr(error), caplog.text):
        for secret in secrets:
            if secret:
                assert str(secret) not in leaked
    assert "budget unavailable: ProgrammingError" in caplog.text  # class name only
