"""Search dialog: Back on every step after the first, and targeted editing from the summary.

* Back returns to the previous step; values already entered are kept (button steps mark
  the current choice, typed steps offer "Keep: <value>").
* "Change ..." in the summary asks only that step again; afterwards the summary returns
  with every other value unchanged (a value the change made invalid is asked for).
* Cancel, the time-out, outdated and forged buttons behave as before.

Same test bot as ``test_bot_search`` (real Application and JobQueue, mocked Bot API,
``FakePlaces``); one test runs with the real places catalog.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest

from app.bot.handlers import search as search_module
from app.bot.services import PlaceOption
from app.modules.i18n import SUPPORTED_LANGUAGES
from tests.test_bot_search import (
    FakePlaces,
    S,
    SearchBot,
    _start,
    make_search_bot,
    zurich_clock,  # noqa: F401 - autouse fixture: "today" is 2026-12-01 in Zurich
)

COMMAND = re.compile(r"/[A-Za-z]")
CDG = PlaceOption("CDG", "Paris Charles de Gaulle")
LHR = PlaceOption("LHR", "London Heathrow")
ZRH = PlaceOption("ZRH", "Zurich")
GVA = PlaceOption("GVA", "Geneva")


@pytest.fixture
def places() -> FakePlaces:
    return FakePlaces()


@pytest.fixture
def bot(places: FakePlaces) -> Iterator[SearchBot]:
    with make_search_bot(places) as built:
        yield built


def _draft(bot: SearchBot) -> search_module.SearchDraft:
    draft = bot.draft()
    assert isinstance(draft, search_module.SearchDraft)
    return draft


def _data(bot: SearchBot) -> list[str | None]:
    return [d for _, d in bot.last_buttons()]


def _labels(bot: SearchBot) -> list[str]:
    return [label for label, _ in bot.last_buttons()]


# Steps of a return trip from Zurich to Paris CDG, 15.01.2027 - 22.01.2027.
def _until_airport(bot: SearchBot, lang: str = "en") -> list[dict[str, Any]]:
    return [*_start(bot, lang), bot.press(S("from"))]


def _until_place(bot: SearchBot, lang: str = "en") -> list[dict[str, Any]]:
    return [*_until_airport(bot, lang), bot.press(S("ap.ZRH"))]


def _until_trip_type(bot: SearchBot, lang: str = "en") -> list[dict[str, Any]]:
    return [*_until_place(bot, lang), bot.message("Paris"), bot.press(S("pl.CDG"))]


def _until_departure(bot: SearchBot, lang: str = "en") -> list[dict[str, Any]]:
    return [*_until_trip_type(bot, lang), bot.press(S("return"))]


def _until_return(bot: SearchBot, lang: str = "en") -> list[dict[str, Any]]:
    return [*_until_departure(bot, lang), bot.message("15.01.2027")]


def _until_summary(bot: SearchBot, lang: str = "en") -> list[dict[str, Any]]:
    return [*_until_return(bot, lang), bot.message("22.01.2027")]


def _full(draft: search_module.SearchDraft) -> tuple[object, ...]:
    """The user's values (without bookkeeping such as ``reached_summary``)."""
    return (
        draft.from_switzerland,
        draft.swiss_airport,
        draft.other_place,
        draft.round_trip,
        draft.departure,
        draft.return_date,
    )


SUMMARY_VALUES = (True, ZRH, CDG, True, date(2027, 1, 15), date(2027, 1, 22))


def _summary_text(bot: SearchBot, lang: str = "en", **values: Any) -> str:
    t = bot.t
    origin = values.get("origin", "Zurich (ZRH)")
    destination = values.get("destination", "Paris Charles de Gaulle (CDG)")
    round_trip = values.get("round_trip", True)
    lines = [
        t.t("search.summary_title", lang),
        "",
        t.t("search.summary_route", lang, origin=origin, destination=destination),
        t.t(
            "search.summary_trip_type",
            lang,
            trip_type=t.t("search.round_trip" if round_trip else "search.one_way", lang),
        ),
        t.t("search.summary_departure", lang, date=values.get("departure", "15.01.2027")),
    ]
    if round_trip:
        lines.append(t.t("search.summary_return", lang, date=values.get("return_", "22.01.2027")))
    return "\n".join(lines)


