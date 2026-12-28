"""Pydantic schemas of the users module.

``UserSettings`` is the single schema of the ``users.settings`` JSONB column, shared by
the bot and ``/api/v1/me``. Unknown keys are dropped, so stray data never
reaches the database or the clients.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.modules.i18n.languages import Language

# 3-letter IATA code, normalised to upper case. Whether the airport exists is
# checked by the places module, not here.
IataCode = Annotated[
    str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z]{3}$")
]

# Telegram user ids are positive and fit into BIGINT.
TelegramUserId = Annotated[int, Field(gt=0, lt=2**63)]


class UserSettings(BaseModel):
    """Stored user preferences. Defaults apply to keys missing in the database."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    home_airport: IataCode | None = None
    # Consent to future notifications; off unless the user opts in.
    notifications_opt_in: bool = False
    # The user chose ``users.language`` by hand: Telegram's language no longer replaces it.
    # Set only by ``UsersService`` together with the language, never through an update.
    language_chosen: bool = False


class UserSettingsUpdate(BaseModel):
    """Partial update: only the fields that are set are changed.

    ``home_airport=None`` explicitly clears the airport; omitting it keeps it.
    """

    model_config = ConfigDict(extra="forbid")

    home_airport: IataCode | None = None
    notifications_opt_in: bool | None = None

    @model_validator(mode="after")
    def _opt_in_is_not_null(self) -> Self:
        if "notifications_opt_in" in self.model_fields_set and self.notifications_opt_in is None:
            raise ValueError("notifications_opt_in cannot be null")
        return self

    def apply_to(self, current: UserSettings) -> UserSettings:
        return current.model_copy(update=self.model_dump(exclude_unset=True))


class UserProfile(BaseModel):
    """Read model returned by the service; detached from any database session."""

    model_config = ConfigDict(frozen=True)

    id: int
    telegram_user_id: int
    language: Language
    settings: UserSettings
    created_at: datetime
    last_seen_at: datetime
