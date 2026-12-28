"""Users repository/service against a real, disposable PostgreSQL.

Skipped unless ``TEST_DATABASE_URL`` points to a throwaway database (its schema is
dropped and recreated by the migrations).
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from alembic.config import Config
from sqlalchemy.exc import IntegrityError, OperationalError

from app.core.config import load_settings
from app.db import Database
from app.modules.users import UserSettings, UserSettingsUpdate, UsersService
from app.modules.users.repository import UserRepository
from tests.integration.alembic_guard import downgrade, upgrade

pytestmark = pytest.mark.integration

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

if not TEST_DATABASE_URL:
    pytest.skip("TEST_DATABASE_URL is not set", allow_module_level=True)


@pytest.fixture
def database(alembic_config: Config) -> Iterator[Database]:
    assert TEST_DATABASE_URL is not None
    config = alembic_config
    downgrade(config, "base")
    upgrade(config, "head")
    db = Database.from_settings(load_settings(_env_file=None, database_url=TEST_DATABASE_URL))
    yield db
    db.dispose()
    downgrade(config, "base")


def test_service_round_trip(database: Database) -> None:
    service = UsersService.from_database(database, load_settings(_env_file=None))

    first, created = service.get_or_create(1_000_000_001, "de-CH")
    again, created_again = service.get_or_create(1_000_000_001, "ru")
    assert (created, created_again) == (True, False)
    assert again.id == first.id and again.language == "ru"
    opened = service.open_app(1_000_000_001, "fr")
    assert opened is not None and opened.language == "fr"
    assert service.open_app(1_000_000_002, "fr") is None

    assert service.set_language(1_000_000_001, "it").language == "it"
    service.update_settings(1_000_000_001, UserSettingsUpdate(home_airport="zrh"))
    assert service.get_settings(1_000_000_001) == UserSettings(
        home_airport="ZRH", language_chosen=True
    )
    # The user's own choice stays, whatever Telegram says.
    assert service.get_or_create(1_000_000_001, "ru")[0].language == "it"
    opened = service.open_app(1_000_000_001, "ru")
    assert opened is not None and opened.language == "it"
    assert service.delete(1_000_000_001) is True
    assert service.get(1_000_000_001) is None


def test_update_profile_is_one_transaction(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = UsersService.from_database(database, load_settings(_env_file=None))
    service.get_or_create(1_000_000_003, "fr")

    profile = service.update_profile(
        1_000_000_003, language="de", settings=UserSettingsUpdate(home_airport="GVA")
    )
    assert (profile.language, profile.settings.home_airport) == ("de", "GVA")

    def fail(self: UserRepository, user: object, settings: object) -> None:
        raise OperationalError("UPDATE users", {}, Exception("db down"))

    monkeypatch.setattr(UserRepository, "set_settings", fail)
    with pytest.raises(OperationalError):
        service.update_profile(
            1_000_000_003, language="it", settings=UserSettingsUpdate(home_airport="ZRH")
        )

    stored = service.get(1_000_000_003)
    assert stored is not None
    assert (stored.language, stored.settings.home_airport) == ("de", "GVA")  # the language
    # was flushed before the failure, and rolled back with the rest of the transaction


def test_check_constraint_rejects_unsupported_language(database: Database) -> None:
    with pytest.raises(IntegrityError), database.sessionmaker() as session, session.begin():
        UserRepository(session).get_or_create(1_000_000_002, "es")