# --- Back: every step after the first ------------------------------------------------------


def test_first_step_has_no_back_button(bot: SearchBot) -> None:
    bot.run_steps(*_start(bot))
    assert _data(bot) == ["search:from", "search:to", "search:cancel"]


def test_back_from_the_airport_step_keeps_the_direction(bot: SearchBot) -> None:
    bot.run_steps(*_until_airport(bot), bot.press(S("back")))

    assert bot.last_text() == bot.t.t("search.direction_prompt", "en")
    assert _labels(bot)[:2] == ["✓ From Switzerland", "To Switzerland"]
    assert "search:back" not in _data(bot)  # the first step
    assert _draft(bot).from_switzerland is True


def test_back_from_the_place_step_keeps_the_airport(bot: SearchBot) -> None:
    bot.run_steps(*_until_place(bot), bot.press(S("back")))

    assert bot.last_text() == bot.t.t("search.swiss_airport_prompt", "en")
    assert "✓ Zurich (ZRH)" in _labels(bot)
    assert _draft(bot).swiss_airport == ZRH


def test_back_from_the_list_of_places_goes_to_the_airport_step(bot: SearchBot) -> None:
    bot.run_steps(*_until_place(bot), bot.message("Paris"))
    assert _data(bot)[-2:] == ["search:back", "search:cancel"]

    bot.run_steps(bot.press(S("back")))
    assert bot.last_text() == bot.t.t("search.swiss_airport_prompt", "en")


def test_back_from_the_trip_type_step_keeps_the_place(bot: SearchBot) -> None:
    bot.run_steps(*_until_trip_type(bot), bot.press(S("back")))

    assert bot.last_text() == bot.t.t("search.destination_prompt", "en")
    assert bot.last_buttons()[0] == ("Keep: Paris Charles de Gaulle (CDG)", "search:keep")
    assert _data(bot)[1:] == ["search:back", "search:cancel"]
    assert _draft(bot).other_place == CDG


def test_back_from_the_departure_step_keeps_the_trip_type(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot), bot.press(S("back")))

    assert bot.last_text() == bot.t.t("search.trip_type_prompt", "en")
    assert _labels(bot)[:2] == ["One way", "✓ Return"]
    assert _draft(bot).round_trip is True


def test_back_from_the_return_step_keeps_the_outbound_date(bot: SearchBot) -> None:
    bot.run_steps(*_until_return(bot), bot.press(S("back")))

    assert bot.last_text() == bot.t.t("search.departure_date_prompt", "en")
    # Under the calendar: Keep, then Back / Cancel; the kept day is marked in it.
    assert bot.last_buttons()[-3] == ("Keep: 15.01.2027", "search:keep")
    assert ("✓15", "search:d.20270115") in bot.last_buttons()
    assert _draft(bot).departure == date(2027, 1, 15)


def test_back_all_the_way_then_forward_with_keep_loses_nothing(bot: SearchBot) -> None:
    bot.run_steps(
        *_until_return(bot),
        *[bot.press(S("back")) for _ in range(5)],  # RETURN -> ... -> DIRECTION
    )
    assert bot.last_text() == bot.t.t("search.direction_prompt", "en")
    assert _full(_draft(bot))[:5] == SUMMARY_VALUES[:5]

    bot.run_steps(
        bot.press(S("from")),  # the marked choice again
        bot.press(S("ap.ZRH")),
        bot.press(S("keep")),  # place
        bot.press(S("return")),
        bot.press(S("keep")),  # outbound date
    )
    assert bot.last_text() == bot.t.t("search.return_date_prompt", "en")
    bot.run_steps(bot.message("22.01.2027"))

    assert bot.last_text() == _summary_text(bot)
    assert _full(_draft(bot)) == SUMMARY_VALUES


def test_button_steps_edit_the_message_instead_of_sending_new_ones(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot))
    sent = len(bot.telegram.sent_texts())

    bot.run_steps(bot.press(S("back")), bot.press(S("back")), bot.press(S("keep")))

    assert len(bot.telegram.sent_texts()) == sent  # no duplicate messages or keyboards
    assert bot.last_text() == bot.t.t("search.trip_type_prompt", "en")


