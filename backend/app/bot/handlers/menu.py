"""Main menu, help, settings, privacy notice and the language picker.

Callback data is parsed with ``callbacks.decode``; anything unexpected (forged data,
buttons of an older bot version) gets a short "no longer available" notice and
changes nothing. Repeated presses are harmless (see ``common.edit_or_reply``).

Every main menu is built by ``main_menu_markup``: it carries the Mini App button when
``MINIAPP_URL`` is set. Views get ``BotServices`` because the main menu
needs both the translator and that setting, and the profile because settings show
the stored values.
"""

from __future__ import annotations

import math
from collections.abc import Callable

from telegram import InlineKeyboardMarkup, Message, Update
from telegram.ext import ContextTypes

from app.bot import callbacks, keyboards
from app.bot.handlers.common import (
    answer_callback,
    current_user,
    display_language,
    edit_or_reply,
    reply,
    start_again_text,
    stored_user,
)
from app.bot.services import BotServices, get_services, run_sync
from app.modules.i18n.languages import is_supported
from app.modules.users.schemas import UserProfile

View = Callable[[BotServices, UserProfile], tuple[str, InlineKeyboardMarkup]]

# --- views (text + keyboard) -----------------------------------------------------------


def miniapp_button_shown(services: BotServices) -> bool:
    """Whether the main menu carries the Mini App button.

    The one condition for the button and for every text that mentions it (Help):
    the app is declared ready in code and ``MINIAPP_URL`` is set
    (``BotServices.miniapp_url``).
    """
    return bool(services.miniapp_url)


def main_menu_markup(services: BotServices, lang: str) -> InlineKeyboardMarkup:
    """The single place that builds the main menu (Mini App button only when
    ``miniapp_button_shown``; the step-by-step search button only without that button —
    searching takes place in the app — and with the places service)."""
    app = miniapp_button_shown(services)
    return keyboards.main_menu_keyboard(
        services.translator,
        lang,
        services.miniapp_url if app else None,
        search=services.places is not None and not app,
    )


def main_menu_view(services: BotServices, profile: UserProfile) -> tuple[str, InlineKeyboardMarkup]:
    lang = profile.language
    return services.translator.t("menu.title", lang), main_menu_markup(services, lang)


def help_text(services: BotServices, lang: str) -> str:
    """What the bot can do now, described through its buttons (no slash commands).

    The search button is described only when it is in the menu (places configured, no Mini
    App button), the Mini App button only when the menu shows it (``miniapp_button_shown``).
    With that button the text says that searching takes place in the app, and names flights
    and trains only while their search is on (``FLIGHTS_ENABLED``, ``TRAINS_ENABLED``).
    """
    t = services.translator
    app = miniapp_button_shown(services)
    lines = [t.t("help.text_app" if app else "help.text", lang)]
    if services.places is not None and not app:
        lines.append(t.t("help.search", lang))
    if app:
        lines.append(t.t("help.miniapp", lang))
        if services.settings.flights_enabled:
            lines.append(t.t("help.app_flights", lang))
        if services.settings.trains_enabled:
            lines.append(t.t("help.app_trains", lang))
    lines.append(t.t("help.buttons", lang))
    return "\n".join(lines)


def help_view(services: BotServices, profile: UserProfile) -> tuple[str, InlineKeyboardMarkup]:
    t, lang = services.translator, profile.language
    return help_text(services, lang), keyboards.back_to_menu_keyboard(t, lang)


def settings_view(services: BotServices, profile: UserProfile) -> tuple[str, InlineKeyboardMarkup]:
    """Current settings. Only the language is editable here.

    The home airport is shown as stored (an IATA code); choosing it needs the
    ``places`` service. Notification consent is shown only.
    """
    t, lang, stored = services.translator, profile.language, profile.settings
    language_name = t.t(f"language.name.{lang}", lang)
    airport = (
        t.t("settings.home_airport", lang, airport=stored.home_airport)
        if stored.home_airport
        else t.t("settings.home_airport_not_set", lang)
    )
    notifications_key = (
        "settings.notifications_on" if stored.notifications_opt_in else "settings.notifications_off"
    )
    notifications = t.t(notifications_key, lang)
    text = "\n".join(
        [
            t.t("settings.title", lang),
            t.t("settings.language", lang, language_name=language_name),
            airport,
            notifications,
        ]
    )
    return text, keyboards.settings_keyboard(t, lang)


def language_view(services: BotServices, profile: UserProfile) -> tuple[str, InlineKeyboardMarkup]:
    t, lang = services.translator, profile.language
    return t.t("language.prompt", lang), keyboards.language_keyboard(t, lang)


