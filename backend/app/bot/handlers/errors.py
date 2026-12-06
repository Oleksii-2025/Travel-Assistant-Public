"""Global error handler and the private-chat guard.

Logs contain the exception class and ``update_id`` only — never the update itself,
message texts, names, user/chat ids or exception messages (which may echo input).
At DEBUG only the traceback frames are logged, without the exception message.
"""

from __future__ import annotations

import logging
import traceback

from telegram import Chat, Update
from telegram.ext import ApplicationHandlerStop, ContextTypes

from app.bot import keyboards
from app.bot.services import get_services
from app.modules.i18n.languages import DEFAULT_LANGUAGE, normalize_language_code

logger = logging.getLogger(__name__)


def frames_only(error: BaseException) -> str:
    """Traceback frames (file, line, code) without the exception message.

    Exception messages may echo user input or request data, so they are never logged.
    """
    return "".join(traceback.format_tb(error.__traceback__)) or "(no traceback)"


async def ignore_non_private_chats(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs first (group -1): stops processing of anything outside a private chat.

    Updates without a chat (e.g. inline queries) are dropped as well.
    """
    chat = update.effective_chat if isinstance(update, Update) else None
    if chat is None or chat.type != Chat.PRIVATE:
        raise ApplicationHandlerStop


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    error = context.error
    update_id = update.update_id if isinstance(update, Update) else None
    logger.error(
        "Bot handler failed: %s (update_id=%s)", type(error).__name__ if error else None, update_id
    )
    if error is not None and logger.isEnabledFor(logging.DEBUG):
        logger.debug("Bot handler traceback (frames only):\n%s", frames_only(error))

    if not isinstance(update, Update):
        return
    if update.callback_query is not None:
        # Stop the button's loading indicator (it may already be answered: harmless).
        try:
            await update.callback_query.answer()
        except Exception as exc:  # noqa: BLE001 - the error handler must never raise
            logger.info("Could not answer the callback query: %s", type(exc).__name__)
    chat = update.effective_chat
    message = update.effective_message
    if chat is None or chat.type != Chat.PRIVATE or message is None:
        return
    user = update.effective_user
    # No database call here: the database may be the failing part.
    language = normalize_language_code(user.language_code if user else None) or DEFAULT_LANGUAGE
    try:
        translator = get_services(context).translator
        text = translator.t("errors.generic", language)
        # A way back without typing a command. The button needs no database here; when
        # pressed it is handled like any menu button (no record -> "start again").
        markup = keyboards.back_to_menu_keyboard(translator, language)
        await message.reply_text(text, reply_markup=markup)
    except Exception as exc:  # noqa: BLE001 - the error handler must never raise
        logger.warning("Could not send the error reply: %s", type(exc).__name__)
