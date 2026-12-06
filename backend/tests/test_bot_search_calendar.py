"""Search dialog: the date calendar (outbound and return date steps).

* Unit tests of ``keyboards.search_calendar_keyboard``: weeks from Monday, month
  lengths (leap years), unavailable days, month arrows, year boundaries, localization.
* Dialog tests through the real Application (mocked Bot API, ``FakePlaces``): choosing
  dates, moving between months, the limits (today in Zurich, return not before the
  outbound date), editing from the summary, Back / Cancel, outdated buttons.

"Today" is controlled with the dialog's clock (``zurich_clock``, default 2026-12-01
12:00 in Zurich); nothing depends on the real date.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest

from app.bot import callbacks, keyboards
from app.bot.handlers import search as search_module
from app.modules.i18n import SUPPORTED_LANGUAGES, Translator, load_catalog
from tests.test_bot_search import (
    FakePlaces,
    S,
    SearchBot,
    make_search_bot,
    zurich_clock,  # noqa: F401 - autouse fixture: "today" is 2026-12-01 in Zurich
)
from tests.test_bot_search_navigation import (
    _full,
    _summary_text,
    _until_departure,
    _until_trip_type,
)

DAY = re.compile(r"^search:d\.\d{8}$")
COMMAND = re.compile(r"/[A-Za-z]")


@pytest.fixture
def translator() -> Translator:
    return Translator(load_catalog(), strict=True)


@pytest.fixture
def places() -> FakePlaces:
    return FakePlaces()


@pytest.fixture
def bot(places: FakePlaces) -> Iterator[SearchBot]:
    with make_search_bot(places) as built:
        yield built


def _set_today(request: pytest.FixtureRequest, day: date, hour_utc: int = 11) -> None:
    clock = request.getfixturevalue("zurich_clock")
    clock["now"] = datetime(day.year, day.month, day.day, hour_utc, 0, tzinfo=UTC)


def _rows(markup: Any) -> list[list[tuple[str, str | None]]]:
    return [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard]


def _calendar(
    translator: Translator,
    month: date,
    earliest: date,
    *,
    language: str = "en",
    selected: date | None = None,
) -> list[list[tuple[str, str | None]]]:
    markup = keyboards.search_calendar_keyboard(
        translator, language, month=month, earliest=earliest, selected=selected
    )
    return _rows(markup)


def _days(rows: list[list[tuple[str, str | None]]]) -> list[str]:
    return [label for row in rows for label, data in row if data and DAY.match(data)]


def _week_rows(rows: list[list[tuple[str, str | None]]]) -> list[list[tuple[str, str | None]]]:
    return rows[2:-1]  # after title and weekdays, before Back / Cancel


def _draft(bot: SearchBot) -> search_module.SearchDraft:
    draft = bot.draft()
    assert isinstance(draft, search_module.SearchDraft)
    return draft


def _title(bot: SearchBot) -> str:
    return bot.last_buttons()[1][0]


def _day_labels(bot: SearchBot) -> list[str]:
    return [label for label, data in bot.last_buttons() if data and DAY.match(data)]


# --- the keyboard ------------------------------------------------------------------------


def test_weeks_start_on_monday(translator: Translator) -> None:
    rows = _calendar(translator, date(2027, 2, 1), date(2027, 1, 1))
    assert [label for label, _ in rows[1]] == ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
    # 1 February 2027 is a Monday: first cell of the first week; 28 is a Sunday.
    weeks = _week_rows(rows)
    assert weeks[0][0] == ("1", "search:d.20270201")
    assert weeks[-1][-1] == ("28", "search:d.20270228")
    assert all(len(week) == 7 for week in weeks)


def test_days_before_the_first_of_the_month_are_empty(translator: Translator) -> None:
    # 1 December 2026 is a Tuesday: Monday's cell is empty and inert.
    weeks = _week_rows(_calendar(translator, date(2026, 12, 1), date(2026, 12, 1)))
    assert weeks[0][0] == (keyboards.CALENDAR_EMPTY, "search:nop")
    assert weeks[0][1] == ("1", "search:d.20261201")


@pytest.mark.parametrize(
    ("month", "days"),
    [
        (date(2027, 1, 1), 31),
        (date(2027, 2, 1), 28),
        (date(2028, 2, 1), 29),  # leap year
        (date(2100, 2, 1), 28),  # divisible by 100, not by 400: no leap year
        (date(2000, 2, 1), 29),  # divisible by 400: leap year
        (date(2027, 4, 1), 30),
        (date(2026, 12, 1), 31),
    ],
)
def test_number_of_days_in_a_month(translator: Translator, month: date, days: int) -> None:
    rows = _calendar(translator, month, date(1999, 1, 1))
    assert _days(rows) == [str(n) for n in range(1, days + 1)]


def test_days_before_the_earliest_date_are_unavailable(translator: Translator) -> None:
    rows = _calendar(translator, date(2026, 12, 1), date(2026, 12, 15))
    cells = [cell for week in _week_rows(rows) for cell in week]
    unavailable = [c for c in cells if c[0] == keyboards.CALENDAR_UNAVAILABLE]
    assert len(unavailable) == 14  # 1..14 December
    assert all(data == "search:nop" for _, data in unavailable)
    assert _days(rows) == [str(n) for n in range(15, 32)]


def test_no_previous_arrow_into_a_month_that_has_passed(translator: Translator) -> None:
    rows = _calendar(translator, date(2026, 12, 1), date(2026, 12, 15))
    assert rows[0][0] == (keyboards.CALENDAR_EMPTY, "search:nop")
    assert rows[0][2] == (keyboards.CALENDAR_NEXT, "search:m.202701")


def test_arrows_cross_the_year(translator: Translator) -> None:
    january = _calendar(translator, date(2027, 1, 1), date(2026, 12, 31))
    assert january[0] == [
        (keyboards.CALENDAR_PREVIOUS, "search:m.202612"),
        ("January 2027", "search:nop"),
        (keyboards.CALENDAR_NEXT, "search:m.202702"),
    ]
    december = _calendar(translator, date(2026, 12, 1), date(2026, 12, 31))
    assert december[0][2] == (keyboards.CALENDAR_NEXT, "search:m.202701")


def test_no_upper_limit_on_the_months(translator: Translator) -> None:
    far = _calendar(translator, date(2031, 6, 1), date(2026, 12, 1))
    assert far[0][2] == (keyboards.CALENDAR_NEXT, "search:m.203107")


def test_selected_day_is_marked(translator: Translator) -> None:
    rows = _calendar(translator, date(2027, 1, 1), date(2026, 12, 1), selected=date(2027, 1, 15))
    assert ("✓15", "search:d.20270115") in [cell for week in _week_rows(rows) for cell in week]
    assert _days(rows).count("✓15") == 1


@pytest.mark.parametrize(
    ("language", "title", "weekdays"),
    [
        ("fr", "Décembre 2026", ["Lu", "Ma", "Me", "Je", "Ve", "Sa", "Di"]),
        ("de", "Dezember 2026", ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]),
        ("it", "Dicembre 2026", ["Lu", "Ma", "Me", "Gi", "Ve", "Sa", "Do"]),
        ("en", "December 2026", ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]),
        ("ru", "Декабрь 2026", ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]),
    ],
)
def test_calendar_in_every_language(
    translator: Translator, language: str, title: str, weekdays: list[str]
) -> None:
    rows = _calendar(translator, date(2026, 12, 1), date(2026, 12, 1), language=language)
    assert rows[0][1][0] == title
    assert [label for label, _ in rows[1]] == weekdays
    assert rows[-1] == [
        (translator.t("search.back", language), "search:back"),
        (translator.t("search.cancel", language), "search:cancel"),
    ]


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_locales_have_twelve_months_and_seven_weekdays(language: str) -> None:
    messages = load_catalog()[language]
    months = messages["calendar.months"].split()
    weekdays = messages["calendar.weekdays"].split()
    assert len(months) == 12 and len(set(months)) == 12
    assert len(weekdays) == 7 and len(set(weekdays)) == 7
    for key in ("calendar.months", "calendar.weekdays", "search.departure_date_prompt"):
        assert not COMMAND.search(messages[key])
    # The prompts no longer ask for a typed format: the calendar is the main way.
    for key in ("search.departure_date_prompt", "search.return_date_prompt"):
        assert not re.search(r"[DJTGД]{2}\.[MМ]{2}", messages[key]), key


def test_every_calendar_callback_fits_telegram_with_its_version(translator: Translator) -> None:
    markup = keyboards.search_calendar_keyboard(
        translator,
        "ru",
        month=date(2027, 12, 1),
        earliest=date(2027, 12, 1),
        selected=date(2027, 12, 31),
        keep="31.12.2027",
    )
    stamped = keyboards.with_search_version(markup, "0123abcd")
    data = [b.callback_data for row in stamped.inline_keyboard for b in row]
    assert all(isinstance(d, str) and d.endswith("-0123abcd") for d in data)
    assert max(len(d.encode()) for d in data if d) <= callbacks.MAX_CALLBACK_DATA_BYTES
    assert all(callbacks.decode(d) is not None for d in data)


# --- the dialog: showing and choosing ----------------------------------------------------


def test_outbound_calendar_opens_on_the_current_month(
    bot: SearchBot, request: pytest.FixtureRequest
) -> None:
    _set_today(request, date(2026, 12, 15))
    bot.run_steps(*_until_departure(bot))

    assert bot.last_text() == bot.t.t("search.departure_date_prompt", "en")
    assert _title(bot) == "December 2026"
    assert _day_labels(bot) == [str(n) for n in range(15, 32)]  # 1..14 have passed
    assert bot.last_buttons()[-2:] == [("Back", "search:back"), ("Cancel", "search:cancel")]


def test_choosing_the_outbound_date_leads_to_the_return_calendar(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot), bot.press(S("m.202701")), bot.press(S("d.20270115")))

    draft = _draft(bot)
    assert draft.departure == date(2027, 1, 15)
    assert bot.last_text() == bot.t.t("search.return_date_prompt", "en")
    # Return calendar: from the outbound date (same day allowed), in its month.
    assert _title(bot) == "January 2027"
    assert _day_labels(bot) == [str(n) for n in range(15, 32)]
    assert bot.last_buttons()[0][0] == keyboards.CALENDAR_EMPTY  # no ‹ before January


def test_choosing_the_return_date_shows_the_summary(bot: SearchBot) -> None:
    bot.run_steps(
        *_until_departure(bot),
        bot.press(S("m.202701")),
        bot.press(S("d.20270115")),
        bot.press(S("d.20270122")),
    )
    assert bot.last_text() == _summary_text(bot)
    assert (_draft(bot).departure, _draft(bot).return_date) == (
        date(2027, 1, 15),
        date(2027, 1, 22),
    )


def test_return_on_the_same_day_is_allowed(bot: SearchBot) -> None:
    bot.run_steps(
        *_until_departure(bot),
        bot.press(S("m.202701")),
        bot.press(S("d.20270115")),
        bot.press(S("d.20270115")),  # the return calendar's 15th
    )
    assert bot.last_text() == _summary_text(bot, return_="15.01.2027")


def test_one_way_needs_no_return_date(bot: SearchBot) -> None:
    bot.run_steps(
        *_until_trip_type(bot),
        bot.press(S("oneway")),
        bot.press(S("m.202701")),
        bot.press(S("d.20270115")),
    )
    assert bot.last_text() == _summary_text(bot, round_trip=False)
    assert _draft(bot).return_date is None


def test_typing_the_date_still_works(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot), bot.message("15.01.2027"))
    assert _draft(bot).departure == date(2027, 1, 15)
    assert bot.last_text() == bot.t.t("search.return_date_prompt", "en")


# --- months ------------------------------------------------------------------------------


def test_months_forward_and_back_in_the_same_message(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot))
    sent = len(bot.telegram.sent_texts())
    first_version = _draft(bot).version

    bot.run_steps(bot.press(S("m.202701")))
    assert _title(bot) == "January 2027"
    assert _draft(bot).version != first_version  # a new keyboard version
    bot.run_steps(bot.press(S("m.202702")))
    assert _title(bot) == "February 2027"
    assert _day_labels(bot) == [str(n) for n in range(1, 29)]
    bot.run_steps(bot.press(S("m.202701")), bot.press(S("m.202612")))
    assert _title(bot) == "December 2026"

    assert len(bot.telegram.sent_texts()) == sent  # every move edited the message
    assert _draft(bot).departure is None  # moving changes no value


def test_no_move_into_a_month_that_has_passed(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot))
    assert bot.last_buttons()[0] == (keyboards.CALENDAR_EMPTY, "search:nop")  # no ‹

    bot.run_steps(bot.press(bot.forged(S("m.202611"))))  # forged, current version

    assert _title(bot) == "December 2026"
    assert _draft(bot).calendar is None


def test_leap_february_in_the_dialog(bot: SearchBot, request: pytest.FixtureRequest) -> None:
    _set_today(request, date(2028, 2, 1))
    bot.run_steps(*_until_departure(bot))
    assert _title(bot) == "February 2028"
    assert _day_labels(bot) == [str(n) for n in range(1, 30)]
    bot.run_steps(bot.press(S("d.20280229")))
    assert _draft(bot).departure == date(2028, 2, 29)


def test_year_boundary(bot: SearchBot, request: pytest.FixtureRequest) -> None:
    _set_today(request, date(2026, 12, 31))
    bot.run_steps(*_until_departure(bot))
    assert _title(bot) == "December 2026"
    assert _day_labels(bot) == ["31"]

    bot.run_steps(bot.press(S("d.20261231")))  # outbound on 31 December
    assert _title(bot) == "December 2026"  # return calendar: from 31 December
    bot.run_steps(bot.press(S("m.202701")), bot.press(S("d.20270101")))

    assert (_draft(bot).departure, _draft(bot).return_date) == (
        date(2026, 12, 31),
        date(2027, 1, 1),
    )


def test_a_day_that_passed_while_the_calendar_was_open_is_refused(
    bot: SearchBot, request: pytest.FixtureRequest
) -> None:
    _set_today(request, date(2026, 12, 31))
    bot.run_steps(*_until_departure(bot))
    # 23:30 UTC on 31 December is already 1 January in Zurich.
    _set_today(request, date(2026, 12, 31), hour_utc=23)
    bot.run_steps(bot.press(S("d.20261231")))

    assert _draft(bot).departure is None
    assert bot.last_text().startswith(bot.t.t("errors.date_in_past", "en"))
    assert _title(bot) == "January 2027"  # the calendar now starts in January
    assert "31" not in _day_labels(bot)[:1]


@pytest.mark.parametrize(
    ("data", "error"),
    [
        ("search:d.20261130", "errors.date_in_past"),
        ("search:d.20270231", "errors.invalid_date"),
    ],
)
def test_forged_days_are_refused_and_change_nothing(bot: SearchBot, data: str, error: str) -> None:
    bot.run_steps(*_until_departure(bot))
    sent = len(bot.telegram.sent_texts())

    bot.run_steps(bot.press(bot.forged(data)))  # with the current version

    assert _draft(bot).departure is None
    assert bot.last_text().startswith(bot.t.t(error, "en"))
    assert len(bot.telegram.sent_texts()) == sent  # shown in the same message


def test_return_before_the_outbound_date_is_refused(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot), bot.press(S("m.202701")), bot.press(S("d.20270115")))

    bot.run_steps(bot.press(bot.forged("search:d.20270110")))

    assert _draft(bot).return_date is None
    assert bot.last_text().startswith(bot.t.t("errors.return_before_departure", "en"))
    assert bot.last_text().endswith(bot.t.t("search.return_date_prompt", "en"))


def test_label_cells_do_nothing(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot))
    before = (_full(_draft(bot)), _draft(bot).version, len(bot.all_texts()))

    bot.run_steps(bot.press(S("nop")))  # a weekday or the title

    assert (_full(_draft(bot)), _draft(bot).version, len(bot.all_texts())) == before
    assert bot.telegram.answers()[-1] is None  # answered quietly, no notice


# --- editing and the other values ---------------------------------------------------------


def _until_summary_with_calendar(bot: SearchBot, language: str = "en") -> list[dict[str, Any]]:
    return [
        *_until_departure(bot, language),
        bot.press(S("m.202701")),
        bot.press(S("d.20270115")),
        bot.press(S("d.20270122")),
    ]


def test_change_outbound_date_keeps_a_valid_return_date(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary_with_calendar(bot), bot.press(S("ed.dep")))
    assert _title(bot) == "January 2027"  # opens on the stored date's month
    assert ("✓15", "search:d.20270115") in bot.last_buttons()

    bot.run_steps(bot.press(S("d.20270116")))

    assert bot.last_text() == _summary_text(bot, departure="16.01.2027")
    assert _draft(bot).return_date == date(2027, 1, 22)


def test_change_outbound_date_after_the_return_asks_only_for_the_return(bot: SearchBot) -> None:
    bot.run_steps(
        *_until_summary_with_calendar(bot), bot.press(S("ed.dep")), bot.press(S("d.20270125"))
    )
    assert bot.last_text() == bot.t.t("search.return_date_prompt", "en")
    assert _day_labels(bot)[0] == "25"  # from the new outbound date
    assert "search:keep" not in [d for _, d in bot.last_buttons()]

    bot.run_steps(bot.press(S("d.20270130")))
    assert bot.last_text() == _summary_text(bot, departure="25.01.2027", return_="30.01.2027")


def test_change_return_date_from_the_summary(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary_with_calendar(bot), bot.press(S("ed.ret")))
    assert ("✓22", "search:d.20270122") in bot.last_buttons()

    bot.run_steps(bot.press(S("m.202702")), bot.press(S("d.20270203")))

    assert bot.last_text() == _summary_text(bot, return_="03.02.2027")
    draft = _draft(bot)
    assert (draft.from_switzerland, draft.round_trip, draft.departure) == (
        True,
        True,
        date(2027, 1, 15),
    )
    assert draft.other_place is not None and draft.other_place.code == "CDG"


def test_back_from_an_edit_after_moving_months_returns_to_the_same_summary(
    bot: SearchBot,
) -> None:
    bot.run_steps(*_until_summary_with_calendar(bot))
    summary = bot.last_text()
    values = _full(_draft(bot))

    bot.run_steps(bot.press(S("ed.dep")), bot.press(S("m.202703")), bot.press(S("back")))

    assert bot.last_text() == summary
    assert _full(_draft(bot)) == values


def test_back_from_the_outbound_calendar_and_cancel(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot), bot.press(S("m.202701")), bot.press(S("back")))
    assert bot.last_text() == bot.t.t("search.trip_type_prompt", "en")

    bot.run_steps(bot.press(S("return")))  # the calendar again: default month, no leftovers
    assert _title(bot) == "December 2026"
    bot.run_steps(bot.press(S("cancel")))
    assert bot.draft() is None


# --- outdated buttons and repeated presses ------------------------------------------------


def test_old_calendar_buttons_after_moving_month_are_outdated(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot))
    old_day = bot.current_data("search:d.20261220")
    old_next = bot.current_data("search:m.202701")
    bot.run_steps(bot.press(S("m.202701")))  # now January
    edited = len(bot.telegram.edited_texts())

    for data in (old_day, old_next):
        bot.run_steps(bot.press(data))
        assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")

    assert _draft(bot).departure is None
    assert _title(bot) == "January 2027"
    assert len(bot.telegram.edited_texts()) == edited


def test_second_press_of_a_day_changes_nothing(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot), bot.press(S("m.202701")))
    day = bot.current_data("search:d.20270115")

    bot.run_steps(bot.press(day), bot.press(day))  # the second one: the return calendar

    assert _draft(bot).departure == date(2027, 1, 15)
    assert _draft(bot).return_date is None  # not taken as a return date
    assert bot.last_text() == bot.t.t("search.return_date_prompt", "en")
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")


def test_an_outdated_label_cell_gets_the_notice(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot))
    old_nop = bot.current_data("search:nop")
    bot.run_steps(bot.press(S("m.202701")), bot.press(old_nop))
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")


# --- every language -------------------------------------------------------------------------


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_calendar_dialog_in_every_language(bot: SearchBot, language: str) -> None:
    t = bot.t
    bot.run_steps(*_until_departure(bot, language))
    months = t.t("calendar.months", language).split()
    assert _title(bot).lower() == f"{months[11]} 2026".lower()
    assert [label for label, _ in bot.last_buttons()[3:10]] == t.t(
        "calendar.weekdays", language
    ).split()

    bot.run_steps(bot.press(S("m.202701")), bot.press(S("d.20270115")), bot.press(S("d.20270122")))
    assert bot.last_text() == _summary_text(bot, language)
    texts = [*bot.all_texts(), *(label for label, _ in bot.last_buttons())]
    assert not [text for text in texts if COMMAND.search(text)]
