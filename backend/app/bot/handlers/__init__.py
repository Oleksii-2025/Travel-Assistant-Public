"""Handler registration."""

from __future__ import annotations

from telegram.ext import Application, TypeHandler

from app.bot.handlers.errors import ignore_non_private_chats, on_error

GUARD_GROUP = -1


def register_handlers(application: Application) -> None:  # type: ignore[type-arg]
    application.add_handler(TypeHandler(object, ignore_non_private_chats), group=GUARD_GROUP)
    application.add_error_handler(on_error)
