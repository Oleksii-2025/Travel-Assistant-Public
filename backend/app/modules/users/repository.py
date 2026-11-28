"""Data access for the ``users`` table (synchronous SQLAlchemy).

The repository never commits: transactions belong to the unit of work
(``sql_unit_of_work``) used by the service.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.modules.users.models import User


class UserRepositoryPort(Protocol):
    """What the service needs from storage (lets unit tests use an in-memory fake)."""

    def get_by_telegram_id(self, telegram_user_id: int) -> User | None: ...

    def get_or_create(self, telegram_user_id: int, language: str) -> tuple[User, bool]: ...

    def set_language(self, user: User, language: str) -> None: ...

    def set_settings(self, user: User, settings: dict[str, Any]) -> None: ...

    def set_last_seen(self, user: User, when: datetime) -> None: ...

    def delete_by_telegram_id(self, telegram_user_id: int) -> bool: ...


UnitOfWork = Callable[[], AbstractContextManager[UserRepositoryPort]]


class UserRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_telegram_id(self, telegram_user_id: int) -> User | None:
        return self._session.scalars(
            select(User).where(User.telegram_user_id == telegram_user_id)
        ).one_or_none()

    def get_or_create(self, telegram_user_id: int, language: str) -> tuple[User, bool]:
        """Return the user, creating it first if absent. Safe against concurrent calls:
        a parallel insert of the same id is absorbed by ON CONFLICT DO NOTHING."""
        created_id = self._session.scalar(
            insert(User)
            .values(telegram_user_id=telegram_user_id, language=language)
            .on_conflict_do_nothing(index_elements=[User.telegram_user_id])
            .returning(User.id)
        )
        user = self.get_by_telegram_id(telegram_user_id)
        if user is None:  # pragma: no cover - impossible inside one transaction
            raise RuntimeError("user vanished right after get_or_create")
        return user, created_id is not None

    def set_language(self, user: User, language: str) -> None:
        user.language = language
        self._session.flush()

    def set_settings(self, user: User, settings: dict[str, Any]) -> None:
        # A new dict object: JSONB columns are not mutation-tracked in place.
        user.settings = dict(settings)
        self._session.flush()

    def set_last_seen(self, user: User, when: datetime) -> None:
        user.last_seen_at = when
        self._session.flush()

    def delete_by_telegram_id(self, telegram_user_id: int) -> bool:
        result = self._session.execute(
            delete(User).where(User.telegram_user_id == telegram_user_id).returning(User.id)
        )
        return result.first() is not None


def sql_unit_of_work(session_factory: Callable[[], Session]) -> UnitOfWork:
    """One transaction per call: commit on success, rollback on any exception."""

    @contextmanager
    def unit_of_work() -> Iterator[UserRepositoryPort]:
        with session_factory() as session, session.begin():
            yield UserRepository(session)

    return unit_of_work
