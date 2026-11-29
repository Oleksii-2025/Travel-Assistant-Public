"""Entry point: ``python -m app.bot`` (from the ``backend`` directory). Needs
``TELEGRAM_BOT_TOKEN`` (a separate test bot for development) and ``DATABASE_URL`` in the
environment or the project ``.env``. Missing or invalid configuration ends with a short
message naming the variables — never their values. Exit codes: 0 stopped normally, 1 runtime
failure, 2 configuration error.
"""

from __future__ import annotations

import asyncio
import logging
import sys

from telegram.error import InvalidToken

from app.bot.application import build_application, quiet_library_loggers, run_bot
from app.bot.handlers.errors import frames_only
from app.bot.services import BotServices
from app.core.config import ConfigurationError, Feature, Settings, get_settings
from app.core.logging import configure_logging
from app.db.session import Database
from app.db.url import DatabaseURLError
from app.modules.i18n import get_translator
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


def main() -> int:
    try:
        settings = _load_settings()
        database = Database.from_settings(settings)
    except (ConfigurationError, DatabaseURLError) as exc:
        print(f"Configuration error: {exc}. See .env.example.", file=sys.stderr)
        return EXIT_CONFIG

    configure_logging(settings.log_level, settings.secret_values())
    quiet_library_loggers()
    try:
        services = BotServices(
            settings=settings,
            users=UsersService.from_database(database, settings),
            translator=get_translator(),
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
