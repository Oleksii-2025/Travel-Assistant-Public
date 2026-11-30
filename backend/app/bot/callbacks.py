"""Compact, validated ``callback_data`` for inline buttons.

Format: ``<namespace>:<value>`` (e.g. ``lang:fr``). Telegram limits callback data to
64 bytes; we accept only short ASCII tokens so that data coming back from a client
can never smuggle anything else into handlers. Anything that does not parse is
ignored by the caller.
"""

from __future__ import annotations

import re
from typing import Final, NamedTuple

MAX_CALLBACK_DATA_BYTES: Final = 64

# Namespaces and values used by the handlers.
LANGUAGE: Final = "lang"  # lang:<language code>
MENU: Final = "menu"  # menu:<item>
MENU_MAIN: Final = "main"
MENU_SETTINGS: Final = "settings"
MENU_HELP: Final = "help"
MENU_LANGUAGE: Final = "language"
MENU_PRIVACY: Final = "privacy"
MENU_ITEMS: Final = frozenset({MENU_MAIN, MENU_SETTINGS, MENU_HELP, MENU_LANGUAGE, MENU_PRIVACY})
DELETE: Final = "deletedata"
DELETE_ASK: Final = "ask"
DELETE_CANCEL: Final = "cancel"
DELETE_CONFIRM: Final = "confirm"
# Place codes in buttons are only offers made by the ``places`` service in this dialog; the
# handler checks them again before use.
SEARCH: Final = "search"
SEARCH_START: Final = "start"
SEARCH_FROM_CH: Final = "from"
SEARCH_TO_CH: Final = "to"
SEARCH_AIRPORT: Final = "ap"  # search:ap.<IATA>
SEARCH_PLACE: Final = "pl"  # search:pl.<IATA>
SEARCH_ONE_WAY: Final = "oneway"
SEARCH_RETURN: Final = "return"
SEARCH_CONFIRM: Final = "confirm"
SEARCH_EDIT: Final = "edit"
SEARCH_CANCEL: Final = "cancel"
_PART: Final = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
_VALUE: Final = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")


class CallbackData(NamedTuple):
    namespace: str
    value: str


def encode(namespace: str, value: str) -> str:
    if not _PART.match(namespace) or not _VALUE.match(value):
        raise ValueError("invalid callback namespace or value")
    data = f"{namespace}:{value}"
    if len(data.encode("ascii")) > MAX_CALLBACK_DATA_BYTES:  # pragma: no cover - bounded above
        raise ValueError("callback data too long")
    return data


def decode(data: object) -> CallbackData | None:
    """Parse callback data from Telegram; ``None`` for anything unexpected."""
    if not isinstance(data, str) or len(data) > MAX_CALLBACK_DATA_BYTES:
        return None
    namespace, sep, value = data.partition(":")
    if not sep or not _PART.match(namespace) or not _VALUE.match(value):
        return None
    return CallbackData(namespace, value)
