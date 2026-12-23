"""The search dialog (ConversationHandler with a JobQueue time-out).

Updates go through the real ``Application.process_update``; the Application is started,
so its JobQueue (APScheduler) runs and conversation time-outs are real jobs. Bot API
calls are AsyncMocks (no network). Places come from ``FakePlaces`` — the bot has no list
of its own; the real ``places`` service has its own tests. Users: real ``UsersService`` over the
in-memory repository of the user tests.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import tomllib
import zoneinfo
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from telegram import InlineKeyboardMarkup, Update, User
from telegram.ext import ConversationHandler, ExtBot

from app.bot import callbacks, search_drafts
from app.bot.application import build_application, quiet_library_loggers
from app.bot.handlers import SEARCH_GROUP
from app.bot.handlers import search as search_module
from app.bot.services import BotServices, PlaceOption
from app.core.config import load_settings
from app.core.logging import SecretMaskingFilter
from app.modules.i18n import SUPPORTED_LANGUAGES, Translator, load_catalog
from app.modules.users import UsersService
from tests.fakes import FAKE_SECRETS
from tests.test_bot_menu import (
    BOT_USER,
    TOKEN,
    USER_ID,
    USER_NAME,
    Bot,
    Telegram,
    expected_help,
)
from tests.test_users import Clock, FakeDatabase

MINIAPP_URL = "https://miniapp.example.test/app"
# 2026-12-01 12:00 in Zurich (CET, UTC+1).
NOON_DEC_1 = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)

ZRH = PlaceOption("ZRH", "Zurich")
GVA = PlaceOption("GVA", "Geneva")
BSL = PlaceOption("BSL", "Basel")
LHR = PlaceOption("LHR", "London Heathrow")
CDG = PlaceOption("CDG", "Paris Charles de Gaulle")
ORY = PlaceOption("ORY", "Paris Orly")


@dataclass
class FakePlaces:
    """Stands in for the ``places`` service (PlacesPort); records every call."""

    airports: list[PlaceOption] = field(default_factory=lambda: [ZRH, GVA, BSL])
    matches: dict[str, list[PlaceOption]] = field(
        default_factory=lambda: {
            "london heathrow": [LHR],
            "lhr": [LHR],
            "paris": [CDG, ORY],
            "zurich": [ZRH],
            "zrh": [ZRH],
        }
    )
    calls: list[tuple[str, str, str]] = field(default_factory=list)

    def swiss_airports(self, language: str) -> Sequence[PlaceOption]:
        self.calls.append(("swiss_airports", "", language))
        return list(self.airports)

    def find(self, query: str, language: str) -> Sequence[PlaceOption]:
        self.calls.append(("find", query, language))
        return list(self.matches.get(query.lower(), []))

    def get(self, code: str, language: str) -> PlaceOption | None:
        self.calls.append(("get", code, language))
        known = {p.code: p for ps in [self.airports, *self.matches.values()] for p in ps}
        return known.get(code)


@dataclass
class SearchBot(Bot):
    places: FakePlaces | None = None
    loop: asyncio.AbstractEventLoop = field(default_factory=asyncio.new_event_loop)
    started: bool = False

    def run(self, *updates: dict[str, Any]) -> None:
        self.run_steps(*updates)

    def run_steps(
        self,
        *steps: dict[str, Any] | Callable[[], object],
        after: Callable[[], object] | None = None,
    ) -> None:
        """Process updates in a started Application (JobQueue running).

        One event loop per test, as in the real bot (one process, one loop): the
        Application is started once and keeps its JobQueue and conversation state
        between calls. A step may be a callable (e.g. moving the clock), run between
        updates; ``after`` (sync or async) runs after the last update.
        """

        async def scenario() -> None:
            if not self.started:
                await self.application.initialize()
                await self.application.start()
                self.started = True
            for step in steps:
                if callable(step):
                    step()
                    continue
                update = Update.de_json(self._press_current(step), self.application.bot)
                await self.application.process_update(update)
            if after is not None:
                result = after()
                if asyncio.iscoroutine(result):
                    await result

        self.loop.run_until_complete(scenario())

    def close(self) -> None:
        async def stop() -> None:
            if self.started:
                await self.application.stop()
                await self.application.shutdown()

        try:
            self.loop.run_until_complete(stop())
        finally:
            self.loop.close()

    # --- inspection --------------------------------------------------------------------

    @property
    def conversation(self) -> ConversationHandler:  # type: ignore[type-arg]
        [handler] = self.application.handlers[SEARCH_GROUP]
        assert isinstance(handler, ConversationHandler)
        return handler

    def draft(self) -> object:
        store = self.application.bot_data.get(search_drafts.SEARCH_DRAFTS_KEY, {})
        return store.get(USER_ID)

    def all_texts(self) -> list[str]:
        return self.telegram.sent_texts() + self.telegram.edited_texts()

    def last_text(self) -> str:
        return _last_call(self.telegram).kwargs["text"]

    def last_buttons(self) -> list[tuple[str, str | None]]:
        """Buttons of the last message, with the keyboard version removed from the data
        (``search:ap.ZRH-1a2b3c4d`` -> ``search:ap.ZRH``); see ``last_raw_buttons``."""
        return [(text, _unversioned(data)) for text, data in self.last_raw_buttons()]

    def last_raw_buttons(self) -> list[tuple[str, str | None]]:
        markup = _last_call(self.telegram).kwargs.get("reply_markup")
        assert isinstance(markup, InlineKeyboardMarkup)
        return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]

    def current_data(self, unversioned: str) -> str:
        """The exact callback data of a button of the keyboard shown last (e.g. to press
        it again later, as an outdated button)."""
        data = _current_button(unversioned)
        assert data is not None, f"no {unversioned} button in the last keyboard"
        return data

    def forged(self, unversioned: str) -> str:
        """``unversioned`` with the current keyboard version: a forged button that passes
        the version check, to test the checks behind it (e.g. offered codes)."""
        draft = self.draft()
        assert isinstance(draft, search_module.SearchDraft) and draft.version
        return f"{unversioned}-{draft.version}"

    def _press_current(self, step: dict[str, Any]) -> dict[str, Any]:
        """A user presses buttons they see: ``bot.press(S("back"))`` means the Back button
        of the keyboard shown last, i.e. ``search:back-<its version>``. Data that matches
        no button there (forged, outdated, a button of another step) is sent unchanged,
        so it still has no current version and is refused like before."""
        query = step.get("callback_query")
        data = query.get("data") if isinstance(query, dict) else None
        if not isinstance(data, str) or _VERSION_SUFFIX.search(data):
            return step
        current = _current_button(data)
        if current is None:
            return step
        return {**step, "callback_query": {**query, "data": current}}


_ORDER: list[AsyncMock] = []
_MARKUPS: list[object] = []  # reply_markup of every send/edit, in order
_VERSION_SUFFIX = re.compile(r"-[0-9a-f]{8}$")


def _unversioned(data: str | None) -> str | None:
    return _VERSION_SUFFIX.sub("", data) if data is not None else None


def _current_button(unversioned: str) -> str | None:
    """The versioned data of ``unversioned`` in the last keyboard shown, if there."""
    markup = next((m for m in reversed(_MARKUPS) if isinstance(m, InlineKeyboardMarkup)), None)
    if markup is None:
        return None
    for row in markup.inline_keyboard:
        for button in row:
            data = button.callback_data
            if isinstance(data, str) and _unversioned(data) == unversioned and data != unversioned:
                return data
    return None


def _last_call(telegram: Telegram) -> Any:
    """The most recent send or edit (the mocks record the order through ``_ORDER``)."""
    assert _ORDER, "no message was sent or edited"
    return _ORDER[-1].await_args


@pytest.fixture(autouse=True)
def zurich_clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, datetime]:
    """The dialog's clock (UTC); tests move it with ``clock["now"] = ...``."""
    clock = {"now": NOON_DEC_1}
    monkeypatch.setattr(search_module, "utc_now", lambda: clock["now"])
    return clock


