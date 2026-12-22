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
    assert script.get_heads() == ["0006"]
    assert script.get_revision("0001").down_revision is None
    assert script.get_revision("0002").down_revision == "0001"
    assert script.get_revision("0003").down_revision == "0002"
    assert script.get_revision("0004").down_revision == "0003"
    assert script.get_revision("0005").down_revision == "0004"
    assert script.get_revision("0006").down_revision == "0005"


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


@pytest.mark.parametrize("table", ["travelpayouts_request_log", "travelpayouts_pause"])
def test_offline_upgrade_0003_matches_the_orm_models(table: str) -> None:
    """Migration 0003 produces exactly the DDL of the budget's models."""
    sql = _normalise(_offline_sql("0002:0003"))
    expected = str(
        CreateTable(Base.metadata.tables[table]).compile(dialect=postgresql.dialect())
    ).strip()
    assert _normalise(expected) in sql
    for index in Base.metadata.tables[table].indexes:
        compiled = str(CreateIndex(index).compile(dialect=postgresql.dialect())).strip()
        assert _normalise(compiled) in sql
    assert "UPDATE alembic_version SET version_num='0003'" in sql


def test_offline_upgrade_0003_creates_only_the_budget_tables() -> None:
    sql = _offline_sql("0002:0003")
    assert sorted(set(_created_tables(sql))) == ["travelpayouts_pause", "travelpayouts_request_log"]
    assert "CREATE INDEX ix_travelpayouts_request_log_requested_at" in sql
    assert "CONSTRAINT ck_travelpayouts_pause_single_row CHECK (id = 1)" in sql
    # Existing tables are not touched.
    for statement in ("ALTER TABLE", "DROP TABLE", "ojp_request_log", "users"):
        assert statement not in sql, statement


def test_offline_downgrade_0003_drops_only_the_budget_tables() -> None:
    sql = _offline_sql("0003:0002", downgrade=True)
    assert "DROP TABLE travelpayouts_pause" in sql
    assert "DROP INDEX ix_travelpayouts_request_log_requested_at" in sql
    assert "DROP TABLE travelpayouts_request_log" in sql
    assert "ojp_request_log" not in sql and "DROP TABLE users" not in sql
    assert "UPDATE alembic_version SET version_num='0002'" in sql


LINKS_TABLE = "travelpayouts_links_request_log"


def test_offline_upgrade_0004_matches_the_orm_model() -> None:
    """Migration 0004 produces exactly the DDL of the Partner Links model."""
    sql = _normalise(_offline_sql("0003:0004"))
    expected = str(
        CreateTable(Base.metadata.tables[LINKS_TABLE]).compile(dialect=postgresql.dialect())
    ).strip()
    assert _normalise(expected) in sql
    indexes = Base.metadata.tables[LINKS_TABLE].indexes
    assert len(indexes) == 2
    for index in indexes:
        compiled = str(CreateIndex(index).compile(dialect=postgresql.dialect())).strip()
        assert _normalise(compiled) in sql
    assert "UPDATE alembic_version SET version_num='0004'" in sql


def test_offline_upgrade_0004_creates_only_the_links_table() -> None:
    sql = _offline_sql("0003:0004")
    assert _created_tables(sql) == [LINKS_TABLE]
    normalised = _normalise(sql)
    assert "id BIGINT GENERATED ALWAYS AS IDENTITY" in normalised
    assert "marker BIGINT NOT NULL" in normalised
    assert "requested_at TIMESTAMP WITH TIME ZONE NOT NULL" in normalised
    assert "CONSTRAINT pk_travelpayouts_links_request_log PRIMARY KEY (id)" in normalised
    assert (
        "CREATE INDEX ix_travelpayouts_links_request_log_marker_requested_at "
        "ON travelpayouts_links_request_log (marker, requested_at)" in normalised
    )
    assert (
        "CREATE INDEX ix_travelpayouts_links_request_log_requested_at "
        "ON travelpayouts_links_request_log (requested_at)" in normalised
    )
    for statement in ("ALTER TABLE", "DROP ", "INSERT INTO travelpayouts", "DELETE"):
        assert statement not in sql, statement
    for other in ("ojp_request_log", "users", "travelpayouts_pause", " travelpayouts_request_log"):
        assert other not in sql, other


def test_offline_downgrade_0004_drops_only_the_links_table() -> None:
    sql = _offline_sql("0004:0003", downgrade=True)
    drops = [line for line in sql.splitlines() if line.startswith("DROP ")]
    assert drops == [
        "DROP INDEX ix_travelpayouts_links_request_log_requested_at;",
        "DROP INDEX ix_travelpayouts_links_request_log_marker_requested_at;",
        f"DROP TABLE {LINKS_TABLE};",
    ]
    assert "CREATE" not in sql and "ALTER TABLE" not in sql
    assert "UPDATE alembic_version SET version_num='0003'" in sql


PAUSE_TABLE = "travelpayouts_links_pause"


def test_offline_upgrade_0005_matches_the_orm_model() -> None:
    """Migration 0005 produces exactly the DDL of the Partner Links pause."""
    sql = _normalise(_offline_sql("0004:0005"))
    expected = str(
        CreateTable(Base.metadata.tables[PAUSE_TABLE]).compile(dialect=postgresql.dialect())
    ).strip()
    assert _normalise(expected) in sql
    assert Base.metadata.tables[PAUSE_TABLE].indexes == set()  # the primary key is enough
    assert "UPDATE alembic_version SET version_num='0005'" in sql


