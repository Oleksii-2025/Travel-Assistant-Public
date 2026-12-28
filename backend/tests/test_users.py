"""Users service with an in-memory repository (no database needed).

The real SQL repository is covered by tests/integration/test_users_postgres.py
(PostgreSQL only) and by the statement checks at the end of this file.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.core.config import load_settings
from app.db import Database
from app.modules.users import (
    UnsupportedLanguageError,
    UserNotFoundError,
    UserProfile,
    UserSettings,
    UserSettingsUpdate,
    UsersService,
)
from app.modules.users.models import User
from app.modules.users.repository import UserRepository, UserRepositoryPort, sql_unit_of_work
from tests.fakes import FAKE_SECRETS

T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
TG_ID = 123_456_789


class InMemoryUserRepository:
    """Implements UserRepositoryPort over a dict, like one PostgreSQL table."""

    def __init__(self, store: dict[int, User], clock: Clock) -> None:
        self._store = store
        self._clock = clock

    def get_by_telegram_id(self, telegram_user_id: int) -> User | None:
        return self._store.get(telegram_user_id)

    def get_or_create(self, telegram_user_id: int, language: str) -> tuple[User, bool]:
        if telegram_user_id in self._store:
            return self._store[telegram_user_id], False
        now = self._clock()
        user = User(
            id=len(self._store) + 1,
            telegram_user_id=telegram_user_id,
            language=language,
            settings={},
            created_at=now,
            last_seen_at=now,
        )
        self._store[telegram_user_id] = user
        return user, True

    def set_language(self, user: User, language: str) -> None:
        user.language = language

    def set_settings(self, user: User, settings: dict[str, Any]) -> None:
        user.settings = dict(settings)

    def set_last_seen(self, user: User, when: datetime) -> None:
        user.last_seen_at = when

    def delete_by_telegram_id(self, telegram_user_id: int) -> bool:
        return self._store.pop(telegram_user_id, None) is not None


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


class FakeDatabase:
    """A transactional in-memory 'database': each unit of work commits or rolls back."""

    def __init__(self, clock: Clock) -> None:
        self.users: dict[int, User] = {}
        self.clock = clock
        self.commits = 0
        self.rollbacks = 0

    @contextmanager
    def unit_of_work(self) -> Iterator[UserRepositoryPort]:
        snapshot = {
            k: User(**{c: copy.deepcopy(getattr(v, c)) for c in _COLUMNS})
            for k, v in self.users.items()
        }
        try:
            yield InMemoryUserRepository(self.users, self.clock)
        except BaseException:
            self.users.clear()
            self.users.update(snapshot)
            self.rollbacks += 1
            raise
        self.commits += 1


_COLUMNS = ("id", "telegram_user_id", "language", "settings", "created_at", "last_seen_at")


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def db(clock: Clock) -> FakeDatabase:
    return FakeDatabase(clock)


@pytest.fixture
def service(db: FakeDatabase, clock: Clock) -> UsersService:
    return UsersService(db.unit_of_work, clock=clock)


# --- create / get ----------------------------------------------------------------------


def test_first_contact_creates_user_with_telegram_language(
    service: UsersService, db: FakeDatabase
) -> None:
    profile, created = service.get_or_create(TG_ID, "de-CH")

    assert created is True
    assert isinstance(profile, UserProfile)
    assert profile.telegram_user_id == TG_ID
    assert profile.language == "de"
    assert profile.settings == UserSettings()
    assert profile.created_at == profile.last_seen_at == T0
    assert len(db.users) == 1


def test_repeated_contact_returns_same_user_without_duplicate(
    service: UsersService, db: FakeDatabase
) -> None:
    first, created_first = service.get_or_create(TG_ID, "it")
    second, created_second = service.get_or_create(TG_ID, "ru")

    assert (created_first, created_second) == (True, False)
    assert second.id == first.id
    assert len(db.users) == 1
    # Without a choice of the user Telegram's language is followed.
    assert second.language == "ru"


TELEGRAM_OVER_PROFILE = [
    ("fr", "ru", "fr"),
    ("de", "ru", "de"),
    ("it", "ru", "it"),
    ("ru", "fr", "ru"),
    ("en", "ru", "en"),
    ("fr-CH", "ru", "fr"),
    (None, "ru", "en"),
    ("", "ru", "en"),
    ("pt-BR", "ru", "en"),
]


@pytest.mark.parametrize(("telegram", "stored", "expected"), TELEGRAM_OVER_PROFILE)
def test_telegram_language_replaces_one_stored_automatically(
    service: UsersService, telegram: str | None, stored: str, expected: str
) -> None:
    for call in (service.open_app, lambda *a: service.get_or_create(*a)[0]):
        service.get_or_create(TG_ID, stored)
        service.update_settings(TG_ID, UserSettingsUpdate(home_airport="GVA"))
        profile = call(TG_ID, telegram)
        assert profile is not None
        assert (profile.language, profile.settings.home_airport) == (expected, "GVA")
        assert service.get(TG_ID) == profile


@pytest.mark.parametrize("telegram", ["ru", "de-CH", None, "pt-BR"])
def test_a_chosen_language_wins_over_telegrams(
    service: UsersService, db: FakeDatabase, telegram: str | None
) -> None:
    service.get_or_create(TG_ID, "ru")
    service.update_settings(TG_ID, UserSettingsUpdate(home_airport="GVA"))
    service.set_language(TG_ID, "en")
    stored = copy.deepcopy(db.users[TG_ID].settings)

    for _ in range(2):
        opened = service.open_app(TG_ID, telegram)
        assert opened is not None and opened.language == "en"
        assert service.get_or_create(TG_ID, telegram)[0] == opened
    assert db.users[TG_ID].settings == stored
    assert stored == {"home_airport": "GVA", "notifications_opt_in": False, "language_chosen": True}


def test_choosing_the_current_language_is_a_choice_too(service: UsersService) -> None:
    service.get_or_create(TG_ID, "ru")
    service.set_language(TG_ID, "ru")
    assert service.get_or_create(TG_ID, "de")[0].language == "ru"


def test_other_settings_are_no_choice_of_language(service: UsersService) -> None:
    service.get_or_create(TG_ID, "ru")
    service.update_profile(TG_ID, settings=UserSettingsUpdate(home_airport="GVA"))
    assert service.get_or_create(TG_ID, "de")[0].language == "de"
    with pytest.raises(ValidationError):
        UserSettingsUpdate.model_validate({"language_chosen": True})


def test_the_choice_is_deleted_with_the_user(service: UsersService) -> None:
    service.get_or_create(TG_ID, "ru")
    service.set_language(TG_ID, "en")
    service.delete(TG_ID)
    assert service.get_or_create(TG_ID, "de")[0].language == "de"


def test_following_telegram_writes_only_a_change(
    service: UsersService, monkeypatch: pytest.MonkeyPatch
) -> None:
    writes: list[str] = []
    monkeypatch.setattr(InMemoryUserRepository, "set_language", lambda *a: writes.append("l"))
    monkeypatch.setattr(InMemoryUserRepository, "set_settings", lambda *a: writes.append("s"))
    service.get_or_create(TG_ID, "de")
    service.open_app(TG_ID, "de")
    service.get_or_create(TG_ID, "de")
    assert writes == []


def test_open_app_never_creates_a_user(service: UsersService, db: FakeDatabase) -> None:
    assert service.open_app(TG_ID, "de") is None
    assert db.users == {}


@pytest.mark.parametrize("code", [None, "", "pt-BR", "zz"])
def test_unknown_telegram_language_uses_default(service: UsersService, code: str | None) -> None:
    profile, _ = service.get_or_create(TG_ID, code)
    assert profile.language == "en"


def test_default_language_comes_from_settings(db: FakeDatabase) -> None:
    settings = load_settings(_env_file=None, default_language="fr", **FAKE_SECRETS)
    database = Database.from_settings(settings)
    try:
        assert isinstance(UsersService.from_database(database, settings), UsersService)
    finally:
        database.dispose()
    service = UsersService(db.unit_of_work, default_language="fr")
    assert service.get_or_create(TG_ID)[0].language == "fr"


def test_unsupported_default_language_is_rejected(db: FakeDatabase) -> None:
    with pytest.raises(UnsupportedLanguageError):
        UsersService(db.unit_of_work, default_language="es")  # type: ignore[arg-type]


def test_get_returns_none_for_unknown_user(service: UsersService) -> None:
    assert service.get(TG_ID) is None


def test_get_returns_existing_user(service: UsersService) -> None:
    created, _ = service.get_or_create(TG_ID, "fr")
    assert service.get(TG_ID) == created


@pytest.mark.parametrize("bad_id", [0, -5, 2**63, True, "123", 1.0])
def test_invalid_telegram_ids_are_rejected(service: UsersService, bad_id: object) -> None:
    with pytest.raises(ValueError) as exc_info:
        service.get_or_create(bad_id)  # type: ignore[arg-type]
    # Fixed message: the rejected value is never echoed.
    assert str(exc_info.value) == "telegram_user_id must be a positive 64-bit integer"


# --- language --------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["fr", "de", "it", "en", "ru"])
def test_set_language_accepts_every_supported_language(
    service: UsersService, language: str
) -> None:
    service.get_or_create(TG_ID, "en")
    assert service.set_language(TG_ID, language).language == language
    assert service.get(TG_ID).language == language  # type: ignore[union-attr]


@pytest.mark.parametrize("language", ["es", "EN", "de-CH", "", "english"])
def test_set_language_rejects_unsupported(service: UsersService, language: str) -> None:
    service.get_or_create(TG_ID, "en")
    with pytest.raises(UnsupportedLanguageError):
        service.set_language(TG_ID, language)
    assert service.get(TG_ID).language == "en"  # type: ignore[union-attr]


def test_set_language_for_unknown_user_does_not_leak_id(service: UsersService) -> None:
    with pytest.raises(UserNotFoundError) as exc_info:
        service.set_language(TG_ID, "fr")
    assert str(TG_ID) not in str(exc_info.value)


# --- settings --------------------------------------------------------------------------


def test_new_user_has_default_settings(service: UsersService) -> None:
    service.get_or_create(TG_ID)
    assert service.get_settings(TG_ID) == UserSettings(
        home_airport=None, notifications_opt_in=False
    )


def test_update_settings_is_partial_and_persisted(service: UsersService, db: FakeDatabase) -> None:
    service.get_or_create(TG_ID)

    after_airport = service.update_settings(TG_ID, UserSettingsUpdate(home_airport=" gva "))
    after_opt_in = service.update_settings(TG_ID, UserSettingsUpdate(notifications_opt_in=True))

    assert after_airport == UserSettings(home_airport="GVA")
    assert after_opt_in == UserSettings(home_airport="GVA", notifications_opt_in=True)
    assert service.get_settings(TG_ID) == after_opt_in
    assert db.users[TG_ID].settings == {
        "home_airport": "GVA",
        "notifications_opt_in": True,
        "language_chosen": False,
    }


def test_update_settings_can_clear_airport(service: UsersService) -> None:
    service.get_or_create(TG_ID)
    service.update_settings(TG_ID, UserSettingsUpdate(home_airport="ZRH"))

    assert (
        service.update_settings(TG_ID, UserSettingsUpdate(home_airport=None)).home_airport is None
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"home_airport": "ZURICH"},
        {"home_airport": "Z1H"},
        {"home_airport": ""},
        {"notifications_opt_in": None},
        {"notifications_opt_in": "maybe"},
        {"phone": "+41000000000"},
    ],
)
def test_invalid_settings_updates_are_rejected(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        UserSettingsUpdate.model_validate(payload)


def test_unknown_stored_keys_are_dropped(service: UsersService, db: FakeDatabase) -> None:
    service.get_or_create(TG_ID)
    db.users[TG_ID].settings = {"home_airport": "BSL", "legacy_key": "x"}

    assert service.get_settings(TG_ID) == UserSettings(home_airport="BSL")
    service.update_settings(TG_ID, UserSettingsUpdate(notifications_opt_in=False))
    assert db.users[TG_ID].settings == {
        "home_airport": "BSL",
        "notifications_opt_in": False,
        "language_chosen": False,
    }


def test_invalid_stored_settings_fall_back_to_defaults_without_logging_content(
    service: UsersService, db: FakeDatabase, caplog: pytest.LogCaptureFixture
) -> None:
    service.get_or_create(TG_ID)
    db.users[TG_ID].settings = {"home_airport": "private-value-123"}

    with caplog.at_level(logging.WARNING):
        assert service.get_settings(TG_ID) == UserSettings()
    assert "private-value-123" not in caplog.text
    assert str(TG_ID) not in caplog.text


def test_settings_of_unknown_user(service: UsersService) -> None:
    with pytest.raises(UserNotFoundError):
        service.get_settings(TG_ID)
    with pytest.raises(UserNotFoundError):
        service.update_settings(TG_ID, UserSettingsUpdate(notifications_opt_in=True))


# --- activity, deletion, transactions --------------------------------------------------


def test_touch_writes_at_most_once_per_hour(service: UsersService, clock: Clock) -> None:
    service.get_or_create(TG_ID)

    clock.now = T0 + timedelta(minutes=59)
    assert service.touch(TG_ID) is False
    clock.now = T0 + timedelta(hours=1)
    assert service.touch(TG_ID) is True
    assert service.get(TG_ID).last_seen_at == T0 + timedelta(hours=1)  # type: ignore[union-attr]
    assert service.touch(TG_ID) is False
    assert service.touch(987) is False  # unknown user: nothing to do


def test_delete_removes_the_record(service: UsersService, db: FakeDatabase) -> None:
    service.get_or_create(TG_ID)

    assert service.delete(TG_ID) is True
    assert service.get(TG_ID) is None
    assert service.delete(TG_ID) is False
    assert db.users == {}


def test_failed_operation_rolls_back(service: UsersService, db: FakeDatabase) -> None:
    service.get_or_create(TG_ID, "en")
    commits = db.commits

    with pytest.raises(UnsupportedLanguageError):
        service.set_language(TG_ID, "xx")
    with pytest.raises(UserNotFoundError):
        service.update_settings(999, UserSettingsUpdate(home_airport="ZRH"))

    assert db.commits == commits
    assert db.rollbacks == 1  # language is validated before the transaction starts
    assert service.get(TG_ID).language == "en"  # type: ignore[union-attr]


def _fail_set_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(self: InMemoryUserRepository, user: User, settings: dict[str, Any]) -> None:
        raise RuntimeError("storage failed")

    monkeypatch.setattr(InMemoryUserRepository, "set_settings", fail)


def test_update_profile_saves_both_fields_in_one_transaction(
    service: UsersService, db: FakeDatabase
) -> None:
    service.get_or_create(TG_ID, "fr")
    commits = db.commits

    profile = service.update_profile(
        TG_ID, language="de", settings=UserSettingsUpdate(home_airport="gva")
    )

    assert db.commits == commits + 1
    assert (profile.language, profile.settings.home_airport) == ("de", "GVA")
    assert db.users[TG_ID].language == "de"
    assert db.users[TG_ID].settings == {
        "home_airport": "GVA",
        "notifications_opt_in": False,
        "language_chosen": True,
    }


def test_update_profile_changes_only_the_given_field(
    service: UsersService, db: FakeDatabase
) -> None:
    service.get_or_create(TG_ID, "fr")
    service.update_settings(
        TG_ID, UserSettingsUpdate(home_airport="ZRH", notifications_opt_in=True)
    )

    only_language = service.update_profile(TG_ID, language="it")
    assert only_language.language == "it"
    assert only_language.settings == UserSettings(
        home_airport="ZRH", notifications_opt_in=True, language_chosen=True
    )

    only_airport = service.update_profile(TG_ID, settings=UserSettingsUpdate(home_airport=None))
    assert only_airport.language == "it"
    assert only_airport.settings == UserSettings(
        home_airport=None, notifications_opt_in=True, language_chosen=True
    )
    assert db.users[TG_ID].language == "it"


def test_update_profile_rolls_back_the_language_when_settings_fail(
    service: UsersService, db: FakeDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.get_or_create(TG_ID, "fr")
    service.update_settings(TG_ID, UserSettingsUpdate(home_airport="BSL"))
    commits, rollbacks = db.commits, db.rollbacks
    _fail_set_settings(monkeypatch)

    with pytest.raises(RuntimeError):
        service.update_profile(
            TG_ID, language="de", settings=UserSettingsUpdate(home_airport="GVA")
        )

    assert (db.commits, db.rollbacks) == (commits, rollbacks + 1)
    assert db.users[TG_ID].language == "fr"  # set before the failure, then rolled back
    assert db.users[TG_ID].settings == {
        "home_airport": "BSL",
        "notifications_opt_in": False,
        "language_chosen": False,
    }


def test_update_profile_refuses_bad_input_before_the_transaction(
    service: UsersService, db: FakeDatabase
) -> None:
    service.get_or_create(TG_ID, "fr")
    commits, rollbacks = db.commits, db.rollbacks

    with pytest.raises(UnsupportedLanguageError):
        service.update_profile(
            TG_ID, language="xx", settings=UserSettingsUpdate(home_airport="GVA")
        )
    with pytest.raises(UserNotFoundError):
        service.update_profile(999, language="de")

    assert db.commits == commits
    assert db.rollbacks == rollbacks + 1  # only the unknown user reached the transaction
    assert db.users[TG_ID].language == "fr"
    assert db.users[TG_ID].settings == {}


def test_profiles_are_detached_and_immutable(service: UsersService) -> None:
    profile, _ = service.get_or_create(TG_ID)
    with pytest.raises(ValidationError):
        profile.language = "fr"  # type: ignore[misc]


# --- SQL repository (statements only; executed against PostgreSQL in integration) -------


def _compiled(statement: Any) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


def test_get_or_create_uses_on_conflict_do_nothing() -> None:
    session = MagicMock()
    session.scalars.return_value.one_or_none.return_value = User(id=1, telegram_user_id=TG_ID)
    session.scalar.return_value = None  # conflict: the row already existed

    user, created = UserRepository(session).get_or_create(TG_ID, "fr")

    sql = _compiled(session.scalar.call_args.args[0])
    assert "INSERT INTO users" in sql
    assert "ON CONFLICT (telegram_user_id) DO NOTHING" in sql
    assert "RETURNING users.id" in sql
    assert created is False
    assert user.telegram_user_id == TG_ID


def test_delete_statement_targets_one_telegram_id() -> None:
    session = MagicMock()
    session.execute.return_value.first.return_value = (1,)

    assert UserRepository(session).delete_by_telegram_id(TG_ID) is True
    sql = _compiled(session.execute.call_args.args[0])
    assert sql.startswith("DELETE FROM users WHERE users.telegram_user_id =")


def test_sql_unit_of_work_commits_or_rolls_back() -> None:
    session = MagicMock()
    factory = MagicMock(return_value=session)
    session.__enter__.return_value = session
    uow = sql_unit_of_work(factory)

    with uow() as repo:
        assert isinstance(repo, UserRepository)
    session.begin.return_value.__exit__.assert_called_once()
    assert session.begin.return_value.__exit__.call_args.args[0] is None  # committed

    with pytest.raises(RuntimeError), uow():
        raise RuntimeError("boom")
    assert session.begin.return_value.__exit__.call_args.args[0] is RuntimeError  # rolled back