# --- targeted editing from the summary -----------------------------------------------------


def test_summary_offers_one_change_button_per_field(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot))

    assert bot.last_text() == _summary_text(bot)
    assert bot.last_buttons() == [
        ("Confirm", "search:confirm"),
        ("Change direction", "search:ed.dir"),
        ("Change Swiss airport", "search:ed.ap"),
        ("Change destination", "search:ed.pl"),
        ("Change trip type", "search:ed.trip"),
        ("Change outbound date", "search:ed.dep"),
        ("Change return date", "search:ed.ret"),
        ("Cancel", "search:cancel"),
    ]


def test_change_outbound_date_keeps_everything_else(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S("ed.dep")))
    assert bot.last_text() == bot.t.t("search.departure_date_prompt", "en")
    assert bot.last_buttons()[-3] == ("Keep: 15.01.2027", "search:keep")

    bot.run_steps(bot.message("16.01.2027"))

    assert bot.last_text() == _summary_text(bot, departure="16.01.2027")
    assert _full(_draft(bot)) == (*SUMMARY_VALUES[:4], date(2027, 1, 16), date(2027, 1, 22))


def test_change_outbound_date_after_the_return_date_asks_only_for_the_return(
    bot: SearchBot,
) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S("ed.dep")), bot.message("25.01.2027"))

    # The stored return date (22.01) is now before the outbound date: asked for, no keep.
    assert bot.last_text() == bot.t.t("search.return_date_prompt", "en")
    assert _data(bot)[-2:] == ["search:back", "search:cancel"]
    assert "search:keep" not in _data(bot)
    assert _draft(bot).return_date is None

    bot.run_steps(bot.message("30.01.2027"))
    assert bot.last_text() == _summary_text(bot, departure="25.01.2027", return_="30.01.2027")


def test_change_return_date(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S("ed.ret")), bot.message("29.01.2027"))

    assert bot.last_text() == _summary_text(bot, return_="29.01.2027")
    assert _full(_draft(bot))[:5] == SUMMARY_VALUES[:5]


def test_change_swiss_airport_keeps_place_and_dates(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S("ed.ap")))
    assert "✓ Zurich (ZRH)" in _labels(bot)

    bot.run_steps(bot.press(S("ap.GVA")))

    assert bot.last_text() == _summary_text(bot, origin="Geneva (GVA)")
    draft = _draft(bot)
    assert draft.swiss_airport == GVA
    assert _full(draft)[2:] == SUMMARY_VALUES[2:]


def test_change_swiss_airport_to_the_other_place_asks_for_the_place_again(
    bot: SearchBot,
) -> None:
    bot.run_steps(
        *_until_airport(bot),
        bot.press(S("ap.GVA")),
        bot.message("zurich"),  # GVA -> ZRH
        bot.press(S("oneway")),
        bot.message("15.01.2027"),
        bot.press(S("ed.ap")),
        bot.press(S("ap.ZRH")),  # now the same place as the destination
    )
    assert bot.last_text() == bot.t.t("search.destination_prompt", "en")
    assert _data(bot) == ["search:back", "search:cancel"]  # nothing valid to keep

    bot.run_steps(bot.message("lhr"))
    assert bot.last_text() == _summary_text(
        bot, destination="London Heathrow (LHR)", round_trip=False
    )


def test_change_destination(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S("ed.pl")))
    assert bot.last_buttons()[0] == ("Keep: Paris Charles de Gaulle (CDG)", "search:keep")

    bot.run_steps(bot.message("lhr"))  # a single match: accepted

    assert bot.last_text() == _summary_text(bot, destination="London Heathrow (LHR)")
    draft = _draft(bot)
    assert draft.other_place == LHR
    assert (draft.departure, draft.return_date) == SUMMARY_VALUES[4:]


def test_change_direction_reverses_the_route_only(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S("ed.dir")))
    assert _data(bot)[-2:] == ["search:back", "search:cancel"]  # back to the summary

    bot.run_steps(bot.press(S("to")))

    assert bot.last_text() == _summary_text(
        bot, origin="Paris Charles de Gaulle (CDG)", destination="Zurich (ZRH)"
    )
    assert bot.last_buttons()[3] == ("Change origin", "search:ed.pl")
    assert _full(_draft(bot))[1:] == SUMMARY_VALUES[1:]