def test_offline_upgrade_0005_creates_only_the_pause_table() -> None:
    sql = _offline_sql("0004:0005")
    assert _created_tables(sql) == [PAUSE_TABLE]
    normalised = _normalise(sql)
    assert "marker BIGINT NOT NULL" in normalised
    assert "paused_until TIMESTAMP WITH TIME ZONE NOT NULL" in normalised
    assert "CONSTRAINT pk_travelpayouts_links_pause PRIMARY KEY (marker)" in normalised
    assert (
        "CONSTRAINT ck_travelpayouts_links_pause_marker_positive CHECK (marker > 0)" in normalised
    )
    for statement in ("ALTER TABLE", "DROP ", "CREATE INDEX", "INSERT INTO travelpayouts"):
        assert statement not in sql, statement
    for other in ("ojp_request_log", "users", " travelpayouts_pause", "_request_log"):
        assert other not in sql, other


def test_offline_downgrade_0005_drops_only_the_pause_table() -> None:
    sql = _offline_sql("0005:0004", downgrade=True)
    drops = [line for line in sql.splitlines() if line.startswith("DROP ")]
    assert drops == [f"DROP TABLE {PAUSE_TABLE};"]
    assert "CREATE" not in sql and "ALTER TABLE" not in sql
    assert "UPDATE alembic_version SET version_num='0004'" in sql


GRAPHQL_LOG = "travelpayouts_graphql_request_log"
GRAPHQL_PAUSE = "travelpayouts_graphql_pause"


@pytest.mark.parametrize("table", [GRAPHQL_LOG, GRAPHQL_PAUSE])
def test_offline_upgrade_0006_matches_the_orm_models(table: str) -> None:
    """Migration 0006 produces exactly the DDL of the GraphQL budget models."""
    sql = _normalise(_offline_sql("0005:0006"))
    expected = str(
        CreateTable(Base.metadata.tables[table]).compile(dialect=postgresql.dialect())
    ).strip()
    assert _normalise(expected) in sql
    for index in Base.metadata.tables[table].indexes:
        compiled = str(CreateIndex(index).compile(dialect=postgresql.dialect())).strip()
        assert _normalise(compiled) in sql
    assert "UPDATE alembic_version SET version_num='0006'" in sql


def test_offline_upgrade_0006_creates_only_the_graphql_budget_tables() -> None:
    sql = _offline_sql("0005:0006")
    assert _created_tables(sql) == [GRAPHQL_LOG, GRAPHQL_PAUSE]
    normalised = _normalise(sql)
    assert "id BIGINT GENERATED ALWAYS AS IDENTITY" in normalised
    assert "requested_at TIMESTAMP WITH TIME ZONE NOT NULL" in normalised
    assert f"CONSTRAINT pk_{GRAPHQL_LOG} PRIMARY KEY (id)" in normalised
    assert (
        f"CREATE INDEX ix_{GRAPHQL_LOG}_requested_at ON {GRAPHQL_LOG} (requested_at)" in normalised
    )
    assert "id SMALLINT NOT NULL" in normalised
    assert "paused_until TIMESTAMP WITH TIME ZONE NOT NULL" in normalised
    assert f"CONSTRAINT pk_{GRAPHQL_PAUSE} PRIMARY KEY (id)" in normalised
    assert f"CONSTRAINT ck_{GRAPHQL_PAUSE}_single_row CHECK (id = 1)" in normalised
    assert Base.metadata.tables[GRAPHQL_PAUSE].indexes == set()  # the primary key is enough
    for statement in ("ALTER TABLE", "DROP ", "INSERT INTO travelpayouts", "DELETE"):
        assert statement not in sql, statement
    for other in (
        "ojp_request_log",
        "users",
        " travelpayouts_request_log",
        " travelpayouts_pause",
        "travelpayouts_links",
    ):
        assert other not in sql, other


def test_offline_downgrade_0006_drops_only_the_graphql_budget_tables() -> None:
    sql = _offline_sql("0006:0005", downgrade=True)
    drops = [line for line in sql.splitlines() if line.startswith("DROP ")]
    assert drops == [
        f"DROP TABLE {GRAPHQL_PAUSE};",
        f"DROP INDEX ix_{GRAPHQL_LOG}_requested_at;",
        f"DROP TABLE {GRAPHQL_LOG};",
    ]
    assert "CREATE" not in sql and "ALTER TABLE" not in sql
    assert "UPDATE alembic_version SET version_num='0005'" in sql


def test_full_offline_round_trip_is_symmetric() -> None:
    up = _offline_sql("head")
    down = _offline_sql("head:base", downgrade=True)
    created = set(_created_tables(up))
    dropped = {
        line.split()[2].rstrip(";") for line in down.splitlines() if line.startswith("DROP TABLE")
    }
    # Offline downgrade keeps alembic_version (Alembic's own table); every model table
    # created on the way up is dropped on the way down.
    assert created - {"alembic_version"} == dropped == set(Base.metadata.tables)


def _created_tables(sql: str) -> list[str]:
    return [line.split()[2] for line in sql.splitlines() if line.startswith("CREATE TABLE ")]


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
