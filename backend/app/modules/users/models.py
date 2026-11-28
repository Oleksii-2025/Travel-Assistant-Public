"""ORM model of the ``users`` table.

Only what the service needs is stored: the Telegram user id, the interface
language, user settings and timestamps. No phone number, no name, no search history.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Identity, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

# Single source of the language list: the i18n module (re-exported here for the model).
from app.modules.i18n.languages import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES

__all__ = ["DEFAULT_LANGUAGE", "SUPPORTED_LANGUAGES", "User"]

_LANGUAGE_SQL_LIST = ", ".join(f"'{code}'" for code in SUPPORTED_LANGUAGES)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            f"language IN ({_LANGUAGE_SQL_LIST})",
            name="language_supported",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # Telegram user ids exceed 32 bits, hence BIGINT.
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    language: Mapped[str] = mapped_column(
        String(2), nullable=False, server_default=text(f"'{DEFAULT_LANGUAGE}'")
    )
    # e.g. {"home_airport": "ZRH"}
    settings: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:
        # Deliberately minimal: no settings content in logs.
        return f"User(id={self.id!r})"
