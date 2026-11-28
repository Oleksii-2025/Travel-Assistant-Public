"""Users repository/service against a real, disposable PostgreSQL.

Skipped unless ``TEST_DATABASE_URL`` points to a throwaway database (its schema is
dropped and recreated by the migrations).
"""

from __future__ import annotations

import io
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings, load_settings
from app.db import Database
from app.modules.users import UserSettings, UserSettingsUpdate, UsersService
from app.modules.users.repository import UserRepository

pytestmark = pytest.mark.integration

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
BACKEND_DIR = Path(__file__).resolve().parents[2]

if not TEST_DATABASE_URL:
    pytest.skip("TEST_DATABASE_URL is not set", allow_module_level=True)


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[Database]:
    assert TEST_DATABASE_URL is not None
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    get_settings.cache_clear()
    config = Config(str(BACKEND_DIR / "alembic.ini"), stdout=io.StringIO())
    config.attributes["configure_logger"] = False
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    db = Database.from_settings(load_settings(_env_file=None, database_url=TEST_DATABASE_URL))
    yield db
    db.dispose()
    command.downgrade(config, "base")


def test_service_round_trip(database: Database) -> None:
    service = UsersService.from_database(database, load_settings(_env_file=None))

    first, created = service.get_or_create(1_000_000_001, "de-CH")
    again, created_again = service.get_or_create(1_000_000_001, "ru")
    assert (created, created_again) == (True, False)
    assert again.id == first.id and again.language == "de"

    assert service.set_language(1_000_000_001, "it").language == "it"
    service.update_settings(1_000_000_001, UserSettingsUpdate(home_airport="zrh"))
    assert service.get_settings(1_000_000_001) == UserSettings(home_airport="ZRH")
    assert service.delete(1_000_000_001) is True
    assert service.get(1_000_000_001) is None


def test_check_constraint_rejects_unsupported_language(database: Database) -> None:
    with pytest.raises(IntegrityError), database.sessionmaker() as session, session.begin():
        UserRepository(session).get_or_create(1_000_000_002, "es")