@contextmanager
def make_search_bot(
    places: FakePlaces | None, miniapp_url: str | None = None, *, miniapp_ready: bool = False
) -> Iterator[SearchBot]:
    """``miniapp_ready`` is off unless a test asks for it: the dialog exists only without the
    Mini App button, as in the project without ``MINIAPP_URL``."""
    clock = Clock()
    db = FakeDatabase(clock)
    users = UsersService(db.unit_of_work, clock=clock)
    t = Translator(load_catalog(), strict=True)
    settings = load_settings(
        _env_file=None, app_env="test", miniapp_url=miniapp_url, **FAKE_SECRETS
    )
    services = BotServices(
        settings=settings, users=users, translator=t, places=places, miniapp_ready=miniapp_ready
    )
    application = build_application(services)
    telegram = Telegram(AsyncMock(), AsyncMock(), AsyncMock())
    _ORDER.clear()
    _MARKUPS.clear()

    def recording(mock: AsyncMock) -> AsyncMock:
        async def call(*args: object, **kwargs: object) -> None:
            _ORDER.append(mock)
            _MARKUPS.append(kwargs.get("reply_markup"))

        mock.side_effect = call
        return mock

    recording(telegram.send_message)
    recording(telegram.edit_message_text)

    async def get_me(self: ExtBot, *args: object, **kwargs: object) -> User:  # type: ignore[type-arg]
        self._bot_user = User(**BOT_USER)
        return self._bot_user

    with ExitStack() as stack:
        stack.enter_context(patch.object(ExtBot, "get_me", get_me))
        for name in ("send_message", "edit_message_text", "answer_callback_query"):
            stack.enter_context(patch.object(ExtBot, name, getattr(telegram, name)))
        built = SearchBot(application, telegram, db, users, t, places=places)
        try:
            yield built
        finally:
            built.close()


