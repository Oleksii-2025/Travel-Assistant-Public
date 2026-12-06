"""Search dialog: outdated buttons and double presses (keyboard versions).

Every keyboard of the dialog carries a random version (``search:<value>-<version>``),
new with every rendered step. A press is acted on only if its version is the current
one; otherwise it is outdated: a notice, no new message, the draft and the step stay.

Old buttons are pressed with their exact original data (``bot.current_data`` taken
while the keyboard was shown), as Telegram would send them.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date

import pytest

from app.bot import callbacks
from app.bot.handlers import search as search_module
from app.modules.i18n import SUPPORTED_LANGUAGES
from tests.test_bot_menu import USER_ID
from tests.test_bot_search import (
    FakePlaces,
    S,
    SearchBot,
    _start,
    make_search_bot,
    zurich_clock,  # noqa: F401 - autouse fixture: "today" is 2026-12-01 in Zurich
)
from tests.test_bot_search_navigation import (
    SUMMARY_VALUES,
    _full,
    _summary_text,
    _until_airport,
    _until_departure,
    _until_return,
    _until_summary,
    _until_trip_type,
)

VERSIONED = re.compile(r"^search:[A-Za-z0-9_.]+-[0-9a-f]{8}$")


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


def _snapshot(bot: SearchBot) -> tuple[object, ...]:
    return (*_full(_draft(bot)), _draft(bot).reached_summary)


def _counts(bot: SearchBot) -> tuple[int, int]:
    return len(bot.telegram.sent_texts()), len(bot.telegram.edited_texts())


def _assert_outdated(
    bot: SearchBot, before: tuple[object, ...], counts: tuple[int, int], text: str, lang: str
) -> None:
    """Nothing changed: same draft, same step (same last text), no message sent or
    edited, only the "no longer available" notice."""
    assert _snapshot(bot) == before
    assert bot.last_text() == text
    assert _counts(bot) == counts
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", lang)


# --- the version itself -----------------------------------------------------------------


def test_every_dialog_button_carries_the_current_version(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot))
    version = _draft(bot).version
    raw = [data for _, data in bot.last_raw_buttons()]

    assert all(isinstance(d, str) and VERSIONED.match(d) for d in raw)
    assert all(d.endswith(f"-{version}") for d in raw if d)
    assert all(len(d.encode()) <= callbacks.MAX_CALLBACK_DATA_BYTES for d in raw if d)
    # Nothing personal and nothing from the draft beyond the button's own action.
    for data in raw:
        assert str(USER_ID) not in data and "2027" not in data and "CDG" not in data


def test_the_version_changes_with_every_rendered_step(bot: SearchBot) -> None:
    seen = []
    for steps in (_start(bot), [bot.press(S("from"))], [bot.press(S("ap.ZRH"))]):
        bot.run_steps(*steps)
        seen.append(_draft(bot).version)
    bot.run_steps(bot.message("Atlantis"))  # refused input: asked again, new keyboard
    seen.append(_draft(bot).version)

    assert len(set(seen)) == len(seen)
    assert all(re.fullmatch(r"[0-9a-f]{8}", v) for v in seen)


def test_the_main_menu_entry_button_is_not_versioned(bot: SearchBot) -> None:
    bot.run_steps(bot.message("/start", language_code="en"), bot.press("lang:en"))
    assert ("Search for a trip", "search:start") in bot.last_raw_buttons()
    bot.run_steps(bot.press("search:start"))
    assert bot.last_text() == bot.t.t("search.direction_prompt", "en")


# --- outdated buttons after a step change -----------------------------------------------


def test_old_date_keyboard_after_back_changes_nothing(bot: SearchBot) -> None:
    """At the return date with its keyboard; Back; then a button of the old keyboard."""
    bot.run_steps(*_until_return(bot))
    old_back = bot.current_data("search:back")
    old_cancel = bot.current_data("search:cancel")
    bot.run_steps(bot.press(S("back")))  # current Back: now at the outbound date
    departure_prompt = bot.t.t("search.departure_date_prompt", "en")
    assert bot.last_text() == departure_prompt
    before, counts = _snapshot(bot), _counts(bot)

    for data in (old_back, old_cancel):
        bot.run_steps(bot.press(data))
        _assert_outdated(bot, before, counts, departure_prompt, "en")
    assert bot.draft() is not None  # the old Cancel did not end the dialog

    bot.run_steps(bot.press(S("keep")))  # the current keyboard still works
    assert bot.last_text() == bot.t.t("search.return_date_prompt", "en")


def test_old_summary_keyboard_during_an_edit_changes_nothing(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot))
    old = {v: bot.current_data(f"search:{v}") for v in ("confirm", "ed.ap", "ed.ret", "cancel")}
    bot.run_steps(bot.press(S("ed.dep")))  # editing the outbound date
    prompt = bot.t.t("search.departure_date_prompt", "en")
    before, counts = _snapshot(bot), _counts(bot)

    for data in old.values():
        bot.run_steps(bot.press(data))
        _assert_outdated(bot, before, counts, prompt, "en")
    assert not any(bot.t.t("search.results_unavailable", "en") in t for t in bot.all_texts())

    bot.run_steps(bot.message("16.01.2027"))  # the edit goes on normally
    assert bot.last_text() == _summary_text(bot, departure="16.01.2027")


def test_old_buttons_of_every_step_never_apply_to_a_later_step(bot: SearchBot) -> None:
    """Direction, airport, trip type and date buttons of their own (old) keyboards."""
    bot.run_steps(*_start(bot))
    old = [bot.current_data("search:to")]
    bot.run_steps(bot.press(S("from")))
    old.append(bot.current_data("search:ap.GVA"))
    bot.run_steps(bot.press(S("ap.ZRH")), bot.message("Paris"), bot.press(S("pl.CDG")))
    old.append(bot.current_data("search:oneway"))
    bot.run_steps(bot.press(S("return")), bot.message("15.01.2027"), bot.press(S("back")))
    old.append(bot.current_data("search:keep"))  # Keep: 15.01.2027
    bot.run_steps(bot.press(S("keep")))  # now at the return date
    prompt = bot.t.t("search.return_date_prompt", "en")
    assert bot.last_text() == prompt
    before, counts = _snapshot(bot), _counts(bot)

    for data in old:
        bot.run_steps(bot.press(data))
        _assert_outdated(bot, before, counts, prompt, "en")
    assert _full(_draft(bot))[:5] == SUMMARY_VALUES[:5]


def test_an_old_button_of_the_same_step_is_outdated_too(bot: SearchBot) -> None:
    """Not only the action's fit to the step counts: the airport step shown again (after
    Back) has a new keyboard, and the first one's ap.GVA is outdated."""
    bot.run_steps(*_until_airport(bot))
    old_gva = bot.current_data("search:ap.GVA")
    bot.run_steps(bot.press(S("ap.ZRH")), bot.press(S("back")))  # the airport step again
    prompt = bot.t.t("search.swiss_airport_prompt", "en")
    assert bot.last_text() == prompt
    before, counts = _snapshot(bot), _counts(bot)

    bot.run_steps(bot.press(old_gva))

    _assert_outdated(bot, before, counts, prompt, "en")
    assert _draft(bot).swiss_airport is not None and _draft(bot).swiss_airport.code == "ZRH"


