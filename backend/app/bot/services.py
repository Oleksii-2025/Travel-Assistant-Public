"""What bot handlers may use: shared backend services behind small interfaces.

Handlers get them with ``get_services(context)``. The bot has no business logic of
its own: users, translations and — later — places and
flights come from the backend modules. The Protocols let tests use fakes.

Backend services are synchronous (as the database layer is); ``run_sync`` runs
them in a worker thread so the bot's event loop is never blocked.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import anyio.to_thread
from telegram.ext import ContextTypes

from app.core.config import Settings
from app.modules.users.schemas import UserProfile, UserSettings, UserSettingsUpdate

SERVICES_KEY = "travel_assistant.services"

# Whether this version of the code ships a usable Mini App (a reviewed code
# change). It is only one of two conditions: without a valid
# ``MINIAPP_URL`` the bot still shows no Mini App button and leaves the chat's menu button
# alone (``BotServices.miniapp_url``). Deliberately a code constant, not an environment
# variable. It says nothing about sign-in: the backend checks ``initData`` regardless.
MINIAPP_READY: bool = True


class UsersPort(Protocol):
    """Subset of ``app.modules.users.UsersService`` used by the bot."""

    def get(self, telegram_user_id: int) -> UserProfile | None: ...

    def get_or_create(
        self, telegram_user_id: int, telegram_language_code: str | None = None
    ) -> tuple[UserProfile, bool]: ...

    def set_language(self, telegram_user_id: int, language: str) -> UserProfile: ...

    def get_settings(self, telegram_user_id: int) -> UserSettings: ...

    def update_settings(
        self, telegram_user_id: int, update: UserSettingsUpdate
    ) -> UserSettings: ...

    def touch(self, telegram_user_id: int) -> bool: ...

    def delete(self, telegram_user_id: int) -> bool: ...


class TranslatorPort(Protocol):
    """``app.modules.i18n.Translator``."""

    def t(self, key: str, language: str | None, /, **params: object) -> str: ...


@dataclass(frozen=True)
class PlaceOption:
    """A place as the ``places`` service resolved it: IATA code and localized name."""

    code: str
    name: str


class PlacesPort(Protocol):
    """What the search dialog needs from the ``places`` service.

    The bot has no list of airports or cities of its own: which places exist, which
    of them are Swiss airports and what they are called comes only from here.
    Synchronous like the other services (call it through ``run_sync``).
    """

    def swiss_airports(self, language: str) -> Sequence[PlaceOption]:
        """Airports in Switzerland offered as the Swiss end of a trip."""
        ...

    def find(self, query: str, language: str) -> Sequence[PlaceOption]:
        """Places matching the user's text (name in any language or IATA code)."""
        ...

    def get(self, code: str, language: str) -> PlaceOption | None:
        """The place with this IATA code, or ``None`` if the code is unknown."""
        ...


@dataclass(frozen=True)
class BotServices:
    settings: Settings
    users: UsersPort
    translator: TranslatorPort
    # ``None`` until the places service exists: the bot then offers no search
    # and says so honestly instead of guessing places.
    places: PlacesPort | None = None
    # See ``MINIAPP_READY``. Tests of the Mini App button mechanism set it explicitly.
    miniapp_ready: bool = MINIAPP_READY

    @property
    def miniapp_url(self) -> str | None:
        """The Mini App URL for the menu button, or ``None`` while the app is not ready.

        Both conditions are required: the app is declared ready in code *and*
        ``MINIAPP_URL`` (validated at start-up) is configured.
        """
        return self.settings.miniapp_url if self.miniapp_ready else None


def get_services(context: ContextTypes.DEFAULT_TYPE) -> BotServices:
    services = context.application.bot_data.get(SERVICES_KEY)
    if not isinstance(services, BotServices):
        raise RuntimeError("bot services are not configured")
    return services


async def run_sync[T](func: Callable[..., T], *args: Any) -> T:
    """Run a synchronous backend call in a worker thread."""
    return await anyio.to_thread.run_sync(func, *args)