@pytest.fixture
def places() -> FakePlaces:
    return FakePlaces()


@pytest.fixture
def bot(places: FakePlaces) -> Iterator[SearchBot]:
    with make_search_bot(places) as built:
        yield built


def S(value: str) -> str:  # noqa: N802 - short builder for search callback data
    return callbacks.encode(callbacks.SEARCH, value)


def _start(bot: SearchBot, language: str = "en") -> list[dict[str, Any]]:
    return [bot.message("/start", language_code=language), bot.message("/search")]


def _one_way_until_summary(bot: SearchBot, language: str = "en") -> list[dict[str, Any]]:
    return [
        *_start(bot, language),
        bot.press(S("from")),
        bot.press(S("ap.GVA")),
        bot.message("London Heathrow"),
        bot.press(S("oneway")),
        bot.message("15.01.2027"),
    ]


def _price_like(text: str) -> bool:
    return bool(re.search(r"CHF|EUR|USD|€|\$|£|\d+[.,]\d{2}\b(?!\.)", text))


# --- wiring ------------------------------------------------------------------------------


def test_conversation_uses_the_job_queue_for_its_time_out(bot: SearchBot) -> None:
    conversation = bot.conversation
    assert conversation.conversation_timeout == timedelta(minutes=10)
    assert conversation.persistent is False
    assert conversation.allow_reentry is True
    assert bot.application.job_queue is not None  # python-telegram-bot[job-queue]
    assert bot.application.persistence is None  # dialog state is never stored


def test_search_button_only_when_places_is_configured(places: FakePlaces) -> None:
    with make_search_bot(places) as with_places:
        with_places.run_steps(with_places.message("/start", language_code="en"))
        # A new user first picks the language; the main menu comes after that choice.
        with_places.run_steps(with_places.press("lang:en"))
        assert ("Search for a trip", "search:start") in with_places.last_buttons()

    with make_search_bot(None) as without:
        without.run_steps(without.message("/start", language_code="en"), without.press("lang:en"))
        assert all(data != "search:start" for _, data in without.last_buttons())


# --- entry ------------------------------------------------------------------------------


def test_without_places_service_search_is_honestly_unavailable() -> None:
    # Not declared ready, even with MINIAPP_URL set: no hint to continue in the app.
    with make_search_bot(None, miniapp_url=MINIAPP_URL) as bot:
        bot.run_steps(*_start(bot), bot.message("Paris"))

        texts = bot.telegram.sent_texts()
        assert texts[1] == bot.t.t("search.not_available", "en")
        assert texts[2] == bot.t.t("menu.title", "en")  # plain text: no dialog is open
        assert bot.draft() is None


def test_no_swiss_airports_from_places_means_unavailable(places: FakePlaces) -> None:
    places.airports = [PlaceOption("zr", "broken"), PlaceOption("ZRH1", "broken")]
    with make_search_bot(places) as bot:
        bot.run_steps(*_start(bot))
        assert bot.telegram.sent_texts()[1] == bot.t.t("search.not_available", "en")
        assert bot.draft() is None


def test_search_needs_a_stored_profile_and_creates_none(bot: SearchBot) -> None:
    bot.run_steps(
        bot.message("/search", language_code="de"), bot.press(S("start"), language_code="de")
    )

    assert bot.users.get(USER_ID) is None
    assert bot.telegram.sent_texts() == [bot.t.t("errors.start_again", "de")]
    assert bot.telegram.answers() == [bot.t.t("errors.start_again", "de")]
    assert bot.draft() is None


def test_menu_button_starts_the_dialog(bot: SearchBot) -> None:
    bot.run_steps(bot.message("/start", language_code="en"), bot.press(S("start")))

    assert bot.telegram.edited_texts() == [bot.t.t("search.direction_prompt", "en")]
    assert [d for _, d in bot.last_buttons()] == ["search:from", "search:to", "search:cancel"]


# --- the whole dialog ----------------------------------------------------------------------


def test_one_way_from_switzerland_until_honest_no_results(places: FakePlaces) -> None:
    with make_search_bot(places, miniapp_url=MINIAPP_URL) as bot:
        bot.run_steps(*_one_way_until_summary(bot))
        summary = bot.last_text()
        assert summary == "\n".join(
            [
                "Please check your search:",
                "",
                "Route: Geneva (GVA) → London Heathrow (LHR)",
                "Trip: One way",
                "Outbound: 15.01.2027",
            ]
        )
        assert [d for _, d in bot.last_buttons()] == [
            "search:confirm",
            "search:ed.dir",
            "search:ed.ap",
            "search:ed.pl",
            "search:ed.trip",
            "search:ed.dep",  # one way: no return date to change
            "search:cancel",
        ]
        assert bot.draft() is not None

        bot.run_steps(bot.press(S("confirm")))

        # No hint to open the Mini App (not built yet), even with MINIAPP_URL set.
        assert bot.last_text() == bot.t.t("search.results_unavailable", "en")
        assert all(data is not None for _, data in bot.last_buttons())  # no web_app button
        assert bot.draft() is None  # dialog data removed
        assert not bot.conversation.timeout_jobs  # no time-out job left
        assert not any(_price_like(text) for text in bot.all_texts())


