"""Callback data is parsed with ``callbacks.decode``; anything unexpected (forged data,
buttons of an older bot version) gets a short "no longer available" notice and changes
nothing. Repeated presses are harmless (see ``common.edit_or_reply``). Every main menu is
built by ``main_menu_markup``: it carries the Mini App button when ``MINIAPP_URL`` is set.
"""

from __future__ import annotations

from collections.abc import Callable

from telegram import InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from app.bot import callbacks, keyboards
from app.bot.handlers.common import answer_callback, current_user, edit_or_reply, reply
from app.bot.services import BotServices, get_services, run_sync
from app.modules.i18n.languages import is_supported, normalize_language_code

View = Callable[[BotServices, str], tuple[str, InlineKeyboardMarkup]]

# --- views (text + keyboard) -----------------------------------------------------------


def main_menu_markup(services: BotServices, lang: str) -> InlineKeyboardMarkup:
    return keyboards.main_menu_keyboard(services.translator, lang, services.settings.miniapp_url)


def main_menu_view(services: BotServices, lang: str) -> tuple[str, InlineKeyboardMarkup]:
    return services.translator.t("menu.title", lang), main_menu_markup(services, lang)


def help_view(services: BotServices, lang: str) -> tuple[str, InlineKeyboardMarkup]:
    t = services.translator
    return t.t("help.text", lang), keyboards.back_to_menu_keyboard(t, lang)


def settings_view(services: BotServices, lang: str) -> tuple[str, InlineKeyboardMarkup]:
    t = services.translator
    language_name = t.t(f"language.name.{lang}", lang)
    text = "\n".join(
        [t.t("settings.title", lang), t.t("settings.language", lang, language_name=language_name)]
    )
    return text, keyboards.settings_keyboard(t, lang)


def language_view(services: BotServices, lang: str) -> tuple[str, InlineKeyboardMarkup]:
    t = services.translator
    return t.t("language.prompt", lang), keyboards.language_keyboard(t, lang)


_MENU_VIEWS: dict[str, View] = {
    callbacks.MENU_MAIN: main_menu_view,
    callbacks.MENU_HELP: help_view,
    callbacks.MENU_SETTINGS: settings_view,
    callbacks.MENU_LANGUAGE: language_view,
}

# --- commands --------------------------------------------------------------------------


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_view(update, context, help_view)


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_view(update, context, settings_view)


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    profile = await current_user(update, context)
    message = update.effective_message
    if profile is None or message is None:
        return
    services = get_services(context)
    lang = profile.language
    text = services.translator.t("errors.unknown_command", lang)
    await reply(message, text, main_menu_markup(services, lang))


async def text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Free text outside any dialog: show the main menu (the text itself is ignored)."""
    await _send_view(update, context, main_menu_view)


# --- callbacks -------------------------------------------------------------------------


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    data = callbacks.decode(query.data)
    if data is None or data.namespace != callbacks.MENU or data.value not in _MENU_VIEWS:
        await unknown_callback(update, context)
        return
    profile = await current_user(update, context)
    await answer_callback(query)
    if profile is None:
        return
    text, markup = _MENU_VIEWS[data.value](get_services(context), profile.language)
    await edit_or_reply(update, text, markup)


async def language_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if query is None or user is None:
        return
    data = callbacks.decode(query.data)
    if data is None or data.namespace != callbacks.LANGUAGE or not is_supported(data.value):
        await unknown_callback(update, context)
        return
    if await current_user(update, context) is None:
        await answer_callback(query)
        return
    services = get_services(context)
    profile = await run_sync(services.users.set_language, user.id, data.value)
    await answer_callback(query)
    t, lang = services.translator, profile.language
    language_name = t.t(f"language.name.{lang}", lang)
    text = "\n\n".join(
        [t.t("language.changed", lang, language_name=language_name), t.t("menu.title", lang)]
    )
    await edit_or_reply(update, text, main_menu_markup(services, lang))


async def unknown_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Forged or outdated callback data: a short notice, no state change.

    Read-only on purpose: such a press is not a request to use the bot, so it neither
    creates a user record nor records activity (e.g. an old button pressed after the
    user's data was deleted must not register them again). The notice language is the
    stored one, else the one from Telegram, else the default (as for a new user).
    """
    query = update.callback_query
    user = update.effective_user
    if query is None:
        return
    services = get_services(context)
    lang: str = services.settings.default_language
    if user is not None and not user.is_bot:
        profile = await run_sync(services.users.get, user.id)
        if profile is not None:
            lang = profile.language
        else:
            lang = normalize_language_code(user.language_code) or lang
    await answer_callback(query, services.translator.t("errors.unknown_action", lang))


# --- helpers ---------------------------------------------------------------------------


async def _send_view(update: Update, context: ContextTypes.DEFAULT_TYPE, view: View) -> None:
    profile = await current_user(update, context)
    message = update.effective_message
    if profile is None or message is None:
        return
    text, markup = view(get_services(context), profile.language)
    await reply(message, text, markup)
