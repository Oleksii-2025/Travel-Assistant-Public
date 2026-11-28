from __future__ import annotations

import pytest
from sqlalchemy import BigInteger, DateTime
from sqlalchemy.dialects.postgresql import JSONB

from app.core.config import ConfigurationError, load_settings
from app.db import Database, DatabaseURLError, to_sqlalchemy_url
from app.db.models import Base
from app.modules.users.models import SUPPORTED_LANGUAGES, User
from tests.fakes import FAKE_DB_PASSWORD, FAKE_SECRETS


@pytest.mark.parametrize(
    "raw",
    [
        "postgresql://u:p@localhost:5432/db",
        "postgres://u:p@localhost:5432/db",
        "postgresql+psycopg://u:p@localhost:5432/db",
    ],
)
def test_url_is_normalised_to_psycopg(raw: str) -> None:
    url = to_sqlalchemy_url(raw)
    assert url.drivername == "postgresql+psycopg"
    assert url.database == "db"


@pytest.mark.parametrize(
    "raw",
    [
        f"mysql://u:{FAKE_DB_PASSWORD}@localhost/db",
        f"postgresql+asyncpg://u:{FAKE_DB_PASSWORD}@localhost/db",
        f"sqlite:///{FAKE_DB_PASSWORD}.db",
        f"postgresql://u:{FAKE_DB_PASSWORD}@localhost",
        f"not a url {FAKE_DB_PASSWORD}",
    ],
)
def test_bad_url_is_rejected_without_echoing_it(raw: str) -> None:
    with pytest.raises(DatabaseURLError) as exc_info:
        to_sqlalchemy_url(raw)
    assert FAKE_DB_PASSWORD not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_database_requires_url() -> None:
    settings = load_settings(_env_file=None, app_env="test")
    with pytest.raises(ConfigurationError, match="DATABASE_URL"):
        Database.from_settings(settings)


def test_engine_hides_password_and_parameters() -> None:
    settings = load_settings(_env_file=None, app_env="test", **FAKE_SECRETS)
    database = Database.from_settings(settings)
    try:
        assert FAKE_DB_PASSWORD not in repr(database.engine)
        assert FAKE_DB_PASSWORD not in str(database.engine.url)
        assert database.engine.hide_parameters is True
        assert database.engine.echo is False
    finally:
        database.dispose()


def test_users_table_matches_architecture() -> None:
    table = Base.metadata.tables["users"]
    assert set(table.columns.keys()) == {
        "id",
        "telegram_user_id",
        "language",
        "settings",
        "created_at",
        "last_seen_at",
    }
    assert isinstance(table.c.telegram_user_id.type, BigInteger)
    assert isinstance(table.c.settings.type, JSONB)
    assert isinstance(table.c.created_at.type, DateTime) and table.c.created_at.type.timezone
    assert all(not column.nullable for column in table.columns)
    constraint_names = {c.name for c in table.constraints}
    assert {"pk_users", "uq_users_telegram_user_id", "ck_users_language_supported"} <= (
        constraint_names
    )
    assert User.__table__ is table


def test_language_constraint_lists_every_supported_language() -> None:
    check = next(
        c
        for c in Base.metadata.tables["users"].constraints
        if c.name == "ck_users_language_supported"
    )
    for code in SUPPORTED_LANGUAGES:
        assert f"'{code}'" in str(check.sqltext)  # type: ignore[attr-defined]


def test_user_repr_has_no_personal_data() -> None:
    user = User(id=1, telegram_user_id=123456789, settings={"home_airport": "ZRH"})
    assert "123456789" not in repr(user)
    assert "ZRH" not in repr(user)
