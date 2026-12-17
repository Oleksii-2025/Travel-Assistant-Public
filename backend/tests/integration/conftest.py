"""Every integration test first proves the database is disposable (``guard.py``).

The check runs once per session, before any test, over a read-only connection; any
refusal stops the whole run with exit code 3 before a migration can run. Migrations get
their Alembic config only from the ``alembic_config`` fixture (``alembic_guard.py``),
and every migration through ``alembic_guard.upgrade`` / ``downgrade``, which repeat the
whole check over a new read-only connection before each migration.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from alembic.config import Config

from app.core.config import get_settings
from tests.integration.alembic_guard import guarded_alembic_config, mark_verified
from tests.integration.guard import DISPOSABLE_ENV, NotDisposableError, verify_database


@pytest.fixture(scope="session", autouse=True)
def _disposable_database_only() -> Iterator[None]:
    test_url = os.environ.get("TEST_DATABASE_URL")
    if not test_url:
        yield  # every integration module skips itself without TEST_DATABASE_URL
        return
    app_url = os.environ.get("DATABASE_URL")
    try:
        verify_database(test_url, os.environ.get(DISPOSABLE_ENV), app_url, os.environ)
    except NotDisposableError as exc:
        pytest.exit(f"Integration tests refused: {exc}", returncode=3)
    except Exception as exc:  # noqa: BLE001 - class name only, never the URL
        pytest.exit(f"Integration tests refused: cannot check ({type(exc).__name__})", 3)
    mark_verified(test_url, app_url)
    yield


@pytest.fixture
def alembic_config(monkeypatch: pytest.MonkeyPatch) -> Config:
    """Alembic config for the checked test database; the only one integration tests use."""
    test_url = os.environ.get("TEST_DATABASE_URL")
    if not test_url:
        pytest.skip("TEST_DATABASE_URL is not set")
    monkeypatch.setenv("DATABASE_URL", test_url)  # migrations/env.py reads the settings
    get_settings.cache_clear()
    return guarded_alembic_config()