def test_airport_buttons_come_from_places(bot: SearchBot, places: FakePlaces) -> None:
    bot.run_steps(*_start(bot), bot.press(S("from")))

    assert bot.last_text() == bot.t.t("search.swiss_airport_prompt", "en")
    assert bot.last_buttons() == [
        ("Zurich (ZRH)", "search:ap.ZRH"),
        ("Geneva (GVA)", "search:ap.GVA"),
        ("Basel (BSL)", "search:ap.BSL"),
        ("Back", "search:back"),
        ("Cancel", "search:cancel"),
    ]
    assert ("swiss_airports", "", "en") in places.calls


def test_return_trip_to_switzerland_with_a_choice_of_places(bot: SearchBot) -> None:
    bot.run_steps(
        *_start(bot, "fr"),
        bot.press(S("to")),
        bot.press(S("ap.ZRH")),
        bot.message("  Paris "),
    )
    assert bot.last_text() == bot.t.t("search.choose_place", "fr")
    assert [d for _, d in bot.last_buttons()] == [
        "search:pl.CDG",
        "search:pl.ORY",
        "search:back",
        "search:cancel",
    ]

    bot.run_steps(
        bot.press(S("pl.ORY")),
        bot.press(S("return")),
        bot.message("20.12.2026"),
        bot.message("03.01.2027"),
    )
    t = bot.t
    route = {"origin": "Paris Orly (ORY)", "destination": "Zurich (ZRH)"}
    assert bot.last_text() == "\n".join(
        [
            t.t("search.summary_title", "fr"),
            "",
            t.t("search.summary_route", "fr", **route),
            t.t("search.summary_trip_type", "fr", trip_type=t.t("search.round_trip", "fr")),
            t.t("search.summary_departure", "fr", date="20.12.2026"),
            t.t("search.summary_return", "fr", date="03.01.2027"),
        ]
    )


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_whole_dialog_in_every_language(bot: SearchBot, language: str) -> None:
    """Every step is translated (the translator is strict: a missing key raises)."""
    bot.run_steps(
        *_start(bot, language),
        bot.press(S("to")),
        bot.press(S("ap.BSL")),
        bot.message("lhr"),
        bot.press(S("return")),
        bot.message("10.02.2027"),
        bot.message("09.02.2027"),  # before the outbound date
        bot.message("12.02.2027"),
        bot.press(S("confirm")),
    )
    t = bot.t
    texts = bot.all_texts()
    for key in (
        "search.direction_prompt",
        "search.swiss_airport_prompt",
        "search.origin_prompt",
        "search.trip_type_prompt",
        "search.departure_date_prompt",
        "search.return_date_prompt",
        "errors.return_before_departure",
        "search.summary_title",
        "search.results_unavailable",
    ):
        assert any(t.t(key, language) in text for text in texts), key
    assert not any(_price_like(text) for text in texts)
    assert bot.draft() is None


# --- validation ---------------------------------------------------------------------------


def test_unknown_place_is_rejected_and_asked_again(bot: SearchBot) -> None:
    bot.run_steps(
        *_start(bot), bot.press(S("from")), bot.press(S("ap.ZRH")), bot.message("Atlantis")
    )

    assert bot.last_text() == "\n\n".join(
        [bot.t.t("errors.unknown_place", "en"), bot.t.t("search.destination_prompt", "en")]
    )
    assert bot.draft().other_place is None  # type: ignore[union-attr]

    bot.run_steps(bot.message("LHR"))  # the dialog is still waiting for the place
    assert bot.last_text() == bot.t.t("search.trip_type_prompt", "en")


@pytest.mark.parametrize("text", ["   ", "x" * 65, "Par​is", "Paris\x00"])
def test_malformed_place_text_is_rejected_without_lookup(
    bot: SearchBot, places: FakePlaces, text: str
) -> None:
    bot.run_steps(*_start(bot), bot.press(S("from")), bot.press(S("ap.ZRH")))
    places.calls.clear()
    bot.run_steps(bot.message(text))

    assert bot.last_text().startswith(bot.t.t("errors.unknown_place", "en"))
    assert [c for c in places.calls if c[0] == "find"] == []


def test_same_place_on_both_ends_is_rejected(bot: SearchBot) -> None:
    bot.run_steps(*_start(bot), bot.press(S("from")), bot.press(S("ap.ZRH")), bot.message("Zurich"))

    assert bot.last_text().startswith(bot.t.t("errors.same_place", "en"))
    assert bot.draft().other_place is None  # type: ignore[union-attr]


