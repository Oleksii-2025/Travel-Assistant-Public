"""Users service: one entry point for the bot and the Mini App API.

Synchronous like the database layer; async callers (bot
handlers) run it in a worker thread. Every public method is one transaction and
returns detached ``UserProfile`` / ``UserSettings`` objects, safe to pass across threads.

Logs never contain Telegram ids or settings content.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import TypeAdapter, ValidationError

from app.core.config import Settings
from app.db.session import Database
from app.modules.i18n.languages import (
    DEFAULT_LANGUAGE,
    Language,
    is_supported,
    normalize_language_code,
)
from app.modules.users.models import User
from app.modules.users.repository import UnitOfWork, UserRepositoryPort, sql_unit_of_work
from app.modules.users.schemas import (
    TelegramUserId,
    UserProfile,
    UserSettings,
    UserSettingsUpdate,
)

logger = logging.getLogger(__name__)

# last_seen_at is updated at most once per hour.
LAST_SEEN_INTERVAL = timedelta(hours=1)

_telegram_user_id = TypeAdapter(TelegramUserId)


class UserNotFoundError(LookupError):
    """No user with this Telegram id (the message never contains the id)."""


class UnsupportedLanguageError(ValueError):
    """The language is not one of SUPPORTED_LANGUAGES."""


class UsersService:
    def __init__(
        self,
        unit_of_work: UnitOfWork,
        *,
        default_language: Language = DEFAULT_LANGUAGE,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        last_seen_interval: timedelta = LAST_SEEN_INTERVAL,
    ) -> None:
        if not is_supported(default_language):
            raise UnsupportedLanguageError("default language is not supported")
        self._uow = unit_of_work
        self._default_language = default_language
        self._clock = clock
        self._last_seen_interval = last_seen_interval

    @classmethod
    def from_database(cls, database: Database, settings: Settings) -> UsersService:
        return cls(
            sql_unit_of_work(database.sessionmaker), default_language=settings.default_language
        )

    # --- users ----------------------------------------------------------------------

    def get(self, telegram_user_id: int) -> UserProfile | None:
        tid = _validate_id(telegram_user_id)
        with self._uow() as repo:
            user = repo.get_by_telegram_id(tid)
            return _profile(user) if user is not None else None

    def get_or_create(
        self, telegram_user_id: int, telegram_language_code: str | None = None
    ) -> tuple[UserProfile, bool]:
        """The user, new or existing, in the language of the interface (``/start``).

        A language the user chose by hand stays; otherwise Telegram's one is stored, and a
        missing or unsupported code gives the default.
        Returns ``(profile, created)``.
        """
        tid = _validate_id(telegram_user_id)
        language = self._telegram_language(telegram_language_code)
        with self._uow() as repo:
            user, created = repo.get_or_create(tid, language)
            _follow_telegram(repo, user, language)
            return _profile(user), created

    def open_app(
        self, telegram_user_id: int, telegram_language_code: str | None
    ) -> UserProfile | None:
        """The existing user, in the same language as at ``/start`` (the Mini App opens);
        never creates one."""
        tid = _validate_id(telegram_user_id)
        with self._uow() as repo:
            user = repo.get_by_telegram_id(tid)
            if user is None:
                return None
            _follow_telegram(repo, user, self._telegram_language(telegram_language_code))
            return _profile(user)

    def _telegram_language(self, code: str | None) -> Language:
        return normalize_language_code(code) or self._default_language

    def set_language(self, telegram_user_id: int, language: str) -> UserProfile:
        return self.update_profile(telegram_user_id, language=language)

    def update_profile(
        self,
        telegram_user_id: int,
        *,
        language: str | None = None,
        settings: UserSettingsUpdate | None = None,
    ) -> UserProfile:
        """Change the language and/or settings in ONE transaction (``/api/v1/me``).

        A language given here is the user's own choice and is kept from then on.
        ``None`` leaves that part unchanged. Either everything is saved or, if any step
        fails, nothing is: the unit of work rolls the whole transaction back.
        """
        tid = _validate_id(telegram_user_id)
        if language is not None and not is_supported(language):
            raise UnsupportedLanguageError("language is not supported")
        with self._uow() as repo:
            user = _require(repo.get_by_telegram_id(tid))
            if language is not None:
                _choose_language(repo, user, language)
            if settings is not None:
                _apply_settings(repo, user, settings)
            return _profile(user)

    def touch(self, telegram_user_id: int) -> bool:
        """Record activity; writes only if ``last_seen_at`` is older than the interval."""
        tid = _validate_id(telegram_user_id)
        now = self._clock()
        with self._uow() as repo:
            user = repo.get_by_telegram_id(tid)
            if user is None or now - user.last_seen_at < self._last_seen_interval:
                return False
            repo.set_last_seen(user, now)
            return True

    def delete(self, telegram_user_id: int) -> bool:
        """Delete the user's record (``/deletedata``). Returns whether it existed."""
        tid = _validate_id(telegram_user_id)
        with self._uow() as repo:
            return repo.delete_by_telegram_id(tid)

    # --- settings -------------------------------------------------------------------

    def get_settings(self, telegram_user_id: int) -> UserSettings:
        tid = _validate_id(telegram_user_id)
        with self._uow() as repo:
            return _settings(_require(repo.get_by_telegram_id(tid)))

    def update_settings(self, telegram_user_id: int, update: UserSettingsUpdate) -> UserSettings:
        tid = _validate_id(telegram_user_id)
        with self._uow() as repo:
            return _apply_settings(repo, _require(repo.get_by_telegram_id(tid)), update)


def _validate_id(telegram_user_id: int) -> int:
    try:
        return _telegram_user_id.validate_python(telegram_user_id, strict=True)
    except ValidationError:
        raise ValueError("telegram_user_id must be a positive 64-bit integer") from None


def _require(user: User | None) -> User:
    if user is None:
        raise UserNotFoundError("user not found")
    return user


def _apply_language(repo: UserRepositoryPort, user: User, language: str) -> None:
    if user.language != language:
        repo.set_language(user, language)


def _follow_telegram(repo: UserRepositoryPort, user: User, language: Language) -> None:
    if not _settings(user).language_chosen:
        _apply_language(repo, user, language)


def _choose_language(repo: UserRepositoryPort, user: User, language: str) -> None:
    _apply_language(repo, user, language)
    settings = _settings(user)
    if not settings.language_chosen:
        repo.set_settings(user, _stored(settings.model_copy(update={"language_chosen": True})))


def _apply_settings(
    repo: UserRepositoryPort, user: User, update: UserSettingsUpdate
) -> UserSettings:
    current = _settings(user)
    new = update.apply_to(current)
    if new != current or user.settings != _stored(new):
        repo.set_settings(user, _stored(new))
    return new


def _settings(user: User) -> UserSettings:
    try:
        return UserSettings.model_validate(user.settings or {})
    except ValidationError:
        # Never log the content; fall back to defaults rather than failing the user.
        logger.warning("Stored user settings are invalid; using defaults")
        return UserSettings()


def _stored(settings: UserSettings) -> dict[str, Any]:
    return settings.model_dump(mode="json")


def _profile(user: User) -> UserProfile:
    return UserProfile(
        id=user.id,
        telegram_user_id=user.telegram_user_id,
        language=user.language,  # type: ignore[arg-type]  # guaranteed by the CHECK constraint
        settings=_settings(user),
        created_at=user.created_at,
        last_seen_at=user.last_seen_at,
    )
