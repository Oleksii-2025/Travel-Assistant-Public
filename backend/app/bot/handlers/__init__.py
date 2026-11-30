"""Handler registration.

Group -2: private-chat guard (stops everything else for non-private chats).
Group -1: the search dialog (``ConversationHandler``): /search and the menu
  button start it; while it is open its steps stop further handling; another command
  or a non-search button ends it and is then handled by group 0 as usual.
Group 0, first match wins:
  /start, /help, /settings, /privacy, /deletedata, /cancel -> commands
  (/cancel here: no search is open);
  other commands -> "unknown command";
  callback lang:<code>, menu:<item>, deletedata:<action>, anything else ->
  "no longer available";
  plain text -> main menu.
The Mini App button opens the app on Telegram's side and needs no handler.
"""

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
from app.bot.handlers.deletedata import delete_callback, deletedata_command
from app.bot.handlers.errors import ignore_non_private_chats, on_error
from app.bot.handlers.menu import (
    help_command,
    language_callback,
    menu_callback,
    privacy_command,
    settings_command,
    text_message,
    unknown_callback,
    unknown_command,
)
from app.bot.handlers.search import build_search_conversation, cancel_outside_dialog
from app.bot.handlers.start import start_command

GUARD_GROUP = -2  # runs before every other handler
SEARCH_GROUP = -1  # the search dialog, before the feature handlers of group 0
COMMANDS: tuple[str, ...] = ("start", "help", "settings", "privacy", "deletedata", "cancel")


def register_handlers(application: Application) -> None:  # type: ignore[type-arg]
    application.add_handler(TypeHandler(object, ignore_non_private_chats), group=GUARD_GROUP)
    application.add_handler(build_search_conversation(), group=SEARCH_GROUP)

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("settings", settings_command))
    application.add_handler(CommandHandler("privacy", privacy_command))
    application.add_handler(CommandHandler("deletedata", deletedata_command))
    application.add_handler(CommandHandler("cancel", cancel_outside_dialog))
    application.add_handler(MessageHandler(filters.COMMAND, unknown_command))

    application.add_handler(
        CallbackQueryHandler(language_callback, pattern=f"^{callbacks.LANGUAGE}:")
    )
    application.add_handler(CallbackQueryHandler(menu_callback, pattern=f"^{callbacks.MENU}:"))
    application.add_handler(CallbackQueryHandler(delete_callback, pattern=f"^{callbacks.DELETE}:"))
    application.add_handler(CallbackQueryHandler(unknown_callback))

    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message))

    application.add_error_handler(on_error)