def test_place_code_not_offered_is_never_accepted(bot: SearchBot, places: FakePlaces) -> None:
    """A forged button (a code the dialog did not offer) is not even looked up."""
    bot.run_steps(*_start(bot), bot.press(S("from")), bot.press(S("ap.ZRH")))
    places.calls.clear()
    # With the current version, so that the offered-code check itself is tested.
    bot.run_steps(bot.press(bot.forged(S("pl.LHR"))))
    bot.run_steps(bot.press(bot.forged(S("pl.XXX"))))

    # The forged codes are never looked up (rendering the step may look up the
    # quick-choice cities; FakePlaces knows none of them).
    assert [c for c in places.calls if c[0] == "get" and c[1] in ("LHR", "XXX")] == []
    assert bot.draft().other_place is None  # type: ignore[union-attr]
    assert bot.last_text().startswith(bot.t.t("errors.unknown_place", "en"))


def test_offered_code_unknown_to_places_is_rejected(bot: SearchBot, places: FakePlaces) -> None:
    places.matches["mystery"] = [PlaceOption("QQQ", "Mystery"), PlaceOption("QQW", "Mystery 2")]
    bot.run_steps(
        *_start(bot),
        bot.press(S("from")),
        bot.press(S("ap.ZRH")),
        bot.message("mystery"),
        lambda: places.matches.pop("mystery"),  # places no longer knows these codes
        bot.press(S("pl.QQQ")),  # offered, but places.get() does not know it (any more)
    )

    assert ("get", "QQQ", "en") in places.calls
    assert bot.draft().other_place is None  # type: ignore[union-attr]
    assert bot.last_text().startswith(bot.t.t("errors.unknown_place", "en"))


def test_malformed_codes_from_places_are_ignored(bot: SearchBot, places: FakePlaces) -> None:
    places.matches["odd"] = [PlaceOption("lh", "bad"), PlaceOption("LHR", "London Heathrow")]
    bot.run_steps(*_start(bot), bot.press(S("from")), bot.press(S("ap.ZRH")), bot.message("odd"))

    assert bot.draft().other_place == LHR  # type: ignore[union-attr]


@pytest.mark.parametrize("data", ["ap.JFK", "ap.LHR"])
def test_airport_not_offered_by_places_is_rejected(bot: SearchBot, data: str) -> None:
    bot.run_steps(*_start(bot), bot.press(S("from")))
    bot.run_steps(bot.press(bot.forged(S(data))))  # current version, code not offered

    assert bot.draft().swiss_airport is None  # type: ignore[union-attr]
    assert bot.last_text().startswith(bot.t.t("errors.unknown_place", "en"))


@pytest.mark.parametrize("data", ["ap.JFK", "ap.LHR"])
def test_airport_not_offered_without_the_current_version_is_outdated(
    bot: SearchBot, data: str
) -> None:
    bot.run_steps(*_start(bot), bot.press(S("from")))
    sent = len(bot.all_texts())
    bot.run_steps(bot.press(S(data)))

    assert bot.draft().swiss_airport is None  # type: ignore[union-attr]
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")
    assert len(bot.all_texts()) == sent


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("30.11.2026", "errors.date_in_past"),
        ("31.02.2027", "errors.invalid_date"),
        ("2027-01-15", "errors.invalid_date"),
        ("tomorrow", "errors.invalid_date"),
    ],
)
def test_bad_departure_date_is_rejected(bot: SearchBot, text: str, error: str) -> None:
    steps = _one_way_until_summary(bot)[:-1]
    bot.run_steps(*steps, bot.message(text))

    assert bot.last_text() == "\n\n".join(
        [bot.t.t(error, "en"), bot.t.t("search.departure_date_prompt", "en")]
    )
    assert bot.draft().departure is None  # type: ignore[union-attr]


def test_today_is_the_date_in_zurich_in_winter(
    bot: SearchBot, zurich_clock: dict[str, datetime]
) -> None:
    # 23:30 UTC on 31 December is already 00:30 on 1 January in Zurich (CET, UTC+1).
    zurich_clock["now"] = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
    steps = _one_way_until_summary(bot)[:-1]
    bot.run_steps(*steps, bot.message("31.12.2026"))
    assert bot.last_text().startswith(bot.t.t("errors.date_in_past", "en"))

    bot.run_steps(bot.message("01.01.2027"))
    assert bot.draft().departure == date(2027, 1, 1)  # type: ignore[union-attr]


