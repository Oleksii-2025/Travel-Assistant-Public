"""Handler registration."""

from __future__ import annotations

from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from app.bot import callbacks
from app.bot.handlers.errors import ignore_non_private_chats, on_error
from app.bot.handlers.menu import (
    help_command,
    language_callback,
    menu_callback,
    settings_command,
    text_message,
    unknown_callback,
    unknown_command,
)
from app.bot.handlers.start import start_command

GUARD_GROUP = -1
COMMANDS: tuple[str, ...] = ("start", "help", "settings")


def register_handlers(application: Application) -> None:  # type: ignore[type-arg]
    application.add_handler(TypeHandler(object, ignore_non_private_chats), group=GUARD_GROUP)

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("settings", settings_command))
    application.add_handler(MessageHandler(filters.COMMAND, unknown_command))

    application.add_handler(
        CallbackQueryHandler(language_callback, pattern=f"^{callbacks.LANGUAGE}:")
    )
    application.add_handler(CallbackQueryHandler(menu_callback, pattern=f"^{callbacks.MENU}:"))
    application.add_handler(CallbackQueryHandler(unknown_callback))

    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message))

    application.add_error_handler(on_error)
