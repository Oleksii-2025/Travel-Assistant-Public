from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, load_settings
from app.main import create_app
from tests.fakes import FAKE_DB_PASSWORD, FAKE_SECRETS

READY_PATHS = ["/ready", "/api/v1/ready"]
LEAKED_DETAIL = (
    f"connection to db.internal.example port 5432 failed: password {FAKE_DB_PASSWORD} "
    "for user secret_user rejected, C:\\internal\\path"
)


class FakeDatabase:
    def __init__(self, error: BaseException | None = None, delay: float = 0.0) -> None:
        self.error = error
        self.delay = delay
        self.calls: list[float] = []

    async def ping(self, timeout: float) -> None:
        self.calls.append(timeout)
        async with asyncio.timeout(timeout):
            if self.delay:
                await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error


def _client(settings: Settings, database: FakeDatabase | None) -> TestClient:
    return TestClient(create_app(settings, database=database), raise_server_exceptions=False)


def _assert_no_leak(text: str) -> None:
    for secret in FAKE_SECRETS.values():
        assert secret not in text
    for forbidden in ("db.internal", "secret_user", "5432", "password", "\\", "Error"):
        assert forbidden not in text


@pytest.mark.parametrize("path", READY_PATHS)
def test_ready_ok_when_database_answers(settings: Settings, path: str) -> None:
    database = FakeDatabase()
    with _client(settings, database) as client:
        response = client.get(path)

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {"database": "ok", "places": "ok"}}
    assert response.headers["cache-control"] == "no-store"
    assert database.calls == [settings.ready_check_timeout]


@pytest.mark.parametrize("path", READY_PATHS)
def test_ready_503_when_database_fails_without_leaking(
    settings: Settings, path: str, caplog: pytest.LogCaptureFixture
) -> None:
    database = FakeDatabase(error=ConnectionRefusedError(LEAKED_DETAIL))
    with caplog.at_level(logging.WARNING), _client(settings, database) as client:
        response = client.get(path)

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "checks": {"database": "unavailable", "places": "ok"},
    }
    _assert_no_leak(response.text)
    # The log names the failure class only, never the driver message.
    assert "ConnectionRefusedError" in caplog.text
    assert LEAKED_DETAIL not in caplog.text
    assert FAKE_DB_PASSWORD not in caplog.text


def test_ready_respects_timeout(caplog: pytest.LogCaptureFixture) -> None:
    settings = load_settings(_env_file=None, app_env="test", ready_check_timeout=0.2)
    database = FakeDatabase(delay=5.0)

    with caplog.at_level(logging.WARNING), _client(settings, database) as client:
        started = time.monotonic()
        response = client.get("/ready")
        elapsed = time.monotonic() - started

    assert response.status_code == 503
    assert response.json()["checks"]["database"] == "unavailable"
    assert elapsed < 2.0
    assert "did not answer" in caplog.text


def test_ready_503_when_database_not_configured() -> None:
    settings = load_settings(_env_file=None, app_env="test")
    assert settings.database_url is None

    with _client(settings, None) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "checks": {"database": "not_configured", "places": "ok"},
    }


def _settings_with_catalog(path: Path) -> Settings:
    return load_settings(
        _env_file=None, app_env="test", places_catalog_path=str(path), **FAKE_SECRETS
    )


@pytest.mark.parametrize("path", READY_PATHS)
def test_ready_ok_with_the_real_catalog_loaded(settings: Settings, path: str) -> None:
    app = create_app(settings, database=FakeDatabase())
    with TestClient(app) as client:
        response = client.get(path)

    assert app.state.places is not None
    assert response.status_code == 200
    assert response.json()["checks"] == {"database": "ok", "places": "ok"}


@pytest.mark.parametrize(
    "content",
    [None, b"", b"{broken", b"\xff\xfe", json.dumps({"schema_version": 4}).encode()],
    ids=["missing", "empty", "broken-json", "not-utf8", "invalid-catalog"],
)
@pytest.mark.parametrize("path", READY_PATHS)
def test_ready_503_when_the_catalog_is_missing_or_corrupted(
    tmp_path: Path, path: str, content: bytes | None
) -> None:
    catalog = tmp_path / "places.json"
    if content is not None:
        catalog.write_bytes(content)
    database = FakeDatabase()
    with _client(_settings_with_catalog(catalog), database) as client:
        response = client.get(path)
        health = client.get(path.replace("ready", "health"))

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "checks": {"database": "ok", "places": "unavailable"},
    }
    assert response.headers["cache-control"] == "no-store"
    assert str(tmp_path) not in response.text
    assert len(database.calls) == 1  # the database is still checked
    assert health.status_code == 200
    assert health.json()["status"] == "ok"


def test_ready_reports_both_failures(tmp_path: Path) -> None:
    database = FakeDatabase(error=ConnectionRefusedError("down"))
    with _client(_settings_with_catalog(tmp_path / "missing.json"), database) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"] == {"database": "unavailable", "places": "unavailable"}


def test_health_does_not_depend_on_database(settings: Settings) -> None:
    database = FakeDatabase(error=RuntimeError("down"))
    with _client(settings, database) as client:
        assert client.get("/health").status_code == 200
    assert database.calls == []


def test_ready_is_get_only(settings: Settings) -> None:
    with _client(settings, FakeDatabase()) as client:
        assert client.post("/ready").status_code == 405


def test_app_starts_with_unreachable_database_url() -> None:
    # Engine creation is lazy: an unreachable host must not prevent startup.
    settings = load_settings(
        _env_file=None,
        app_env="test",
        database_url="postgresql://u:p@127.0.0.1:1/db",
        ready_check_timeout=5,
        db_connect_timeout=2,
    )
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        assert client.get("/health").status_code == 200
        response = client.get("/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["database"] == "unavailable"
