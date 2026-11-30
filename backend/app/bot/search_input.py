"""Checks of what the user types in the search dialog.

Pure functions, no Telegram and no I/O, so the dialog handlers stay thin and every
rule is tested on its own. What is NOT here, on purpose:

* whether a place exists and which code it has — the ``places`` service
  decides; this module only cleans the text the user typed;
* the list of Swiss airports — also ``places`` (ZRH, GVA, BSL; the Basel code is to be
  confirmed);
* "today" — the caller passes it in (which time zone counts as "today" is decided when
  the dialog is wired in), so these checks never read a clock themselves.

Each check returns a result with an i18n error key (``errors.*``, present in all five
locales) instead of raising, so the dialog can answer in the user's
language and ask again.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Final

# Error keys (already in all five locales).
INVALID_DATE: Final = "errors.invalid_date"
DATE_IN_PAST: Final = "errors.date_in_past"
RETURN_BEFORE_DEPARTURE: Final = "errors.return_before_departure"
UNKNOWN_PLACE: Final = "errors.unknown_place"
SAME_PLACE: Final = "errors.same_place"

# DD.MM.YYYY as in the prompts; one-digit day or month is accepted ("5.3.2027").
# ASCII digits only: in Python ``\d`` would also match other Unicode digits.
_DATE: Final = re.compile(r"^([0-9]{1,2})\.([0-9]{1,2})\.([0-9]{4})$")
# A place query: what the user typed, to be resolved by ``places``. Long enough for
# "Saint-Louis (EuroAirport Basel-Mulhouse-Freiburg)", short enough to bound lookups.
MAX_PLACE_QUERY_LENGTH: Final = 64


@dataclass(frozen=True)
class DateResult:
    value: date | None = None
    error: str | None = None


@dataclass(frozen=True)
class PlaceQueryResult:
    query: str | None = None
    error: str | None = None


def parse_departure_date(text: str | None, today: date) -> DateResult:
    """The outbound date: a real calendar date, not before ``today``."""
    parsed = _parse_date(text)
    if parsed is None:
        return DateResult(error=INVALID_DATE)
    if parsed < today:
        return DateResult(error=DATE_IN_PAST)
    return DateResult(value=parsed)


def parse_return_date(text: str | None, today: date, departure: date) -> DateResult:
    """The return date: a real date, not in the past, not before the outbound date.

    The same day as the outbound date is allowed (a day trip).
    """
    parsed = _parse_date(text)
    if parsed is None:
        return DateResult(error=INVALID_DATE)
    if parsed < today:
        return DateResult(error=DATE_IN_PAST)
    if parsed < departure:
        return DateResult(error=RETURN_BEFORE_DEPARTURE)
    return DateResult(value=parsed)


def clean_place_query(text: str | None) -> PlaceQueryResult:
    """The user's place text, cleaned for the ``places`` lookup — or ``unknown_place``.

    Whitespace is collapsed; control and format characters, empty input and overly
    long input are rejected. Whether the place exists is not decided here.
    """
    if text is None:
        return PlaceQueryResult(error=UNKNOWN_PLACE)
    if any(unicodedata.category(ch) in {"Cc", "Cf"} and ch not in "\t\n\r " for ch in text):
        return PlaceQueryResult(error=UNKNOWN_PLACE)
    query = " ".join(text.split())
    if not query or len(query) > MAX_PLACE_QUERY_LENGTH:
        return PlaceQueryResult(error=UNKNOWN_PLACE)
    return PlaceQueryResult(query=query)


def check_different_places(origin_code: str, destination_code: str) -> str | None:
    """``same_place`` if both ends are the same place (codes as resolved by ``places``)."""
    if origin_code.strip().upper() == destination_code.strip().upper():
        return SAME_PLACE
    return None


def format_date(value: date) -> str:
    """DD.MM.YYYY, the format of the prompts (used in the summary)."""
    return value.strftime("%d.%m.%Y")


def _parse_date(text: str | None) -> date | None:
    if text is None:
        return None
    match = _DATE.match(text.strip())
    if match is None:
        return None
    day, month, year = (int(part) for part in match.groups())
    try:
        return date(year, month, day)
    except ValueError:  # 31.02., 29.02. outside a leap year, month 13, ...
        return None
