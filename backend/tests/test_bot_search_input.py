"""Checks of the user's input in the search dialog.

Pure functions (no Telegram, no clock, no database). The dialog itself is wired in
later; see app/bot/search_input.py for what is deliberately left to ``places``.
"""

from __future__ import annotations

from datetime import date

import pytest

from app.bot import search_input as si
from app.modules.i18n import SUPPORTED_LANGUAGES, load_catalog

TODAY = date(2026, 12, 1)


# --- dates --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("01.12.2026", date(2026, 12, 1)),  # today is allowed
        ("24.12.2026", date(2026, 12, 24)),
        ("  5.3.2027 ", date(2027, 3, 5)),
        ("29.02.2028", date(2028, 2, 29)),  # leap year
    ],
)
def test_departure_date_accepts_real_dates_from_today(text: str, expected: date) -> None:
    assert si.parse_departure_date(text, TODAY) == si.DateResult(value=expected)


@pytest.mark.parametrize(
    "text",
    [
        "",
        None,
        "tomorrow",
        "2026-12-24",
        "24/12/2026",
        "24.12.26",
        "24.12.2026.",
        "31.02.2027",
        "29.02.2027",  # not a leap year
        "00.01.2027",
        "15.13.2027",
        "1.1.2027 10:00",
        "２４.１２.２０２６",  # full-width digits: only ASCII digits are accepted
    ],
)
def test_departure_date_rejects_invalid_input(text: str | None) -> None:
    result = si.parse_departure_date(text, TODAY)
    assert result.value is None
    assert result.error == si.INVALID_DATE


@pytest.mark.parametrize("text", ["30.11.2026", "01.01.2026", "31.12.1999"])
def test_departure_date_in_the_past_is_rejected(text: str) -> None:
    assert si.parse_departure_date(text, TODAY) == si.DateResult(error=si.DATE_IN_PAST)


def test_return_date_same_day_is_allowed() -> None:
    departure = date(2026, 12, 20)
    result = si.parse_return_date("20.12.2026", TODAY, departure)
    assert result == si.DateResult(value=departure)


def test_return_date_before_departure_is_rejected() -> None:
    result = si.parse_return_date("19.12.2026", TODAY, date(2026, 12, 20))
    assert result == si.DateResult(error=si.RETURN_BEFORE_DEPARTURE)


def test_return_date_in_the_past_is_reported_as_past() -> None:
    result = si.parse_return_date("30.11.2026", TODAY, date(2026, 12, 20))
    assert result == si.DateResult(error=si.DATE_IN_PAST)


def test_return_date_invalid_is_reported_as_invalid() -> None:
    result = si.parse_return_date("32.12.2026", TODAY, date(2026, 12, 20))
    assert result == si.DateResult(error=si.INVALID_DATE)


def test_format_date_matches_the_prompt_format() -> None:
    assert si.format_date(date(2027, 3, 5)) == "05.03.2027"
    assert si.parse_departure_date(si.format_date(date(2027, 3, 5)), TODAY).value == date(
        2027, 3, 5
    )


# --- places -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ZRH", "ZRH"),
        ("  lis  ", "lis"),  # case is left to ``places``
        ("New   York", "New York"),
        ("Zürich", "Zürich"),
        ("Москва", "Москва"),
        ("x" * si.MAX_PLACE_QUERY_LENGTH, "x" * si.MAX_PLACE_QUERY_LENGTH),
    ],
)
def test_place_query_is_cleaned_not_resolved(text: str, expected: str) -> None:
    assert si.clean_place_query(text) == si.PlaceQueryResult(query=expected)


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "   ",
        "x" * (si.MAX_PLACE_QUERY_LENGTH + 1),
        "ZRH\x00",
        "Z​RH",  # zero-width space (format character)
        "Paris‮",  # right-to-left override
    ],
)
def test_place_query_rejects_empty_long_or_hidden_characters(text: str | None) -> None:
    assert si.clean_place_query(text) == si.PlaceQueryResult(error=si.UNKNOWN_PLACE)


@pytest.mark.parametrize(
    ("origin", "destination", "error"),
    [
        ("ZRH", "ZRH", si.SAME_PLACE),
        ("zrh", " ZRH ", si.SAME_PLACE),
        ("ZRH", "GVA", None),
    ],
)
def test_same_place_is_rejected(origin: str, destination: str, error: str | None) -> None:
    assert si.check_different_places(origin, destination) == error


# --- error keys exist in every language ---------------------------------------------------


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_every_error_key_is_translated(language: str) -> None:
    catalog = load_catalog()[language]
    for key in (
        si.INVALID_DATE,
        si.DATE_IN_PAST,
        si.RETURN_BEFORE_DEPARTURE,
        si.UNKNOWN_PLACE,
        si.SAME_PLACE,
    ):
        assert catalog.get(key), (language, key)