def privacy_texts(services: BotServices, lang: str) -> tuple[str, ...]:
    """The privacy notice as two or three messages (one would exceed Telegram's
    4096 characters in some languages):

    1. the bot (``privacy.text``);
    2. the Mini App (``privacy.miniapp``: sign-in with ``initData``, the session, settings,
       logs and rate limits) — always, because the app can be opened without the menu
       button too (e.g. from the bot's profile) — and, only while ``TRAINS_ENABLED`` is
       on, what the train search sends to OJP 2.0 (``privacy.trains``). With the switch
       off nothing is sent to OJP, so the text does not mention it;
    3. only while ``FLIGHTS_ENABLED`` is on, the flight search (``privacy.flights``):
       Travelpayouts, cached data, hidden prices, the Aviasales link. It describes
       the estimates search; Travelpayouts GraphQL (``FLIGHT_OBSERVATIONS_ENABLED``, off)
       also gets the exact days, so the text must be updated before that is turned on.
    """
    t = services.translator
    session_hours = max(1, math.ceil(services.settings.session_ttl / 3600))
    app = [t.t("privacy.miniapp", lang, session_hours=session_hours)]
    if services.settings.trains_enabled:
        app.append(t.t("privacy.trains", lang))
    texts = [t.t("privacy.text", lang), "\n\n".join(app)]
    if services.settings.flights_enabled:
        texts.append(t.t("privacy.flights", lang))
    return tuple(texts)


async def _send_privacy(
    update: Update, services: BotServices, lang: str, markup: InlineKeyboardMarkup | None
) -> None:
    """All privacy messages; the keyboard (if any) goes under the last one.

    A pressed button's message becomes the first part (``edit_or_reply``); the others are
    sent as new messages below it.
    """
    first, *others = privacy_texts(services, lang)
    await edit_or_reply(update, first)
    message: Message | None = update.effective_message
    if message is not None:
        for text in others[:-1]:
            await reply(message, text)
        await reply(message, others[-1], markup)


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


async def privacy_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The privacy notice. Read-only: reading it does not register the user.

    A user without a record gets the notice in Telegram's language and no menu button
    (the button would register them).
    """
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or user.is_bot:
        return
    profile = await stored_user(update, context)
    services = get_services(context)
    if profile is None:
        await _send_privacy(update, services, display_language(update, context, None), None)
        return
    lang = profile.language
    markup = keyboards.back_to_menu_keyboard(services.translator, lang)
    await _send_privacy(update, services, lang, markup)


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    profile = await current_user(update, context)
    message = update.effective_message
    if message is None:
        return
    if profile is None:
        await _reply_start_again(update, context)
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
    menu_values = (*_MENU_VIEWS, callbacks.MENU_PRIVACY)
    if data is None or data.namespace != callbacks.MENU or data.value not in menu_values:
        await unknown_callback(update, context)
        return
    profile = await current_user(update, context)
    if profile is None:
        await no_record_callback(update, context)
        return
    await answer_callback(query)
    services = get_services(context)
    if data.value == callbacks.MENU_PRIVACY:
        lang = profile.language
        markup = keyboards.back_to_menu_keyboard(services.translator, lang)
        await _send_privacy(update, services, lang, markup)
        return
    text, markup = _MENU_VIEWS[data.value](services, profile)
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
    if await current_user(update, context) is None:  # never creates a record
        await no_record_callback(update, context)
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
    if query is None:
        return
    profile = await stored_user(update, context)
    lang = display_language(update, context, profile)
    await answer_callback(query, get_services(context).translator.t("errors.unknown_action", lang))


async def no_record_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A button pressed by someone without a record (e.g. after ``/deletedata``).

    Nothing is created: a short "send /start" notice, and the old message is replaced
    by the same text without buttons, so its dead buttons disappear.
    """
    query = update.callback_query
    if query is None:
        return
    text = start_again_text(update, context)
    await answer_callback(query, text)
    await edit_or_reply(update, text)


# --- helpers ---------------------------------------------------------------------------


async def _reply_start_again(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is not None:
        await reply(message, start_again_text(update, context))


async def _send_view(update: Update, context: ContextTypes.DEFAULT_TYPE, view: View) -> None:
    profile = await current_user(update, context)
    message = update.effective_message
    if message is None:
        return
    if profile is None:
        await _reply_start_again(update, context)
        return
    text, markup = view(get_services(context), profile)
    await reply(message, text, markup)