def test_change_trip_type_to_one_way_and_back(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S("ed.trip")))
    assert _labels(bot)[:2] == ["One way", "✓ Return"]

    bot.run_steps(bot.press(S("oneway")))
    assert bot.last_text() == _summary_text(bot, round_trip=False)
    assert "search:ed.ret" not in _data(bot)

    # The return date was kept: switching back to a return trip needs no new input.
    bot.run_steps(bot.press(S("ed.trip")), bot.press(S("return")))
    assert bot.last_text() == _summary_text(bot)
    assert _full(_draft(bot)) == SUMMARY_VALUES


def test_change_trip_type_to_return_asks_for_a_return_date(bot: SearchBot) -> None:
    bot.run_steps(
        *_until_trip_type(bot),
        bot.press(S("oneway")),
        bot.message("15.01.2027"),
        bot.press(S("ed.trip")),
        bot.press(S("return")),
    )
    assert bot.last_text() == bot.t.t("search.return_date_prompt", "en")

    bot.run_steps(bot.message("22.01.2027"))
    assert bot.last_text() == _summary_text(bot)


@pytest.mark.parametrize("field", ["dir", "ap", "pl", "trip", "dep", "ret"])
def test_back_from_a_change_returns_to_the_unchanged_summary(bot: SearchBot, field: str) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S(f"ed.{field}")), bot.press(S("back")))

    assert bot.last_text() == _summary_text(bot)
    assert _full(_draft(bot)) == SUMMARY_VALUES


@pytest.mark.parametrize("field", ["dep", "ret", "pl"])
def test_keep_returns_to_the_unchanged_summary(bot: SearchBot, field: str) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S(f"ed.{field}")), bot.press(S("keep")))

    assert bot.last_text() == _summary_text(bot)
    assert _full(_draft(bot)) == SUMMARY_VALUES


def test_confirm_after_editing(bot: SearchBot) -> None:
    bot.run_steps(
        *_until_summary(bot),
        bot.press(S("ed.dep")),
        bot.message("16.01.2027"),
        bot.press(S("confirm")),
    )

    assert bot.last_text() == bot.t.t("search.results_unavailable", "en")
    assert bot.draft() is None
    assert not bot.conversation.timeout_jobs


def test_change_return_date_is_not_offered_for_one_way_and_forged_press_is_harmless(
    bot: SearchBot,
) -> None:
    bot.run_steps(*_until_trip_type(bot), bot.press(S("oneway")), bot.message("15.01.2027"))
    before = _full(_draft(bot))

    bot.run_steps(bot.press(S("ed.ret")))

    assert bot.last_text() == _summary_text(bot, round_trip=False)  # the summary again
    assert _full(_draft(bot)) == before


# --- outdated, forged and repeated presses ------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        "search:ed.dep",  # a summary button while editing a date
        "search:ed.xyz",
        "search:ed.",
        "search:confirm",
        "search:ap.GVA",  # a button of another step
        "search:keepx",
        "search:backx",
    ],
)
def test_outdated_or_forged_buttons_during_an_edit_change_nothing(
    bot: SearchBot, data: str
) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S("ed.ret")))
    sent, edited = len(bot.telegram.sent_texts()), len(bot.telegram.edited_texts())

    bot.run_steps(bot.press(data))

    assert _full(_draft(bot)) == SUMMARY_VALUES
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")
    assert (len(bot.telegram.sent_texts()), len(bot.telegram.edited_texts())) == (sent, edited)
    bot.run_steps(bot.message("29.01.2027"))  # the step still works
    assert bot.last_text() == _summary_text(bot, return_="29.01.2027")


def test_keep_without_a_stored_value_changes_nothing(bot: SearchBot) -> None:
    bot.run_steps(*_until_place(bot), bot.press(S("keep")))  # no place entered yet

    assert _draft(bot).other_place is None
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")
    bot.run_steps(bot.message("lhr"))
    assert bot.last_text() == bot.t.t("search.trip_type_prompt", "en")


