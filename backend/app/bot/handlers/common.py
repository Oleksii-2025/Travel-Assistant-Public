"""Helpers shared by the feature handlers. ``answer_callback`` / ``edit_or_reply`` /
``reply`` — Telegram calls that must not turn harmless situations (a repeated button press,
an expired callback) into errors, and that keep the menu working if Telegram rejects the
Mini App button. Nothing here logs ids, names, texts or exception messages — only exception
classes.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from telegram import CallbackQuery, InlineKeyboardMarkup, Message, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from app.bot import keyboards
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

    A repeated press that would produce the same content is not an error. Mini App
    buttons: see ``reply``.
    """
    query = update.callback_query
    if query is not None and query.message is not None:

        async def edit(markup: InlineKeyboardMarkup | None) -> None:
            await query.edit_message_text(text, reply_markup=markup)

        try:
            await _send_with_web_app_fallback(edit, reply_markup)
        except BadRequest as exc:
            if _NOT_MODIFIED not in str(exc).lower():
                raise
        return
    message = update.effective_message
    if message is not None:
        await reply(message, text, reply_markup)


async def reply(
    message: Message, text: str, reply_markup: InlineKeyboardMarkup | None = None
) -> None:
    """Send a new message.

    If the keyboard has a Mini App (Web App) button and Telegram rejects the message,
    it is sent once more without that button, so the menu keeps working.
    """

    async def send(markup: InlineKeyboardMarkup | None) -> None:
        await message.reply_text(text, reply_markup=markup)

    await _send_with_web_app_fallback(send, reply_markup)


async def _send_with_web_app_fallback(
    send: Callable[[InlineKeyboardMarkup | None], Awaitable[None]],
    markup: InlineKeyboardMarkup | None,
) -> None:
    """``send(markup)``; on ``BadRequest`` retry once without Web App buttons.

    The Bot API reports every rejected request as HTTP 400 with a free-text
    description only (python-telegram-bot raises ``BadRequest`` for all of them), so
    the cause is not matched by text. Instead the retry tells: it differs from the
    first attempt only by the Web App button, so if it succeeds the button was the
    problem; if it fails too, its error propagates as it would have without the
    button. ``BadRequest`` means nothing was delivered, so the retry never duplicates
    a message (time-outs are ``TimedOut``, not ``BadRequest``, and are not retried).
    """
    fallback = keyboards.without_web_app(markup) if markup is not None else None
    try:
        await send(markup)
    except BadRequest as exc:
        # "Not modified": the content is already there, nothing was rejected.
        if fallback is None or _NOT_MODIFIED in str(exc).lower():
            raise
        await send(fallback)
        # Logged only once the retry has succeeded, i.e. the button was the cause.
        # The exception text may quote the URL: the class only.
        logger.warning(
            "Mini App button rejected by Telegram (%s); sent without it", type(exc).__name__
        )