def test_today_in_zurich_follows_cet_and_cest() -> None:
    today = search_module.today_in_zurich
    # Winter, CET (UTC+1).
    assert today(datetime(2027, 1, 15, 22, 59, tzinfo=UTC)) == date(2027, 1, 15)
    assert today(datetime(2027, 1, 15, 23, 0, tzinfo=UTC)) == date(2027, 1, 16)
    # Summer, CEST (UTC+2): the day changes one hour earlier in UTC.
    assert today(datetime(2027, 6, 30, 21, 59, tzinfo=UTC)) == date(2027, 6, 30)
    assert today(datetime(2027, 6, 30, 22, 0, tzinfo=UTC)) == date(2027, 7, 1)
    # Around the switch to summer time (28 March 2027, 01:00 UTC).
    assert today(datetime(2027, 3, 27, 23, 0, tzinfo=UTC)) == date(2027, 3, 28)
    assert today(datetime(2027, 3, 28, 22, 0, tzinfo=UTC)) == date(2027, 3, 29)
    # And back to winter time (31 October 2027, 01:00 UTC).
    assert today(datetime(2027, 10, 30, 21, 59, tzinfo=UTC)) == date(2027, 10, 30)
    assert today(datetime(2027, 10, 30, 22, 0, tzinfo=UTC)) == date(2027, 10, 31)
    assert today(datetime(2027, 10, 31, 22, 59, tzinfo=UTC)) == date(2027, 10, 31)
    assert today(datetime(2027, 10, 31, 23, 0, tzinfo=UTC)) == date(2027, 11, 1)


def test_today_is_the_date_in_zurich_in_summer(
    bot: SearchBot, zurich_clock: dict[str, datetime]
) -> None:
    # 22:30 UTC on 30 June is already 00:30 on 1 July in Zurich (CEST, UTC+2);
    # with CET (UTC+1) it would still be 30 June.
    zurich_clock["now"] = datetime(2027, 6, 30, 22, 30, tzinfo=UTC)
    steps = _one_way_until_summary(bot)[:-1]
    bot.run_steps(*steps, bot.message("30.06.2027"))
    assert bot.last_text().startswith(bot.t.t("errors.date_in_past", "en"))

    bot.run_steps(bot.message("01.07.2027"))
    assert bot.draft().departure == date(2027, 7, 1)  # type: ignore[union-attr]


def test_zurich_time_zone_does_not_need_a_system_database() -> None:
    """python:*-slim images have no /usr/share/zoneinfo; Windows has none either.

    ``tzdata`` must be a declared runtime dependency (other packages pull it in on
    Windows only), and Europe/Zurich must load from it alone.
    """
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    dependencies = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["dependencies"]
    assert any(re.match(r"tzdata\b", dependency) for dependency in dependencies)

    saved = zoneinfo.TZPATH
    zoneinfo.reset_tzpath([])  # no system time zone database at all
    try:
        zone = zoneinfo.ZoneInfo.no_cache("Europe/Zurich")
    finally:
        zoneinfo.reset_tzpath(saved)
    assert datetime(2027, 1, 15, 12, tzinfo=UTC).astimezone(zone).utcoffset() == timedelta(hours=1)
    assert datetime(2027, 7, 15, 12, tzinfo=UTC).astimezone(zone).utcoffset() == timedelta(hours=2)


def test_today_in_zurich_reads_the_clock_when_no_time_is_given(
    zurich_clock: dict[str, datetime],
) -> None:
    zurich_clock["now"] = datetime(2027, 7, 1, 21, 30, tzinfo=UTC)
    assert search_module.today_in_zurich() == date(2027, 7, 1)
    zurich_clock["now"] = datetime(2027, 7, 1, 22, 30, tzinfo=UTC)
    assert search_module.today_in_zurich() == date(2027, 7, 2)


def test_dates_are_checked_again_on_confirmation(
    bot: SearchBot, zurich_clock: dict[str, datetime]
) -> None:
    def next_day_after_departure() -> None:
        zurich_clock["now"] = datetime(2027, 1, 16, 9, 0, tzinfo=UTC)

    bot.run_steps(*_one_way_until_summary(bot), next_day_after_departure, bot.press(S("confirm")))

    assert bot.last_text() == "\n\n".join(
        [bot.t.t("errors.date_in_past", "en"), bot.t.t("search.departure_date_prompt", "en")]
    )
    assert bot.draft() is not None  # still in the dialog, at the outbound date
    assert not any(bot.t.t("search.results_unavailable", "en") in x for x in bot.all_texts())


# --- buttons and text out of place -------------------------------------------------------------


def test_text_where_a_button_is_expected_repeats_the_question(bot: SearchBot) -> None:
    bot.run_steps(*_start(bot), bot.message("Geneva please"))

    assert bot.last_text() == bot.t.t("search.direction_prompt", "en")
    assert [d for _, d in bot.last_buttons()] == ["search:from", "search:to", "search:cancel"]
    assert bot.draft() is not None


def test_button_of_an_earlier_step_changes_nothing(bot: SearchBot) -> None:
    bot.run_steps(*_start(bot), bot.press(S("from")), bot.press(S("confirm")), bot.press(S("to")))

    draft = bot.draft()
    assert draft.from_switzerland is True  # type: ignore[union-attr]
    assert bot.telegram.answers()[-2:] == [bot.t.t("errors.unknown_action", "en")] * 2
    assert bot.conversation.timeout_jobs  # still open, time-out restarted


