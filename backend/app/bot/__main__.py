"""Entry point: ``python -m app.bot`` (from the ``backend`` directory).

Needs ``TELEGRAM_BOT_TOKEN`` (a separate test bot for development) and
``DATABASE_URL`` in the environment or the project ``.env``. Missing or invalid
configuration ends with a short message naming the variables — never their values.
The places catalog (``data/places/places.json``) is loaded from disk at start-up; a
missing or invalid catalog also ends the start-up with exit code 2.
Exit codes: 0 stopped normally, 1 runtime failure, 2 configuration error.
"""

from __future__ import annotations

import asyncio
import logging
import sys

from telegram.error import InvalidToken

from app.bot.application import build_application, quiet_library_loggers, run_bot
from app.bot.handlers.errors import frames_only
from app.bot.places_adapter import PlacesAdapter
from app.bot.quick_choice import check_quick_choice
from app.bot.services import BotServices
from app.core.config import ConfigurationError, Feature, Settings, get_settings
from app.core.logging import configure_logging
from app.db.session import Database
from app.db.url import DatabaseURLError
from app.modules.i18n import get_translator
from app.modules.places import CatalogError, PlacesService
from app.modules.users import UsersService

logger = logging.getLogger("app.bot")

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2


def _load_settings() -> Settings:
    settings = get_settings()
    settings.require(Feature.TELEGRAM_BOT)
    settings.require(Feature.DATABASE)
    return settings


def _load_places(settings: Settings) -> PlacesAdapter:
    """The real places service over the local catalog.

    ``PLACES_CATALOG_PATH`` (absolute; set in the Docker image) or, when unset, the
    repository's ``data/places/places.json``. Loaded once, from disk, before the bot
    starts: no network. A missing or invalid catalog stops the start-up
    (``CatalogError``); there is no fallback to an empty or fake catalog.
    """
    service = PlacesService.from_file(settings.places_catalog_path)
    problems = check_quick_choice(service)
    if problems:  # the quick-choice list must match the catalog
        raise CatalogError("; ".join(problems))
    return PlacesAdapter(service)


def main() -> int:
    try:
        settings = _load_settings()
        places = _load_places(settings)
        database = Database.from_settings(settings)
    except (ConfigurationError, DatabaseURLError) as exc:
        print(f"Configuration error: {exc}. See .env.example.", file=sys.stderr)
        return EXIT_CONFIG
    except CatalogError as exc:
        # The catalog is not secret: its path and problems are printed as they are.
        print(f"Places catalog error: {exc}.", file=sys.stderr)
        return EXIT_CONFIG

    configure_logging(settings.log_level, settings.secret_values())
    quiet_library_loggers()
    try:
        services = BotServices(
            settings=settings,
            users=UsersService.from_database(database, settings),
            translator=get_translator(),
            places=places,
        )
        asyncio.run(run_bot(build_application(services)))
    except KeyboardInterrupt:
        logger.info("Bot interrupted")
    except InvalidToken:
        # The exception text is not logged: keep the message fixed.
        logger.error("Telegram rejected TELEGRAM_BOT_TOKEN")
        return EXIT_FAILURE
    except Exception as exc:  # noqa: BLE001 - report the class only, then exit non-zero
        logger.error("Bot failed: %s", type(exc).__name__)
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("Bot failure traceback (frames only):\n%s", frames_only(exc))
        return EXIT_FAILURE
    finally:
        database.dispose()
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