def test_old_buttons_after_a_typed_answer_are_outdated(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot))
    old_back = bot.current_data("search:back")
    bot.run_steps(bot.message("15.01.2027"))  # answered by text: a new keyboard was sent
    before, counts = _snapshot(bot), _counts(bot)

    bot.run_steps(bot.press(old_back))

    _assert_outdated(bot, before, counts, bot.t.t("search.return_date_prompt", "en"), "en")


# --- double and repeated presses --------------------------------------------------------


def test_double_back_moves_one_step_only(bot: SearchBot) -> None:
    bot.run_steps(*_until_return(bot))
    back = bot.current_data("search:back")

    # Two quick presses of the same button: both carry the same version.
    bot.run_steps(bot.press(back), bot.press(back))

    assert bot.last_text() == bot.t.t("search.departure_date_prompt", "en")
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")
    assert _full(_draft(bot))[:5] == SUMMARY_VALUES[:5]
    bot.run_steps(bot.press(S("back")))  # the new Back goes one more step, as expected
    assert bot.last_text() == bot.t.t("search.trip_type_prompt", "en")


def test_double_back_from_an_edit_returns_to_the_summary_once(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S("ed.trip")))
    back = bot.current_data("search:back")

    bot.run_steps(bot.press(back), bot.press(back))

    assert bot.last_text() == _summary_text(bot)
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")
    assert _full(_draft(bot)) == SUMMARY_VALUES