def test_the_old_edit_all_button_is_gone(bot: SearchBot) -> None:
    # "search:edit" restarted the dialog with empty values; it is replaced by targeted
    # editing (tests/test_bot_search_navigation.py). An old button changes nothing.
    bot.run_steps(*_one_way_until_summary(bot))
    before = bot.draft()
    bot.run_steps(bot.press("search:edit"))

    assert bot.draft() == before
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")


@pytest.mark.parametrize(
    "data",
    [
        "search:ap.zrh",  # lower case: not a code
        "search:ap.ZRH.x",
        "search:ap.ZRHX",
        "search:ap.",
        "search:from.x",
        "search:confirm",  # a real button, but of a later step
        "search:" + "A" * 60,  # too long for callback data
        "search:ap.ZRÜ",  # not ASCII
    ],
)
def test_forged_search_data_in_the_dialog_changes_nothing(bot: SearchBot, data: str) -> None:
    bot.run_steps(*_start(bot), bot.press(S("from")))
    before = bot.draft()
    sent = len(bot.all_texts())

    bot.run_steps(bot.press(data))

    assert bot.draft() == before
    assert bot.draft().swiss_airport is None  # type: ignore[union-attr]
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")
    assert len(bot.all_texts()) == sent  # no new or edited message
    bot.run_steps(bot.press(S("ap.ZRH")))  # the dialog still works
    assert bot.last_text() == bot.t.t("search.destination_prompt", "en")


@pytest.mark.parametrize("data", ["forged:x", "menu:search", "lang:es", "xyz"])
def test_forged_other_data_in_the_dialog_leaves_it_safely(bot: SearchBot, data: str) -> None:
    bot.run_steps(*_start(bot), bot.press(S("from")), bot.press(data))

    assert bot.draft() is None
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")
    assert bot.users.get(USER_ID).language == "en"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "data", ["search:from", "search:ap.ZRH", "search:pl.LHR", "search:confirm", "search:cancel"]
)
def test_search_buttons_without_an_open_dialog_do_nothing(
    bot: SearchBot, places: FakePlaces, data: str
) -> None:
    bot.run_steps(bot.message("/start", language_code="it"))
    places.calls.clear()

    bot.run_steps(bot.press(data, language_code="it"))

    assert bot.draft() is None
    assert places.calls == []
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "it")
    assert bot.telegram.edited_texts() == []


def test_empty_callback_data_does_not_reach_search_buttons(bot: SearchBot) -> None:
    """PTB 22.8 lets pattern handlers match empty callback data; search buttons do not."""
    bot.run_steps(*_start(bot), bot.press(""))

    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")
    assert bot.draft() is None  # a non-search button leaves the dialog


# --- leaving: cancel, other commands, menu buttons ------------------------------------------------


@pytest.mark.parametrize("how", ["command", "button"])
def test_cancel_removes_the_dialog_data(bot: SearchBot, how: str) -> None:
    cancel = bot.message("/cancel") if how == "command" else bot.press(S("cancel"))
    bot.run_steps(*_one_way_until_summary(bot), cancel, bot.message("16.01.2027"))

    texts = bot.all_texts()
    cancelled = "\n\n".join([bot.t.t("search.cancelled", "en"), bot.t.t("menu.title", "en")])
    assert cancelled in texts
    assert bot.draft() is None
    assert not bot.conversation.timeout_jobs
    # Afterwards a date is just text: main menu, no dialog.
    assert bot.last_text() == bot.t.t("menu.title", "en")


def test_cancel_without_a_dialog(bot: SearchBot) -> None:
    bot.run_steps(bot.message("/start", language_code="it"), bot.message("/cancel"))
    assert bot.telegram.sent_texts()[-1] == bot.t.t("search.nothing_to_cancel", "it")


def test_cancel_without_a_profile_creates_none(bot: SearchBot) -> None:
    bot.run_steps(bot.message("/cancel", language_code="ru"))
    assert bot.users.get(USER_ID) is None
    assert bot.telegram.sent_texts() == [bot.t.t("search.nothing_to_cancel", "ru")]


def test_other_command_leaves_the_dialog_and_runs(bot: SearchBot) -> None:
    bot.run_steps(*_start(bot), bot.press(S("from")), bot.message("/help"), bot.message("ZRH"))

    texts = bot.telegram.sent_texts()
    assert texts[-2] == expected_help(bot.t, "en", search=True)
    assert texts[-1] == bot.t.t("menu.title", "en")  # "ZRH" is plain text now
    assert bot.draft() is None
    assert not bot.conversation.timeout_jobs


def test_menu_button_leaves_the_dialog_and_works(bot: SearchBot) -> None:
    bot.run_steps(*_start(bot), bot.press(S("from")), bot.press("menu:settings"))

    assert bot.t.t("settings.title", "en") in bot.last_text()
    assert bot.draft() is None


def test_deletedata_during_the_dialog_drops_it(bot: SearchBot) -> None:
    bot.run_steps(*_one_way_until_summary(bot), bot.message("/deletedata"))

    assert bot.last_text() == bot.t.t("deletedata.prompt", "en")
    assert bot.draft() is None


