"""The real ``Database.ping`` against local endpoints that are not PostgreSQL.

No database server is needed:
* a closed port -> the driver fails to connect;
* a socket that accepts TCP but never answers -> only our timeout can end the probe.

Each test runs on every event loop Uvicorn can use on this platform, including the
Windows ``ProactorEventLoop`` that broke async psycopg.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import sys
import time
from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.core.config import load_settings
from app.db import Database
from app.main import create_app
from tests.fakes import FAKE_DB_PASSWORD

LOOP_FACTORIES: dict[str, Callable[[], asyncio.AbstractEventLoop]] = {
    "selector": asyncio.SelectorEventLoop,
}
if sys.platform == "win32":
    LOOP_FACTORIES["proactor"] = asyncio.ProactorEventLoop


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def silent_server() -> Iterator[int]:
    """Accepts TCP connections (via the backlog) but never sends a byte."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        yield int(sock.getsockname()[1])


def _database(port: int, connect_timeout: int = 10) -> Database:
    settings = load_settings(
        _env_file=None,
        app_env="test",
        database_url=f"postgresql://probe_user:{FAKE_DB_PASSWORD}@127.0.0.1:{port}/probe_db",
        db_connect_timeout=connect_timeout,
    )
    return Database.from_settings(settings)


@pytest.mark.parametrize("loop_name", sorted(LOOP_FACTORIES))
def test_ping_failure_is_a_driver_error_on_every_loop(loop_name: str) -> None:
    database = _database(_closed_port(), connect_timeout=2)
    try:
        with pytest.raises(OperationalError) as exc_info:
            asyncio.run(database.ping(10), loop_factory=LOOP_FACTORIES[loop_name])
        # Not psycopg's "cannot use the 'ProactorEventLoop'" InterfaceError.
        assert "ProactorEventLoop" not in str(exc_info.value)
    finally:
        database.dispose()


@pytest.mark.parametrize("loop_name", sorted(LOOP_FACTORIES))
def test_ping_timeout_is_enforced_on_every_loop(loop_name: str, silent_server: int) -> None:
    # connect_timeout (10 s) is far longer than the probe timeout: only ping() ends it.
    database = _database(silent_server, connect_timeout=10)

    async def two_concurrent_pings() -> list[BaseException | None]:
        return await asyncio.gather(database.ping(0.5), database.ping(0.5), return_exceptions=True)

    try:
        started = time.monotonic()
        results = asyncio.run(two_concurrent_pings(), loop_factory=LOOP_FACTORIES[loop_name])
        elapsed = time.monotonic() - started
    finally:
        database.dispose()

    assert all(isinstance(result, TimeoutError) for result in results)
    assert elapsed < 3.0


def test_ready_endpoint_times_out_on_hung_server(
    silent_server: int, caplog: pytest.LogCaptureFixture
) -> None:
    settings = load_settings(
        _env_file=None,
        app_env="test",
        database_url=f"postgresql://probe_user:{FAKE_DB_PASSWORD}@127.0.0.1:{silent_server}/db",
        db_connect_timeout=10,
        ready_check_timeout=0.5,
    )
    with caplog.at_level(logging.WARNING), TestClient(create_app(settings)) as client:
        started = time.monotonic()
        response = client.get("/ready")
        elapsed = time.monotonic() - started

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "checks": {"database": "unavailable", "places": "ok"},
    }
    assert elapsed < 3.0
    assert "did not answer" in caplog.text
    for text in (response.text, caplog.text):
        assert FAKE_DB_PASSWORD not in text
        assert "probe_user" not in text
        assert str(silent_server) not in response.text
