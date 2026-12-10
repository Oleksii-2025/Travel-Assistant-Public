"""Alembic checks that need no database (offline mode)."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.core.config import get_settings
from app.db.models import Base
from tests.fakes import FAKE_DB_PASSWORD, FAKE_SECRETS

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _config(buffer: io.StringIO) -> Config:
    config = Config(str(BACKEND_DIR / "alembic.ini"), stdout=buffer)
    config.attributes["configure_logger"] = False  # keep pytest's logging untouched
    return config


def _offline_sql(*revisions: str, downgrade: bool = False) -> str:
    buffer = io.StringIO()
    config = _config(buffer)
    config.output_buffer = buffer
    if downgrade:
        command.downgrade(config, revisions[0], sql=True)
    else:
        command.upgrade(config, revisions[0], sql=True)
    return buffer.getvalue()


def _normalise(sql: str) -> str:
    return " ".join(sql.split()).replace("( ", "(").replace(" )", ")").replace(" ,", ",")


def test_single_head_and_linear_history() -> None:
    script = ScriptDirectory.from_config(_config(io.StringIO()))
    assert script.get_heads() == ["0002"]
    assert script.get_revision("0001").down_revision is None
    assert script.get_revision("0002").down_revision == "0001"


def test_offline_upgrade_creates_ojp_request_log() -> None:
    sql = _normalise(_offline_sql("head"))
    expected_table = str(
        CreateTable(Base.metadata.tables["ojp_request_log"]).compile(dialect=postgresql.dialect())
    ).strip()
    assert _normalise(expected_table) in sql
    (index,) = Base.metadata.tables["ojp_request_log"].indexes  # the ORM model's only index
    expected_index = str(CreateIndex(index).compile(dialect=postgresql.dialect())).strip()
    assert _normalise(expected_index) in sql
    assert "CREATE INDEX ix_ojp_request_log_requested_at ON ojp_request_log (requested_at)" in sql
    assert "INSERT INTO alembic_version (version_num) VALUES ('0001')" in sql
    assert "UPDATE alembic_version SET version_num='0002'" in sql


def test_offline_downgrade_drops_ojp_request_log() -> None:
    sql = _offline_sql("0002:0001", downgrade=True)
    assert "DROP INDEX ix_ojp_request_log_requested_at" in sql
    assert "DROP TABLE ojp_request_log" in sql


def test_offline_upgrade_creates_users_table() -> None:
    sql = _offline_sql("head")
    assert "CREATE TABLE users" in sql
    assert "CONSTRAINT uq_users_telegram_user_id UNIQUE (telegram_user_id)" in sql
    assert "INSERT INTO alembic_version (version_num) VALUES ('0001')" in sql


def test_offline_downgrade_drops_users_table() -> None:
    sql = _offline_sql("0002:base", downgrade=True)
    assert "DROP TABLE users" in sql


def test_migration_matches_orm_model() -> None:
    """The hand-written migration must produce exactly the model's DDL."""
    expected = str(
        CreateTable(Base.metadata.tables["users"]).compile(dialect=postgresql.dialect())
    ).strip()
    assert _normalise(expected) in _normalise(_offline_sql("head"))


def test_offline_sql_never_contains_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", FAKE_SECRETS["database_url"])
    get_settings.cache_clear()
    sql = _offline_sql("head")
    assert FAKE_DB_PASSWORD not in sql
    assert "postgresql://" not in sql