def test_keep_of_a_date_that_is_now_in_the_past_is_refused(
    bot: SearchBot, request: pytest.FixtureRequest
) -> None:
    clock = request.getfixturevalue("zurich_clock")
    bot.run_steps(*_until_return(bot), bot.press(S("back")))  # "Keep: 15.01.2027" shown
    clock["now"] = datetime(2027, 1, 16, 9, 0, tzinfo=UTC)
    bot.run_steps(bot.press(S("keep")))

    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")
    assert _draft(bot).departure == date(2027, 1, 15)  # unchanged, not accepted


def test_repeated_presses_are_harmless(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S("ed.dep")), bot.press(S("ed.dep")))
    # The second press is a summary button outside the summary: outdated.
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")
    assert bot.last_text() == bot.t.t("search.departure_date_prompt", "en")

    bot.run_steps(bot.press(S("back")), bot.press(S("back")))
    # The first Back returns to the summary; the second is outdated there.
    assert bot.last_text() == _summary_text(bot)
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")
    assert _full(_draft(bot)) == SUMMARY_VALUES


def test_text_at_a_button_step_reached_with_back_repeats_that_step(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot), bot.press(S("back")), bot.message("hello"))

    assert bot.last_text() == bot.t.t("search.trip_type_prompt", "en")
    assert _draft(bot).other_place == CDG


# --- cancel and time-out ----------------------------------------------------------------


def test_cancel_during_an_edit(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S("ed.ap")), bot.press(S("cancel")))

    cancelled = "\n\n".join([bot.t.t("search.cancelled", "en"), bot.t.t("menu.title", "en")])
    assert bot.last_text() == cancelled
    assert bot.draft() is None
    assert not bot.conversation.timeout_jobs


def test_time_out_during_an_edit(bot: SearchBot) -> None:
    async def fire_time_out() -> None:
        [job] = bot.conversation.timeout_jobs.values()
        await job.run(bot.application)

    bot.run_steps(*_until_summary(bot), bot.press(S("ed.dep")), after=fire_time_out)

    assert bot.last_text() == bot.t.t("search.timed_out", "en", minutes=10)
    assert bot.draft() is None
    assert not bot.conversation.timeout_jobs


# --- every language, no commands --------------------------------------------------------


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_navigation_in_every_language(bot: SearchBot, language: str) -> None:
    t = bot.t
    bot.run_steps(*_until_summary(bot, language))
    labels = _labels(bot)
    for key in (
        "search.edit_direction",
        "search.edit_swiss_airport",
        "search.edit_destination",
        "search.edit_trip_type",
        "search.edit_departure_date",
        "search.edit_return_date",
    ):
        assert t.t(key, language) in labels

    bot.run_steps(bot.press(S("ed.dep")))
    assert bot.last_buttons()[-3:] == [
        (t.t("search.keep", language, value="15.01.2027"), "search:keep"),
        (t.t("search.back", language), "search:back"),
        (t.t("search.cancel", language), "search:cancel"),
    ]
    bot.run_steps(bot.message("16.01.2027"), bot.press(S("ed.dir")), bot.press(S("to")))
    assert t.t("search.edit_origin", language) in _labels(bot)

    every_text = [*bot.all_texts(), *(label for label, _ in bot.last_buttons())]
    assert not [text for text in every_text if COMMAND.search(text)]


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_navigation_labels_are_short_and_distinct(bot: SearchBot, language: str) -> None:
    t = bot.t
    keys = [
        "search.back",
        "search.edit_direction",
        "search.edit_swiss_airport",
        "search.edit_destination",
        "search.edit_origin",
        "search.edit_trip_type",
        "search.edit_departure_date",
        "search.edit_return_date",
    ]
    labels = [t.t(key, language) for key in keys]
    assert len(set(labels)) == len(labels)
    assert all(len(label) <= 32 and not COMMAND.search(label) for label in labels)
    # "Back" must not read like the return trip in the same dialog.
    assert t.t("search.back", language) not in {
        t.t("search.round_trip", language),
        t.t("search.summary_return", language, date="").strip(" :"),
    }
