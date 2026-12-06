"""Search dialog: lifecycle of the temporary search data.

* Drafts live in ``app.bot.search_drafts`` (``bot_data``), never in ``user_data``: an
  entry exists only while a search is open.
* A technical error in a dialog step (e.g. Telegram's ``TimedOut`` / ``NetworkError``)
  ends the dialog cleanly: draft removed, user told (best effort), conversation ended,
  no time-out job left behind.
* The time-out always ends the conversation, also when its notice cannot be sent.
* A dialog step without a draft answers the user and ends the dialog.

The real Application, ConversationHandler and JobQueue are used (``SearchBot``); Bot API
calls are mocks whose side effects simulate Telegram errors.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram import Chat, Update
from telegram.error import NetworkError, TimedOut
from telegram.ext import CallbackContext

from app.bot import search_drafts
from app.bot.handlers import search as search_module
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
    _until_departure,
    _until_place,
    _until_trip_type,
)

OTHER_USER_ID = 515_151_515


@pytest.fixture
def places() -> FakePlaces:
    return FakePlaces()


@pytest.fixture
def bot(places: FakePlaces) -> Iterator[SearchBot]:
    with make_search_bot(places) as built:
        yield built


def _store(bot: SearchBot) -> dict[int, Any]:
    return bot.application.bot_data.get(search_drafts.SEARCH_DRAFTS_KEY, {})


def _dialog_open(bot: SearchBot, user_id: int = USER_ID) -> bool:
    """Whether the ConversationHandler still has a state for the user: a dialog button
    (any version) would be handled by it (public ``check_update``)."""
    data = _as_user(bot.press("search:back-0123abcd"), user_id)
    update = Update.de_json(data, bot.application.bot)
    return bot.conversation.check_update(update) not in (None, False)


def _as_user(step: dict[str, Any], user_id: int) -> dict[str, Any]:
    """The same update sent by another user (in their own private chat)."""
    step = copy.deepcopy(step)
    body = step.get("message") or step.get("callback_query")
    assert body is not None
    body["from"]["id"] = user_id
    chat_holder = body if "chat" in body else body["message"]
    chat_holder["chat"]["id"] = user_id
    return step


def _fail_next(mock: AsyncMock, error: Exception) -> None:
    """The next call of a Bot API mock raises ``error``; later calls behave as before."""
    original = mock.side_effect

    async def fail(*args: object, **kwargs: object) -> None:
        mock.side_effect = original
        raise error

    mock.side_effect = fail


def _fail_always(mock: AsyncMock, error: Exception) -> None:
    async def fail(*args: object, **kwargs: object) -> None:
        raise error

    mock.side_effect = fail


# --- where drafts live --------------------------------------------------------------------


def test_drafts_live_in_bot_data_only_while_the_search_is_open(bot: SearchBot) -> None:
    bot.run_steps(*_start(bot))
    assert isinstance(_store(bot).get(USER_ID), search_module.SearchDraft)
    assert USER_ID not in bot.application.user_data  # user_data is never used

    bot.run_steps(bot.press(S("cancel")))
    assert USER_ID not in _store(bot)
    assert USER_ID not in bot.application.user_data


@pytest.mark.parametrize(
    "ending",
    ["confirm", "cancel_button", "cancel_command", "other_command", "menu_button", "restart"],
)
def test_no_entry_is_left_after_any_end_of_the_dialog(bot: SearchBot, ending: str) -> None:
    steps = [
        *_until_trip_type(bot),
        bot.press(S("oneway")),
        bot.message("15.01.2027"),
    ]
    finish = {
        "confirm": [bot.press(S("confirm"))],
        "cancel_button": [bot.press(S("cancel"))],
        "cancel_command": [bot.message("/cancel")],
        "other_command": [bot.message("/help")],
        "menu_button": [bot.press("menu:settings")],
        "restart": [bot.message("/search"), bot.press(S("cancel"))],
    }[ending]
    bot.run_steps(*steps, *finish)

    assert USER_ID not in _store(bot)
    assert USER_ID not in bot.application.user_data
    assert not _dialog_open(bot)


def test_a_search_that_cannot_start_leaves_nothing(bot: SearchBot) -> None:
    # No profile: /search and an old "Search for a trip" button.
    bot.run_steps(bot.message("/search"), bot.press("search:start"))
    assert USER_ID not in _store(bot)
    assert USER_ID not in bot.application.user_data


def test_a_search_is_stored_only_once_its_first_question_was_shown(bot: SearchBot) -> None:
    bot.run_steps(bot.message("/start", language_code="en"))
    _fail_next(bot.telegram.send_message, NetworkError("down"))

    bot.run_steps(bot.message("/search"))  # the first question cannot be sent

    assert USER_ID not in _store(bot)
    assert not _dialog_open(bot)
    bot.run_steps(bot.message("/search"))  # works again afterwards
    assert bot.last_text() == bot.t.t("search.direction_prompt", "en")
    assert USER_ID in _store(bot)


# --- technical errors in a step -----------------------------------------------------------


def _assert_closed_after_error(bot: SearchBot, caplog: pytest.LogCaptureFixture) -> None:
    assert USER_ID not in _store(bot)
    assert USER_ID not in bot.application.user_data
    assert not _dialog_open(bot)
    assert not bot.conversation.timeout_jobs
    assert "Search dialog failed: " in caplog.text
    assert "Bot handler failed" not in caplog.text  # not reported a second time
    assert str(USER_ID) not in caplog.text


@pytest.mark.parametrize("error", [TimedOut(), NetworkError("connection reset")])
def test_error_while_showing_a_button_step_closes_the_dialog(
    bot: SearchBot, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    bot.run_steps(*_until_trip_type(bot))
    _fail_next(bot.telegram.edit_message_text, error)

    with caplog.at_level(logging.INFO, logger="app.bot"):
        bot.run_steps(bot.press(S("oneway")))

    _assert_closed_after_error(bot, caplog)
    assert f"Search dialog failed: {type(error).__name__}" in caplog.text
    # The user is told, with a way back to the menu.
    assert bot.last_text() == bot.t.t("errors.generic", "en")
    assert bot.last_buttons() == [(bot.t.t("menu.back", "en"), "menu:main")]


def test_error_after_a_typed_answer_closes_the_dialog(
    bot: SearchBot, caplog: pytest.LogCaptureFixture
) -> None:
    bot.run_steps(*_until_departure(bot))
    _fail_next(bot.telegram.send_message, TimedOut())

    with caplog.at_level(logging.INFO, logger="app.bot"):
        bot.run_steps(bot.message("15.01.2027"))  # the next question cannot be sent

    _assert_closed_after_error(bot, caplog)
    assert bot.last_text() == bot.t.t("errors.generic", "en")


def test_error_while_reporting_the_error_still_closes_the_dialog(
    bot: SearchBot, caplog: pytest.LogCaptureFixture
) -> None:
    bot.run_steps(*_until_trip_type(bot))
    _fail_always(bot.telegram.edit_message_text, TimedOut())
    _fail_always(bot.telegram.send_message, NetworkError("down"))

    with caplog.at_level(logging.INFO, logger="app.bot"):
        bot.run_steps(bot.press(S("oneway")))

    _assert_closed_after_error(bot, caplog)
    assert "Could not send the search error reply: NetworkError" in caplog.text


def test_error_in_the_first_question_of_a_new_search(bot: SearchBot) -> None:
    bot.run_steps(bot.message("/start", language_code="en"), bot.press("lang:en"))
    _fail_next(bot.telegram.edit_message_text, TimedOut())

    bot.run_steps(bot.press("search:start", language_code="de"))

    assert USER_ID not in _store(bot)
    assert not _dialog_open(bot)
    # No draft yet: like the global error handler, the error path asks no database and
    # answers in Telegram's language.
    assert bot.last_text() == bot.t.t("errors.generic", "de")


def test_after_an_error_the_bot_works_normally(bot: SearchBot) -> None:
    bot.run_steps(*_until_trip_type(bot))
    old_button = bot.current_data("search:return")
    _fail_next(bot.telegram.edit_message_text, TimedOut())
    bot.run_steps(bot.press(S("oneway")))

    bot.run_steps(bot.press(old_button))  # a button of the closed dialog
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")
    assert USER_ID not in _store(bot)

    bot.run_steps(bot.press("menu:main"), bot.message("/search"), bot.press(S("from")))
    assert bot.last_text() == bot.t.t("search.swiss_airport_prompt", "en")
    assert _dialog_open(bot)


def test_an_error_of_one_user_keeps_the_other_users_search(bot: SearchBot) -> None:
    other = [_as_user(step, OTHER_USER_ID) for step in _start(bot, "de")]
    bot.run_steps(*other, _as_user(bot.press(S("from")), OTHER_USER_ID))
    other_draft = copy.deepcopy(_store(bot)[OTHER_USER_ID])

    bot.run_steps(*_until_trip_type(bot))
    _fail_next(bot.telegram.edit_message_text, TimedOut())
    bot.run_steps(bot.press(S("oneway")))

    assert USER_ID not in _store(bot)
    assert _store(bot)[OTHER_USER_ID] == other_draft
    assert _dialog_open(bot, OTHER_USER_ID)
    assert len(bot.conversation.timeout_jobs) == 1  # the other user's time-out


# --- no premature clean-up ----------------------------------------------------------------


@pytest.mark.parametrize(
    "step",
    [
        "outdated_button",
        "forged_code",
        "invalid_date",
        "unknown_place",
        "text_at_button_step",
    ],
)
def test_handled_mistakes_keep_the_search_open(bot: SearchBot, step: str) -> None:
    if step == "outdated_button":
        bot.run_steps(*_until_place(bot))
        old = bot.current_data("search:back")
        bot.run_steps(bot.message("Paris"), bot.press(old))
    elif step == "forged_code":
        bot.run_steps(*_until_place(bot), bot.message("Paris"))
        bot.run_steps(bot.press(bot.forged(S("pl.XXX"))))
    elif step == "invalid_date":
        bot.run_steps(*_until_departure(bot), bot.message("31.02.2027"))
    elif step == "unknown_place":
        bot.run_steps(*_until_place(bot), bot.message("Atlantis"))
    else:
        bot.run_steps(*_until_trip_type(bot), bot.message("whatever"))

    assert isinstance(_store(bot).get(USER_ID), search_module.SearchDraft)
    assert _dialog_open(bot)
    assert len(bot.conversation.timeout_jobs) == 1


# --- a step without a draft ---------------------------------------------------------------


def test_button_without_a_draft_is_answered_and_ends_the_dialog(bot: SearchBot) -> None:
    bot.run_steps(*_until_trip_type(bot))
    _store(bot).pop(USER_ID)  # e.g. a time-out that ran while this update was waiting
    answered = bot.telegram.answer_callback_query.await_count

    bot.run_steps(bot.press(S("oneway")))

    assert bot.telegram.answer_callback_query.await_count == answered + 1
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")
    assert not _dialog_open(bot)
    assert USER_ID not in _store(bot)


def test_text_without_a_draft_is_answered_and_ends_the_dialog(bot: SearchBot) -> None:
    bot.run_steps(*_until_departure(bot))
    _store(bot).pop(USER_ID)

    bot.run_steps(bot.message("15.01.2027"))

    assert bot.last_text() == bot.t.t("errors.unknown_action", "en")
    assert ("Search for a trip", "search:start") in bot.last_buttons()  # the main menu
    assert not _dialog_open(bot)


# --- deleting the user's data -------------------------------------------------------------


def _confirm_deletion_data(bot: SearchBot) -> str:
    [data] = [d for _, d in bot.last_buttons() if d and d.startswith("deletedata:confirm.")]
    assert data is not None
    return data


def test_deletion_during_a_search_leaves_no_draft(bot: SearchBot) -> None:
    other = [_as_user(step, OTHER_USER_ID) for step in _start(bot, "de")]
    bot.run_steps(*other)
    bot.run_steps(*_until_trip_type(bot), bot.message("/deletedata"))  # closes the search
    bot.run_steps(bot.press(_confirm_deletion_data(bot)))

    assert bot.users.get(USER_ID) is None
    assert USER_ID not in _store(bot)
    assert USER_ID not in bot.application.user_data
    assert not _dialog_open(bot)
    assert OTHER_USER_ID in _store(bot)  # another user's open search is untouched


# --- the time-out -------------------------------------------------------------------------


def _assert_timed_out(bot: SearchBot) -> None:
    assert USER_ID not in _store(bot)
    assert USER_ID not in bot.application.user_data
    assert not _dialog_open(bot)
    assert not bot.conversation.timeout_jobs


def test_time_out_job_ends_the_dialog(bot: SearchBot) -> None:
    async def fire() -> None:
        [job] = bot.conversation.timeout_jobs.values()
        await job.run(bot.application)  # the real job: ConversationHandler._trigger_timeout

    bot.run_steps(*_until_trip_type(bot), after=fire)

    _assert_timed_out(bot)
    assert bot.last_text() == bot.t.t("search.timed_out", "en", minutes=10)


def test_time_out_ends_the_dialog_even_if_its_notice_fails(
    bot: SearchBot, caplog: pytest.LogCaptureFixture
) -> None:
    async def fire() -> None:
        _fail_always(bot.telegram.send_message, NetworkError("down"))
        [job] = bot.conversation.timeout_jobs.values()
        await job.run(bot.application)

    with caplog.at_level(logging.INFO, logger="app.bot"):
        bot.run_steps(*_until_trip_type(bot), after=fire)

    _assert_timed_out(bot)
    assert "Search time-out notice failed: NetworkError" in caplog.text


def test_time_out_fires_by_itself_and_ends_the_dialog(
    monkeypatch: pytest.MonkeyPatch, places: FakePlaces
) -> None:
    """A real, short time-out through the running JobQueue (no manual trigger)."""
    monkeypatch.setattr(search_module, "CONVERSATION_TIMEOUT", timedelta(seconds=0.2))
    with make_search_bot(places) as bot:

        async def wait() -> None:
            for _ in range(100):  # at most 5 s, normally about 0.2 s
                if not bot.conversation.timeout_jobs and USER_ID not in _store(bot):
                    return
                await asyncio.sleep(0.05)

        _fail_always(bot.telegram.send_message, TimedOut())  # the notice fails too
        bot.run_steps(*_start(bot), after=wait)

        _assert_timed_out(bot)


def test_time_out_without_a_sender_does_not_fail(bot: SearchBot) -> None:
    """``timed_out`` gets the last update kept by python-telegram-bot; one without a
    user (e.g. a channel post) must not make it raise."""
    bot.run_steps(*_start(bot))
    data = {
        "update_id": 1,
        "channel_post": {
            "message_id": 1,
            "date": 1_764_000_000,
            "chat": {"id": -100, "type": Chat.CHANNEL, "title": "c"},
            "text": "x",
        },
    }
    update = Update.de_json(data, bot.application.bot)
    assert update.effective_user is None

    async def call() -> None:
        context = CallbackContext.from_update(update, bot.application)
        await search_module.timed_out(update, context)

    bot.run_steps(after=call)

    assert USER_ID in _store(bot)  # nothing of another user was touched
