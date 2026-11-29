"""Keyboard builders. Texts come from the Translator; callback data from ``callbacks``.
Language picker, main menu, settings and "back" keyboards.
"""

from __future__ import annotations

from collections.abc import Sequence

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot import callbacks
from app.bot.services import TranslatorPort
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


def main_menu_keyboard(translator: TranslatorPort, language: str) -> InlineKeyboardMarkup:
    return inline_keyboard(
        [
            [(translator.t("menu.settings", language), callbacks.MENU, callbacks.MENU_SETTINGS)],
            [(translator.t("menu.help", language), callbacks.MENU, callbacks.MENU_HELP)],
        ]
    )


def settings_keyboard(translator: TranslatorPort, language: str) -> InlineKeyboardMarkup:
    return inline_keyboard(
        [
            [
                (
                    translator.t("settings.change_language", language),
                    callbacks.MENU,
                    callbacks.MENU_LANGUAGE,
                )
            ],
            [(translator.t("menu.back", language), callbacks.MENU, callbacks.MENU_MAIN)],
        ]
    )


def back_to_menu_keyboard(translator: TranslatorPort, language: str) -> InlineKeyboardMarkup:
    return inline_keyboard(
        [[(translator.t("menu.back", language), callbacks.MENU, callbacks.MENU_MAIN)]]
    )
