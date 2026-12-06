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
# Data deletion: deletedata:ask | deletedata:cancel | deletedata:confirm.<nonce>
# The nonce is random and one-time; what it means is kept server-side
# (``app.bot.deletion_requests``), never in the button.
DELETE: Final = "deletedata"
DELETE_ASK: Final = "ask"
DELETE_CANCEL: Final = "cancel"
DELETE_CONFIRM: Final = "confirm"
# Search dialog: search:<step value>. Place codes in buttons are only offers made by
# the ``places`` service in this dialog; the handler checks them again before use.
SEARCH: Final = "search"
SEARCH_START: Final = "start"
SEARCH_FROM_CH: Final = "from"
SEARCH_TO_CH: Final = "to"
SEARCH_AIRPORT: Final = "ap"  # search:ap.<IATA>
SEARCH_PLACE: Final = "pl"  # search:pl.<IATA>
SEARCH_ONE_WAY: Final = "oneway"
SEARCH_RETURN: Final = "return"
SEARCH_CONFIRM: Final = "confirm"
SEARCH_CANCEL: Final = "cancel"
SEARCH_BACK: Final = "back"  # the previous step (or the summary, once reached)
# Date calendar: search:d.YYYYMMDD (a day), search:m.YYYYMM (show a month),
# search:nop (a label cell: title, weekday, empty or unavailable day; does nothing).
SEARCH_DAY: Final = "d"
SEARCH_MONTH: Final = "m"
SEARCH_NOOP: Final = "nop"
SEARCH_KEEP: Final = "keep"  # keep the value already entered at a typed step
# Place step: search:qc.<city code> (quick choice) and search:other (type another place).
SEARCH_QUICK: Final = "qc"
SEARCH_OTHER_PLACE: Final = "other"
# Targeted editing from the summary: search:ed.<field>, one per SearchDraft field.
SEARCH_EDIT: Final = "ed"
EDIT_DIRECTION: Final = "dir"
EDIT_AIRPORT: Final = "ap"
EDIT_PLACE: Final = "pl"
EDIT_TRIP_TYPE: Final = "trip"
EDIT_DEPARTURE: Final = "dep"
EDIT_RETURN: Final = "ret"
EDIT_FIELDS: Final = (
    EDIT_DIRECTION,
    EDIT_AIRPORT,
    EDIT_PLACE,
    EDIT_TRIP_TYPE,
    EDIT_DEPARTURE,
    EDIT_RETURN,
)
# Every keyboard of an open search dialog carries a version: search:<value>-<version>.
# The version is random (``secrets``), changes with every rendered step and is kept
# server-side in the draft; a button whose version is not the current one is outdated
# (an older message, a step already answered, a second quick press) and changes nothing.
# It carries no personal data and nothing from the draft. "search:start" (main menu)
# opens a dialog and is not versioned.
VERSION_SEPARATOR: Final = "-"
VERSION_PATTERN: Final = r"[0-9a-f]{8}"
_VERSION: Final = re.compile(rf"^{VERSION_PATTERN}$")


def with_version(value: str, version: str) -> str:
    """``value-version`` (the longest search value plus 9 characters: well within the
    40-character value limit and Telegram's 64-byte callback data limit)."""
    if not _VERSION.match(version):
        raise ValueError("invalid callback version")
    return f"{value}{VERSION_SEPARATOR}{version}"


def split_version(value: str) -> tuple[str, str | None]:
    """``(value, version)``; ``version`` is ``None`` if ``value`` carries none."""
    base, sep, version = value.rpartition(VERSION_SEPARATOR)
    if sep and _VERSION.match(version):
        return base, version
    return value, None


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
