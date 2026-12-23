"""Building and running the Telegram Application (long polling).

* The token comes from ``Settings.telegram_bot_token`` (``SecretStr``) and is read
  only here, when the Application is built.
* No persistence (no ``PicklePersistence``): conversation state lives in memory.
* ``ALLOWED_UPDATES`` limits what Telegram sends us to what handlers need.
* The ``telegram`` library logger is kept at INFO or above: at DEBUG it logs API
  request parameters (message texts, chat ids) and the API URL that contains the token.
* ``run_polling`` always stops the updater and the Application and shuts them down
  (closing the HTTP connections), also on errors, Ctrl+C and SIGTERM.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal

from telegram import MenuButtonWebApp, Update, WebAppInfo
from telegram.error import TelegramError
from telegram.ext import Application, ExtBot

from app.bot.handlers import register_handlers
from app.bot.services import SERVICES_KEY, BotServices
from app.core.config import Feature

logger = logging.getLogger(__name__)

ALLOWED_UPDATES: tuple[str, ...] = (Update.MESSAGE, Update.CALLBACK_QUERY)
# The label of the menu button (left of the message field): one for all users, so the
# product's name, which is the same in every language.
MENU_BUTTON_TEXT = "Travel Assistant"
_LIBRARY_LOGGERS = ("telegram", "telegram.ext", "telegram.bot", "telegram.ext.Updater")


def quiet_library_loggers() -> None:
    for name in _LIBRARY_LOGGERS:
        library_logger = logging.getLogger(name)
        if library_logger.getEffectiveLevel() < logging.INFO:
            library_logger.setLevel(logging.INFO)


class MaskedTokenBot(ExtBot):  # type: ignore[type-arg]
    """``ExtBot`` whose ``repr`` hides the token.

    python-telegram-bot's own ``repr`` is ``ExtBot[token=<plain token>]``, and
    ``repr(application)`` embeds it; any diagnostic printing them would leak the token.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return f"{type(self).__name__}[token=***]"


def build_application(services: BotServices) -> Application:  # type: ignore[type-arg]
    settings = services.settings
    settings.require(Feature.TELEGRAM_BOT)  # ConfigurationError names the variable only
    token = settings.telegram_bot_token.get_secret_value() if settings.telegram_bot_token else ""
    application = Application.builder().bot(MaskedTokenBot(token)).build()
    application.bot_data[SERVICES_KEY] = services
    register_handlers(application)
    return application


async def set_menu_button(application: Application) -> None:  # type: ignore[type-arg]
    """Point the chat's menu button at ``MINIAPP_URL``.

    An address typed into BotFather by hand is not checked by anything and stays when the
    app moves (a temporary tunnel, a new domain): Telegram then cannot load the page and
    shows its own "Failed to load <bot>" screen before any code of the app runs. Set at
    every start, the button always has the same address as the button under ``/start``.
    While the app is not ready or has no URL, BotFather's setting is left alone. A
    refusal or a network error is logged (class only) and never stops the bot.
    """
    services = application.bot_data.get(SERVICES_KEY)
    url = services.miniapp_url if isinstance(services, BotServices) else None
    if url is None:
        return
    button = MenuButtonWebApp(text=MENU_BUTTON_TEXT, web_app=WebAppInfo(url))
    try:
        await application.bot.set_chat_menu_button(menu_button=button)
    except TelegramError as exc:
        logger.warning("Menu button not set (%s)", type(exc).__name__)


async def run_polling(
    application: Application,  # type: ignore[type-arg]
    stop_event: asyncio.Event,
) -> None:
    """Poll until ``stop_event`` is set (or the task is cancelled), then clean up."""
    updater = application.updater
    if updater is None:  # pragma: no cover - the default builder always creates one
        raise RuntimeError("the Application has no Updater")
    started = polling = False
    await application.initialize()
    try:
        await application.start()
        started = True
        await set_menu_button(application)
        await updater.start_polling(allowed_updates=list(ALLOWED_UPDATES))
        polling = True
        logger.info("Bot is polling for updates")
        await stop_event.wait()
    finally:
        logger.info("Bot is stopping")
        if polling:
            await updater.stop()
        if started:
            await application.stop()
        await application.shutdown()
        logger.info("Bot stopped")


async def run_bot(application: Application) -> None:  # type: ignore[type-arg]
    """Run until SIGINT/SIGTERM (POSIX) or Ctrl+C (Windows: KeyboardInterrupt)."""
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        # Not available on Windows: there Ctrl+C cancels the task, which also cleans up.
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, stop_event.set)
    await run_polling(application, stop_event)