def test_repeated_keep_after_the_transition_changes_nothing(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S("ed.dep")))
    keep = bot.current_data("search:keep")

    bot.run_steps(bot.press(keep))  # back at the summary
    summary = _summary_text(bot)
    assert bot.last_text() == summary
    before, counts = _snapshot(bot), _counts(bot)

    bot.run_steps(bot.press(keep))

    _assert_outdated(bot, before, counts, summary, "en")


def test_repeated_confirm_after_the_dialog_ended_does_nothing(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot))
    confirm = bot.current_data("search:confirm")
    bot.run_steps(bot.press(confirm))
    assert bot.draft() is None
    edited = len(bot.telegram.edited_texts())

    bot.run_steps(bot.press(confirm))

    assert bot.draft() is None
    assert len(bot.telegram.edited_texts()) == edited
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")


def test_repeated_choice_is_applied_once(bot: SearchBot) -> None:
    bot.run_steps(*_until_trip_type(bot))
    oneway = bot.current_data("search:oneway")

    bot.run_steps(bot.press(oneway), bot.press(oneway))

    assert bot.last_text() == bot.t.t("search.departure_date_prompt", "en")
    assert _draft(bot).round_trip is False
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")


# --- cancel and time-out still end the dialog ---------------------------------------------


def test_current_cancel_ends_the_dialog(bot: SearchBot) -> None:
    bot.run_steps(*_until_return(bot), bot.press(S("cancel")))
    assert bot.draft() is None
    assert not bot.conversation.timeout_jobs


def test_cancel_command_ends_the_dialog_whatever_the_keyboard(bot: SearchBot) -> None:
    bot.run_steps(*_until_return(bot), bot.message("/cancel"))
    assert bot.draft() is None


def test_time_out_after_an_outdated_press(bot: SearchBot) -> None:
    bot.run_steps(*_until_return(bot))
    old = bot.current_data("search:back")
    bot.run_steps(bot.press(S("back")))

    async def fire_time_out() -> None:
        [job] = bot.conversation.timeout_jobs.values()
        await job.run(bot.application)

    bot.run_steps(bot.press(old), after=fire_time_out)

    assert bot.last_text() == bot.t.t("search.timed_out", "en", minutes=10)
    assert bot.draft() is None
    assert not bot.conversation.timeout_jobs


# --- every language ---------------------------------------------------------------------


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_outdated_buttons_in_every_language(bot: SearchBot, language: str) -> None:
    bot.run_steps(*_until_summary(bot, language))
    old_confirm = bot.current_data("search:confirm")
    bot.run_steps(bot.press(S("ed.ret")))
    prompt = bot.t.t("search.return_date_prompt", language)
    before, counts = _snapshot(bot), _counts(bot)

    bot.run_steps(bot.press(old_confirm))

    _assert_outdated(bot, before, counts, prompt, language)
    bot.run_steps(bot.message("29.01.2027"))
    assert bot.last_text() == _summary_text(bot, language, return_="29.01.2027")
    assert _draft(bot).return_date == date(2027, 1, 29)
    texts = [*bot.all_texts(), *(a for a in bot.telegram.answers() if a)]
    assert not [t for t in texts if re.search(r"/[A-Za-z]", t)]
