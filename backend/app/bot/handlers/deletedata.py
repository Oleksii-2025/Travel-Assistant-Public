"""``/deletedata``: delete the user's record, only after an explicit confirmation.

Flow: ``/deletedata`` (or "Delete my data" in settings) → what will be deleted and two
buttons, "Yes, delete" and "Cancel". Only "Yes, delete" deletes (``UsersService.delete``).

Safety:
* The confirm button carries only a random one-time nonce. Its meaning (which user,
  which record, until when) is kept server-side in ``DeletionRequests``: valid once,
  for 10 minutes by the server's clock, only for the user it was issued to and only
  for the record they were asked about. Asking again, cancelling, using it or a bot
  restart makes it void. Nothing the client sends is trusted as proof of freshness.
* The user id always comes from Telegram (``effective_user``), never from callback
  data, so a forged button can only ever touch the sender's own record.
* Nothing here creates a user record or records activity (``stored_user`` is
  read-only): asking, cancelling or confirming never registers the user again.
* The callback query is answered before any work, so the button never keeps loading.
* A database error and a Telegram error after a successful deletion are told apart:
  the first reports "could not delete", the second never claims that deletion failed
  (the result is sent as a new message if the old one cannot be edited).
* After deletion the message keeps no buttons. Only ``/start`` registers again (the
  texts point to Telegram's own Start button, never to a typed command).
* Telegram's own chat history is not deleted by this (the texts and ``/privacy`` say so).
* Logs contain exception classes only — never ids, names, texts or exception messages.
"""

from __future__ import annotations

import logging

from telegram import CallbackQuery, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.bot import callbacks, keyboards, search_drafts
from app.bot.deletion_requests import NONCE_PATTERN, DeletionRequests
from app.bot.handlers.common import (
    answer_callback,
    display_language,
    edit_or_reply,
    reply,
    stored_user,
)
from app.bot.handlers.menu import unknown_callback
from app.bot.services import get_services, run_sync

logger = logging.getLogger(__name__)

REQUESTS_KEY = "travel_assistant.deletion_requests"


def deletion_requests(context: ContextTypes.DEFAULT_TYPE) -> DeletionRequests:
    """The process-wide store of pending confirmations (created on first use)."""
    data = context.application.bot_data
    store = data.get(REQUESTS_KEY)
    if not isinstance(store, DeletionRequests):
        store = DeletionRequests()
        data[REQUESTS_KEY] = store
    return store


async def deletedata_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or user.is_bot:
        return
    profile = await stored_user(update, context)
    t = get_services(context).translator
    if profile is None:
        await reply(message, t.t("deletedata.nothing", display_language(update, context, None)))
        return
    lang = profile.language
    nonce = deletion_requests(context).create(user.id, profile.id)
    await reply(
        message, t.t("deletedata.prompt", lang), keyboards.delete_confirm_keyboard(t, lang, nonce)
    )


async def delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if query is None or user is None or user.is_bot:
        return
    data = callbacks.decode(query.data)
    if data is None or data.namespace != callbacks.DELETE:
        await unknown_callback(update, context)
        return
    if data.value == callbacks.DELETE_ASK:
        await _ask(update, context, query, user.id)
    elif data.value == callbacks.DELETE_CANCEL:
        await _cancel(update, context, query, user.id)
    elif (nonce := _confirm_nonce(data.value)) is not None:
        await _confirm(update, context, query, user.id, nonce)
    else:
        await unknown_callback(update, context)


async def _ask(
    update: Update, context: ContextTypes.DEFAULT_TYPE, query: CallbackQuery, user_id: int
) -> None:
    await answer_callback(query)
    profile = await stored_user(update, context)
    t = get_services(context).translator
    if profile is None:
        lang = display_language(update, context, None)
        await edit_or_reply(update, t.t("deletedata.nothing", lang))
        return
    lang = profile.language
    nonce = deletion_requests(context).create(user_id, profile.id)
    await edit_or_reply(
        update, t.t("deletedata.prompt", lang), keyboards.delete_confirm_keyboard(t, lang, nonce)
    )


async def _cancel(
    update: Update, context: ContextTypes.DEFAULT_TYPE, query: CallbackQuery, user_id: int
) -> None:
    await answer_callback(query)
    deletion_requests(context).cancel(user_id)
    profile = await stored_user(update, context)
    t = get_services(context).translator
    lang = display_language(update, context, profile)
    # The menu button only for an existing user (without a record it would be dead).
    markup = keyboards.back_to_menu_keyboard(t, lang) if profile is not None else None
    await edit_or_reply(update, t.t("deletedata.cancelled", lang), markup)


async def _confirm(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query: CallbackQuery,
    user_id: int,
    nonce: str,
) -> None:
    await answer_callback(query)  # first: the button stops loading whatever happens next
    services = get_services(context)
    t = services.translator
    pending = deletion_requests(context).consume(nonce, user_id)  # void from now on
    profile = await stored_user(update, context)
    lang = display_language(update, context, profile)  # read before the record is gone

    if profile is None:
        await _show_result(update, t.t("deletedata.nothing", lang))
        return
    # Unknown, used, cancelled, replaced, expired or another user's nonce; or a
    # confirmation issued for an earlier record of this user (re-registered since).
    # The record exists in both cases below, so the menu button is not dead: it is the
    # way to try again (Settings -> Delete my data) without typing a command.
    menu = keyboards.back_to_menu_keyboard(t, lang)
    if pending is None or pending.record_id != profile.id:
        await _show_result(update, t.t("deletedata.expired", lang), menu)
        return

    # Updates are processed one at a time (no concurrent_updates), so the record checked
    # above is the one deleted here.
    try:
        deleted = await run_sync(services.users.delete, user_id)
    except Exception as exc:  # noqa: BLE001 - any storage failure: report, never echo it
        logger.error("Data deletion failed: %s", type(exc).__name__)
        await _show_result(update, t.t("deletedata.failed", lang), menu)
        return
    if deleted:
        # Only after the record is gone: also no search draft of this user is left in
        # memory (normally there is none: opening the settings or sending a command has
        # already closed the search).
        search_drafts.drop_draft(context, user_id)
        logger.info("User data deleted on request")
    await _show_result(update, t.t("deletedata.done" if deleted else "deletedata.nothing", lang))


async def _show_result(
    update: Update, text: str, markup: InlineKeyboardMarkup | None = None
) -> None:
    """Show the outcome; never raises.

    No buttons when the record is gone (done, nothing): a menu button would be dead.
    The menu button only when the record still exists (expired, failed).

    The confirmation message is edited; if Telegram refuses, the text is sent as a new
    message; if that fails too, it is only logged. A Telegram failure here must not reach
    the global error handler: its "something went wrong" would suggest that the deletion
    itself failed.
    """
    try:
        await edit_or_reply(update, text, markup)
        return
    except TelegramError as exc:
        logger.warning("Could not edit the deletion message: %s", type(exc).__name__)
    message = update.effective_message
    if message is None:
        return
    try:
        await message.reply_text(text, reply_markup=markup)
    except TelegramError as exc:
        logger.warning("Could not send the deletion result: %s", type(exc).__name__)


def _confirm_nonce(value: str) -> str | None:
    """``confirm.<nonce>`` → the nonce if well-formed; ``None`` for anything else."""
    prefix, sep, nonce = value.partition(".")
    if prefix != callbacks.DELETE_CONFIRM or not sep or not NONCE_PATTERN.match(nonce):
        return None
    return nonce
