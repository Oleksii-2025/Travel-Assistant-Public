"""Helpers shared by the feature handlers. Nothing here logs ids, names, texts or exception
messages — only exception classes.
"""

from __future__ import annotations

import logging

from telegram import CallbackQuery, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from app.bot.services import get_services, run_sync
from app.modules.users.schemas import UserProfile

logger = logging.getLogger(__name__)

# BadRequest texts from the Bot API that are expected and safe to ignore.
_NOT_MODIFIED = "message is not modified"
_QUERY_TOO_OLD = "query is too old"


async def register_user(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> tuple[UserProfile, bool] | None:
    """``(profile, created)`` for the sender, or ``None`` if there is no human sender."""
    user = update.effective_user
    if user is None or user.is_bot:
        return None
    users = get_services(context).users
    profile, created = await run_sync(users.get_or_create, user.id, user.language_code)
    await run_sync(users.touch, user.id)
    return profile, created


async def current_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> UserProfile | None:
    registered = await register_user(update, context)
    return registered[0] if registered else None


async def answer_callback(query: CallbackQuery, text: str | None = None) -> None:
    """Stop the button's loading indicator; never fails the handler."""
    try:
        await query.answer(text)
    except BadRequest as exc:
        if _QUERY_TOO_OLD not in str(exc).lower():
            logger.info("Callback answer failed: %s", type(exc).__name__)


async def edit_or_reply(
    update: Update, text: str, reply_markup: InlineKeyboardMarkup | None = None
) -> None:
    """Edit the message of a pressed button; otherwise send a new message.

    A repeated press that would produce the same content is not an error.
    """
    query = update.callback_query
    if query is not None and query.message is not None:
        try:
            await query.edit_message_text(text, reply_markup=reply_markup)
        except BadRequest as exc:
            if _NOT_MODIFIED not in str(exc).lower():
                raise
        return
    message = update.effective_message
    if message is not None:
        await message.reply_text(text, reply_markup=reply_markup)
