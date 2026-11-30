"""Keyboard builders. Texts come from the Translator; callback data from ``callbacks``.

Language picker, main menu, settings and "back" keyboards. The
Mini App button in the main menu (only with ``MINIAPP_URL``). Privacy and
data deletion in settings, deletion confirmation. The search button in
the main menu (only when the search dialog can work) and the dialog's keyboards.
"""

from __future__ import annotations

from collections.abc import Sequence

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from app.bot import callbacks
from app.bot.services import PlaceOption, TranslatorPort
from app.modules.i18n.languages import SUPPORTED_LANGUAGES

ButtonSpec = tuple[str, str, str]  # (label, callback namespace, callback value)

CURRENT_MARK = "✓ "
_LANGUAGE_ROWS: tuple[tuple[str, ...], ...] = (
    SUPPORTED_LANGUAGES[:3],
    SUPPORTED_LANGUAGES[3:],
)


def inline_keyboard(rows: Sequence[Sequence[ButtonSpec]]) -> InlineKeyboardMarkup:
    """Inline keyboard whose callback data is always valid ``callbacks`` data."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(label, callback_data=callbacks.encode(namespace, value))
                for label, namespace, value in row
            ]
            for row in rows
        ]
    )


def language_keyboard(translator: TranslatorPort, current: str | None) -> InlineKeyboardMarkup:
    """Native language names (same in every locale); the current one is marked."""
    rows = [
        [
            (
                (CURRENT_MARK if code == current else "")
                + translator.t(f"language.name.{code}", current),
                callbacks.LANGUAGE,
                code,
            )
            for code in row
        ]
        for row in _LANGUAGE_ROWS
    ]
    return inline_keyboard(rows)


def main_menu_keyboard(
    translator: TranslatorPort,
    language: str,
    miniapp_url: str | None = None,
    *,
    search: bool = False,
) -> InlineKeyboardMarkup:
    """The Mini App button (``web_app``, which passes ``initData`` to the app) is shown only
    when ``miniapp_url`` is set — ``Settings.miniapp_url``, already validated at start-up
    (https, host, no credentials, query or fragment)."""
    search_, settings, help_ = inline_keyboard(
        [
            [(translator.t("menu.search", language), callbacks.SEARCH, callbacks.SEARCH_START)],
            [(translator.t("menu.settings", language), callbacks.MENU, callbacks.MENU_SETTINGS)],
            [(translator.t("menu.help", language), callbacks.MENU, callbacks.MENU_HELP)],
        ]
    ).inline_keyboard
    rows = [search_] if search else []
    rows.append(settings)
    if miniapp_url:
        miniapp = InlineKeyboardButton(
            translator.t("menu.open_miniapp", language), web_app=WebAppInfo(miniapp_url)
        )
        rows.append([miniapp])
    rows.append(help_)
    return InlineKeyboardMarkup(rows)


def without_web_app(markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup | None:
    """The same keyboard without its Web App buttons, or ``None`` if it has none."""
    if not any(button.web_app for row in markup.inline_keyboard for button in row):
        return None
    rows = [[b for b in row if b.web_app is None] for row in markup.inline_keyboard]
    return InlineKeyboardMarkup([row for row in rows if row])


def settings_keyboard(translator: TranslatorPort, language: str) -> InlineKeyboardMarkup:
    t = translator.t
    return inline_keyboard(
        [
            [(t("settings.change_language", language), callbacks.MENU, callbacks.MENU_LANGUAGE)],
            [(t("privacy.button", language), callbacks.MENU, callbacks.MENU_PRIVACY)],
            [(t("deletedata.button", language), callbacks.DELETE, callbacks.DELETE_ASK)],
            [(t("menu.back", language), callbacks.MENU, callbacks.MENU_MAIN)],
        ]
    )


def delete_confirm_keyboard(
    translator: TranslatorPort, language: str, nonce: str
) -> InlineKeyboardMarkup:
    """Confirm (carries only a one-time random nonce, see ``deletion_requests``) and Cancel."""
    t = translator.t
    confirm = f"{callbacks.DELETE_CONFIRM}.{nonce}"
    return inline_keyboard(
        [
            [(t("deletedata.confirm", language), callbacks.DELETE, confirm)],
            [(t("deletedata.cancel", language), callbacks.DELETE, callbacks.DELETE_CANCEL)],
        ]
    )


def back_to_menu_keyboard(translator: TranslatorPort, language: str) -> InlineKeyboardMarkup:
    return inline_keyboard(
        [[(translator.t("menu.back", language), callbacks.MENU, callbacks.MENU_MAIN)]]
    )




def place_label(place: PlaceOption) -> str:
    """``Name (CODE)``: the name as localized by ``places``; same format in every language."""
    return f"{place.name} ({place.code})"


def _search_cancel_row(translator: TranslatorPort, language: str) -> list[ButtonSpec]:
    return [(translator.t("search.cancel", language), callbacks.SEARCH, callbacks.SEARCH_CANCEL)]


def search_cancel_keyboard(translator: TranslatorPort, language: str) -> InlineKeyboardMarkup:
    return inline_keyboard([_search_cancel_row(translator, language)])


def search_direction_keyboard(translator: TranslatorPort, language: str) -> InlineKeyboardMarkup:
    t = translator.t
    return inline_keyboard(
        [
            [
                (
                    t("search.direction_from_switzerland", language),
                    callbacks.SEARCH,
                    callbacks.SEARCH_FROM_CH,
                ),
                (
                    t("search.direction_to_switzerland", language),
                    callbacks.SEARCH,
                    callbacks.SEARCH_TO_CH,
                ),
            ],
            _search_cancel_row(translator, language),
        ]
    )


def search_places_keyboard(
    translator: TranslatorPort, language: str, namespace_value: str, places: Sequence[PlaceOption]
) -> InlineKeyboardMarkup:
    rows: list[list[ButtonSpec]] = [
        [
            (
                place_label(place),
                callbacks.SEARCH,
                f"{namespace_value}.{place.code}",
            )
        ]
        for place in places
    ]
    rows.append(_search_cancel_row(translator, language))
    return inline_keyboard(rows)


def search_trip_type_keyboard(translator: TranslatorPort, language: str) -> InlineKeyboardMarkup:
    t = translator.t
    return inline_keyboard(
        [
            [
                (t("search.one_way", language), callbacks.SEARCH, callbacks.SEARCH_ONE_WAY),
                (t("search.round_trip", language), callbacks.SEARCH, callbacks.SEARCH_RETURN),
            ],
            _search_cancel_row(translator, language),
        ]
    )


def search_summary_keyboard(translator: TranslatorPort, language: str) -> InlineKeyboardMarkup:
    t = translator.t
    return inline_keyboard(
        [
            [(t("search.confirm", language), callbacks.SEARCH, callbacks.SEARCH_CONFIRM)],
            [(t("search.edit", language), callbacks.SEARCH, callbacks.SEARCH_EDIT)],
            _search_cancel_row(translator, language),
        ]
    )