def test_search_again_restarts_with_a_fresh_draft(bot: SearchBot) -> None:
    bot.run_steps(*_one_way_until_summary(bot), bot.message("/search"))

    assert bot.last_text() == bot.t.t("search.direction_prompt", "en")
    draft = bot.draft()
    assert isinstance(draft, search_module.SearchDraft)
    # Only the keyboard version is set: every value of the previous search is gone.
    assert draft == search_module.SearchDraft(language="en", version=draft.version)


# --- time-out (JobQueue) -------------------------------------------------------------------------


def test_time_out_job_is_scheduled_and_ends_the_dialog(bot: SearchBot) -> None:
    seen: dict[str, float] = {}

    async def fire_time_out() -> None:
        [job] = bot.conversation.timeout_jobs.values()
        assert job.next_t is not None
        seen["delay"] = (job.next_t - datetime.now(UTC)).total_seconds()
        await job.run(bot.application)

    bot.run_steps(*_start(bot, "de"), bot.press(S("to")), after=fire_time_out)

    assert 590 < seen["delay"] <= 600
    assert bot.last_text() == bot.t.t("search.timed_out", "de", minutes=10)
    # The way back is a button: the main menu, with the search button the text names.
    assert ("Reise suchen", "search:start") in bot.last_buttons()
    assert "/" not in bot.last_text()
    assert bot.draft() is None
    assert not bot.conversation.timeout_jobs

    bot.run_steps(bot.press(S("ap.ZRH")))  # an old button after the time-out
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "de")
    assert bot.draft() is None


def test_time_out_fires_by_itself(monkeypatch: pytest.MonkeyPatch, places: FakePlaces) -> None:
    """With a short time-out the JobQueue ends the dialog without any further update."""
    monkeypatch.setattr(search_module, "CONVERSATION_TIMEOUT", timedelta(seconds=0.3))
    with make_search_bot(places) as bot:

        async def wait() -> None:
            for _ in range(50):
                if bot.draft() is None:
                    return
                await asyncio.sleep(0.05)

        bot.run_steps(*_start(bot, "ru"), bot.press(S("from")), after=wait)

        assert bot.draft() is None
        assert bot.last_text() == bot.t.t("search.timed_out", "ru", minutes=0)
        assert not bot.conversation.timeout_jobs


def test_each_answer_restarts_the_time_out(bot: SearchBot) -> None:
    jobs: list[object] = []

    async def remember() -> None:
        jobs.extend(bot.conversation.timeout_jobs.values())

    bot.run_steps(*_start(bot), after=remember)
    bot.run_steps(bot.press(S("from")), after=remember)

    assert len(jobs) == 2 and jobs[0] is not jobs[1]


# --- privacy ------------------------------------------------------------------------------------


def test_dialog_writes_nothing_to_the_database(bot: SearchBot) -> None:
    bot.run_steps(bot.message("/start", language_code="en"))
    before = bot.users.get(USER_ID)

    bot.run_steps(*_one_way_until_summary(bot)[2:], bot.press(S("confirm")))

    after = bot.users.get(USER_ID)
    assert after is not None and before is not None
    assert after.settings == before.settings  # e.g. the airport is not saved as "home"
    assert after.language == before.language


def test_logs_never_contain_dialog_input_or_ids(bot: SearchBot) -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretMaskingFilter([TOKEN]))
    root = logging.getLogger()
    saved = {name: logging.getLogger(name).level for name in ("", "telegram")}
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    quiet_library_loggers()
    try:
        bot.run_steps(
            *_start(bot),
            bot.press(S("from")),
            bot.press(S("ap.ZRH")),
            bot.message("Atlantis-31337"),
            bot.message("London Heathrow"),
            bot.press(S("oneway")),
            bot.message("15.01.2027"),
            bot.press(S("confirm")),
        )
    finally:
        root.removeHandler(handler)
        for name, level in saved.items():
            logging.getLogger(name).setLevel(level)

    output = stream.getvalue()
    for leaked in (TOKEN, "Atlantis-31337", "London Heathrow", USER_NAME, str(USER_ID)):
        assert leaked not in output


def test_search_callback_constants_are_valid() -> None:
    values = [
        callbacks.SEARCH_START,
        callbacks.SEARCH_FROM_CH,
        callbacks.SEARCH_TO_CH,
        f"{callbacks.SEARCH_AIRPORT}.ZRH",
        f"{callbacks.SEARCH_PLACE}.LHR",
        callbacks.SEARCH_ONE_WAY,
        callbacks.SEARCH_RETURN,
        callbacks.SEARCH_CONFIRM,
        callbacks.SEARCH_CANCEL,
        callbacks.SEARCH_BACK,
        callbacks.SEARCH_KEEP,
        *(f"{callbacks.SEARCH_EDIT}.{field}" for field in callbacks.EDIT_FIELDS),
    ]
    for value in values:
        assert callbacks.decode(callbacks.encode(callbacks.SEARCH, value)) == ("search", value)
