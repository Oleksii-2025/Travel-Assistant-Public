"""Tests against a real, disposable PostgreSQL.

Skipped unless ``TEST_DATABASE_URL`` points to a throwaway database, e.g. the
``db`` service of docker-compose. These tests DROP and recreate the schema of
that database — never point it at data you want to keep.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from app.core.config import load_settings
from app.db.url import to_sqlalchemy_url
from app.main import create_app
from tests.integration.alembic_guard import downgrade, upgrade

pytestmark = pytest.mark.integration

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

if not TEST_DATABASE_URL:
    pytest.skip("TEST_DATABASE_URL is not set", allow_module_level=True)


@pytest.fixture
def migrated(alembic_config: Config) -> Iterator[str]:
    assert TEST_DATABASE_URL is not None
    config = alembic_config
    downgrade(config, "base")
    upgrade(config, "head")
    yield TEST_DATABASE_URL
    downgrade(config, "base")


def test_upgrade_creates_users_table(migrated: str) -> None:
    engine = create_engine(to_sqlalchemy_url(migrated))
    try:
        assert "users" in inspect(engine).get_table_names()
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO users (telegram_user_id) VALUES (42)"))
            row = connection.execute(text("SELECT language, settings FROM users")).one()
        assert row.language == "en"
        assert row.settings == {}
    finally:
        engine.dispose()


def test_ready_ok_with_real_database(migrated: str) -> None:
    settings = load_settings(_env_file=None, app_env="test", database_url=migrated)
    with TestClient(create_app(settings)) as client:
        response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {"database": "ok", "places": "ok"}}
