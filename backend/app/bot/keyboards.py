"""Keyboard builders. Texts come from the Translator; callback data from ``callbacks``."""

from __future__ import annotations

from collections.abc import Sequence

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot import callbacks

ButtonSpec = tuple[str, str, str]  # (label, callback namespace, callback value)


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
