"""Search dialog: quick choice of cities on the place step.

LON, PAR, MIL, TYO, CHI, WAS, YTO, SAO — city entries of the real catalog, offered as
buttons ("Quick choice", not "popular": there are no popularity data) in addition to
typing any city or airport. Names come from ``PlacesService``; a chosen city goes
through ``PlacesPort.get`` and the usual acceptance.

The dialog runs with the real catalog (``PlacesAdapter`` over ``PlacesService``), wrapped
to record the calls it receives.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from app.bot import __main__ as bot_main
from app.bot import callbacks, quick_choice
from app.bot.handlers import search as search_module
from app.bot.places_adapter import PlacesAdapter
from app.bot.services import SERVICES_KEY, BotServices, PlaceOption
from app.modules.i18n import SUPPORTED_LANGUAGES, load_catalog
from app.modules.places import PlaceKind, PlacesService
from tests.fakes import FAKE_SECRETS
from tests.test_bot_menu import TOKEN
from tests.test_bot_search import (
    S,
    SearchBot,
    _last_call,
    _start,
    make_search_bot,
    zurich_clock,  # noqa: F401 - autouse fixture: "today" is 2026-12-01 in Zurich
)

CODES = ["LON", "PAR", "MIL", "TYO", "CHI", "WAS", "YTO", "SAO"]
COMMAND = re.compile(r"/[A-Za-z]")
POPULAR = re.compile(r"popul|beliebt|популяр", re.IGNORECASE)


class RecordingAdapter(PlacesAdapter):
    """The real adapter, recording every call (to see what the dialog asks for)."""

    def __init__(self, service: PlacesService) -> None:
        super().__init__(service)
        self.calls: list[tuple[str, str]] = []

    def find(self, query: str, language: str) -> Sequence[PlaceOption]:
        self.calls.append(("find", query))
        return super().find(query, language)

    def get(self, code: str, language: str) -> PlaceOption | None:
        self.calls.append(("get", code))
        return super().get(code, language)


@pytest.fixture(scope="module")
def service() -> PlacesService:
    return PlacesService.from_file()


@pytest.fixture
def adapter(service: PlacesService) -> RecordingAdapter:
    return RecordingAdapter(service)


@pytest.fixture
def bot(adapter: RecordingAdapter) -> Iterator[SearchBot]:
    with make_search_bot(adapter) as built:  # type: ignore[arg-type]
        yield built


def _rows(bot: SearchBot) -> list[list[tuple[str, str]]]:
    markup = _last_call(bot.telegram).kwargs["reply_markup"]
    return [
        [(b.text, re.sub(r"-[0-9a-f]{8}$", "", b.callback_data)) for b in row]
        for row in markup.inline_keyboard
    ]


def _draft(bot: SearchBot) -> search_module.SearchDraft:
    draft = bot.draft()
    assert isinstance(draft, search_module.SearchDraft)
    return draft


def _until_place(bot: SearchBot, lang: str = "en", direction: str = "from") -> list[Any]:
    return [*_start(bot, lang), bot.press(S(direction)), bot.press(S("ap.ZRH"))]


# --- the list itself ----------------------------------------------------------------------


def test_the_list_is_the_approved_one() -> None:
    assert list(quick_choice.QUICK_CHOICE_CODES) == CODES
    assert "MOW" not in CODES and "BUE" not in CODES


def test_every_code_is_an_available_city_of_the_catalog_once(service: PlacesService) -> None:
    assert len(set(CODES)) == len(CODES)
    for code in CODES:
        place = service.catalog.by_code[code]
        assert place.kind is PlaceKind.CITY and place.is_available
        assert place.airports  # linked airports, as the catalog has them
    assert quick_choice.check_quick_choice(service) == []


@pytest.mark.parametrize(
    ("codes", "problem"),
    [
        (["LON", "XXX"], "XXX is not in the places catalog"),
        (["LON", "CDG"], "CDG is not a city"),
        (["LON", "LON"], "a code twice"),
    ],
)
def test_check_finds_a_list_that_does_not_match_the_catalog(
    service: PlacesService, codes: list[str], problem: str
) -> None:
    assert any(problem in p for p in quick_choice.check_quick_choice(service, codes))


def test_start_up_stops_when_the_list_does_not_match_the_catalog(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("DATABASE_URL", FAKE_SECRETS["database_url"])
    monkeypatch.setattr(quick_choice, "QUICK_CHOICE_CODES", ("LON", "XXX"))
    started: list[BotServices] = []

    async def run_bot(application: Any) -> None:
        started.append(application.bot_data[SERVICES_KEY])

    with patch.object(bot_main, "run_bot", run_bot), patch.object(bot_main.Database, "dispose"):
        code = bot_main.main()

    assert code == bot_main.EXIT_CONFIG
    assert started == []
    assert "XXX is not in the places catalog" in capsys.readouterr().err


def test_production_start_up_accepts_the_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("DATABASE_URL", FAKE_SECRETS["database_url"])
    monkeypatch.chdir(tmp_path)
    with (
        patch.object(bot_main, "run_bot", lambda application: _noop()),
        patch.object(bot_main.Database, "dispose"),
    ):
        assert bot_main.main() == bot_main.EXIT_OK


async def _noop() -> None:
    return None


# --- the place step -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("direction", "prompt"),
    [("from", "search.destination_prompt"), ("to", "search.origin_prompt")],
)
def test_quick_choice_on_the_place_step_in_both_directions(
    bot: SearchBot, service: PlacesService, direction: str, prompt: str
) -> None:
    bot.run_steps(*_until_place(bot, "en", direction))

    t = bot.t
    assert bot.last_text() == f"{t.t(prompt, 'en')}\n\n{t.t('search.quick_choice', 'en')}"
    rows = _rows(bot)
    quick = [cell for row in rows[:4] for cell in row]
    assert all(len(row) == 2 for row in rows[:4])  # two per row
    assert [data for _, data in quick] == [f"search:qc.{c}" for c in CODES]
    assert [label for label, _ in quick] == [service.get(c, "en").display_name for c in CODES]
    assert rows[4:] == [
        [(t.t("search.other_place", "en"), "search:other")],
        [(t.t("search.back", "en"), "search:back"), (t.t("search.cancel", "en"), "search:cancel")],
    ]


def test_the_swiss_airport_step_is_unchanged(bot: SearchBot) -> None:
    bot.run_steps(*_start(bot), bot.press(S("from")))
    assert not any(d.startswith("search:qc.") for _, d in bot.last_buttons() if d)


@pytest.mark.parametrize("code", CODES)
def test_each_button_chooses_its_city_through_the_places_port(
    bot: SearchBot, adapter: RecordingAdapter, service: PlacesService, code: str
) -> None:
    bot.run_steps(*_until_place(bot))
    adapter.calls.clear()

    bot.run_steps(bot.press(S(f"qc.{code}")))

    assert adapter.calls == [("get", code)]  # looked up again before acceptance
    assert _draft(bot).other_place == PlaceOption(code, service.get(code, "en").name)
    assert bot.last_text() == bot.t.t("search.trip_type_prompt", "en")


def test_a_quick_city_is_the_same_choice_as_the_city_from_the_search_results(
    bot: SearchBot,
) -> None:
    bot.run_steps(*_until_place(bot), bot.press(S("qc.PAR")))
    from_quick = _draft(bot).other_place

    bot.run_steps(*_until_place(bot), bot.message("Paris"))
    # Typing still offers the city first, then its linked airports (catalog links).
    assert [d for _, d in bot.last_buttons()][:3] == [
        "search:pl.PAR",
        "search:pl.CDG",
        "search:pl.ORY",
    ]
    bot.run_steps(bot.press(S("pl.PAR")))

    assert _draft(bot).other_place == from_quick == PlaceOption("PAR", "Paris")


def test_whole_dialog_after_a_quick_choice(bot: SearchBot) -> None:
    bot.run_steps(
        *_until_place(bot, "en", "to"),
        bot.press(S("qc.TYO")),
        bot.press(S("oneway")),
        bot.press(S("m.202701")),
        bot.press(S("d.20270115")),
    )
    assert "Tokyo (TYO) → Zurich Airport (ZRH)" in bot.last_text()
    bot.run_steps(bot.press(S("confirm")))
    assert bot.last_text() == bot.t.t("search.results_unavailable", "en")


# --- typing another place ---------------------------------------------------------------


def test_other_city_or_airport_shows_the_step_for_typing(bot: SearchBot) -> None:
    bot.run_steps(*_until_place(bot))
    sent = len(bot.telegram.sent_texts())
    bot.run_steps(bot.press(S("other")))

    assert bot.last_text() == bot.t.t("search.destination_prompt", "en")
    assert [d for _, d in bot.last_buttons()] == ["search:back", "search:cancel"]
    assert len(bot.telegram.sent_texts()) == sent  # the same message, edited

    bot.run_steps(bot.message("Женева"))  # any place of the catalog, as before
    assert _draft(bot).other_place is not None and _draft(bot).other_place.code == "GVA"


def test_typing_works_without_pressing_other(bot: SearchBot, adapter: RecordingAdapter) -> None:
    bot.run_steps(*_until_place(bot), bot.message("Buenos Aires"))
    # Not in the quick choice, still found by the usual search.
    assert ("find", "Buenos Aires") in adapter.calls
    assert [d for _, d in bot.last_buttons()][:1] == ["search:pl.BUE"]


def test_back_and_cancel_keep_their_rules(bot: SearchBot) -> None:
    bot.run_steps(*_until_place(bot), bot.press(S("other")), bot.press(S("back")))
    assert bot.last_text() == bot.t.t("search.swiss_airport_prompt", "en")

    bot.run_steps(bot.press(S("ap.GVA")))  # the place step again: quick choice is back
    assert any(d == "search:qc.LON" for _, d in bot.last_buttons())

    bot.run_steps(bot.press(S("cancel")))
    assert bot.draft() is None


# --- the summary and the other values ----------------------------------------------------


def _until_summary(bot: SearchBot, lang: str = "en") -> list[Any]:
    return [
        *_until_place(bot, lang),
        bot.press(S("qc.LON")),
        bot.press(S("return")),
        bot.press(S("m.202701")),
        bot.press(S("d.20270115")),
        bot.press(S("d.20270122")),
    ]


def test_change_destination_from_the_summary_with_the_quick_choice(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot), bot.press(S("ed.pl")))
    labels = [label for label, _ in bot.last_buttons()]
    assert "✓ London (LON)" in labels  # the current choice is marked
    assert bot.last_buttons()[-3] == ("Keep: London (LON)", "search:keep")

    bot.run_steps(bot.press(S("qc.MIL")))

    text = bot.last_text()
    assert "Zurich Airport (ZRH) → Milan (MIL)" in text
    assert "15.01.2027" in text and "22.01.2027" in text  # dates kept
    draft = _draft(bot)
    assert (draft.from_switzerland, draft.round_trip) == (True, True)


def test_keep_after_other_place_leaves_no_typing_mode(bot: SearchBot) -> None:
    """Regression: Keep on the place step resets the typing mode of "Other city or
    airport"; the place and every other value stay as they were."""
    bot.run_steps(*_until_summary(bot))
    summary = bot.last_text()
    before = _draft(bot)
    values = (
        before.from_switzerland,
        before.swiss_airport,
        before.other_place,
        before.round_trip,
        before.departure,
        before.return_date,
    )

    bot.run_steps(bot.press(S("ed.pl")), bot.press(S("other")))
    assert _draft(bot).typing_place is True
    bot.run_steps(bot.press(S("keep")))  # "Keep: London (LON)"

    assert bot.last_text() == summary
    draft = _draft(bot)
    assert draft.typing_place is False
    assert draft.other_place == PlaceOption("LON", "London")
    assert (
        draft.from_switzerland,
        draft.swiss_airport,
        draft.other_place,
        draft.round_trip,
        draft.departure,
        draft.return_date,
    ) == values


def test_back_from_the_change_returns_to_the_same_summary(bot: SearchBot) -> None:
    bot.run_steps(*_until_summary(bot))
    summary = bot.last_text()
    bot.run_steps(bot.press(S("ed.pl")), bot.press(S("other")), bot.press(S("back")))
    assert bot.last_text() == summary


# --- outdated and repeated presses --------------------------------------------------------


def test_old_quick_choice_buttons_are_outdated(bot: SearchBot) -> None:
    bot.run_steps(*_until_place(bot))
    old_lon = bot.current_data("search:qc.LON")
    bot.run_steps(bot.press(S("other")))  # a new keyboard
    before = (_draft(bot).other_place, len(bot.all_texts()))

    bot.run_steps(bot.press(old_lon))

    assert (_draft(bot).other_place, len(bot.all_texts())) == before
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")


def test_second_press_of_a_city_does_not_choose_again(
    bot: SearchBot, adapter: RecordingAdapter
) -> None:
    bot.run_steps(*_until_place(bot))
    paris = bot.current_data("search:qc.PAR")
    adapter.calls.clear()

    bot.run_steps(bot.press(paris), bot.press(paris))

    assert adapter.calls.count(("get", "PAR")) == 1
    assert bot.last_text() == bot.t.t("search.trip_type_prompt", "en")
    assert bot.telegram.answers()[-1] == bot.t.t("errors.unknown_action", "en")


@pytest.mark.parametrize("code", ["MOW", "BUE", "CDG", "XXX"])
def test_a_code_off_the_list_is_refused_even_with_the_current_version(
    bot: SearchBot, adapter: RecordingAdapter, code: str
) -> None:
    bot.run_steps(*_until_place(bot))
    adapter.calls.clear()
    sent = len(bot.telegram.sent_texts())

    bot.run_steps(bot.press(bot.forged(f"search:qc.{code}")))

    assert ("get", code) not in adapter.calls
    assert _draft(bot).other_place is None
    assert bot.last_text().startswith(bot.t.t("errors.unknown_place", "en"))
    assert len(bot.telegram.sent_texts()) == sent


def test_callbacks_fit_telegram(bot: SearchBot) -> None:
    bot.run_steps(*_until_place(bot, "ru"))
    raw = [data for _, data in bot.last_raw_buttons()]
    assert all(isinstance(d, str) and re.search(r"-[0-9a-f]{8}$", d) for d in raw)
    assert max(len(d.encode()) for d in raw if d) <= callbacks.MAX_CALLBACK_DATA_BYTES


# --- every language -----------------------------------------------------------------------


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_quick_choice_in_every_language(
    bot: SearchBot, service: PlacesService, language: str
) -> None:
    t = bot.t
    bot.run_steps(*_until_place(bot, language))

    assert bot.last_text().endswith(t.t("search.quick_choice", language))
    labels = [label for label, _ in bot.last_buttons()]
    assert labels[:8] == [service.get(c, language).display_name for c in CODES]
    assert labels[8] == t.t("search.other_place", language)

    bot.run_steps(bot.press(S("qc.SAO")))
    texts = [*bot.all_texts(), *labels]
    assert not [x for x in texts if COMMAND.search(x)]


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_labels_are_neutral_and_contain_no_city_names(language: str) -> None:
    messages = load_catalog()[language]
    for key in ("search.quick_choice", "search.other_place"):
        assert not POPULAR.search(messages[key])  # no popularity data, no such claim
        assert not COMMAND.search(messages[key])
    # City names come from the places service only, never from the bot's locales.
    assert not any("London" in v or "Лондон" in v for v in messages.values())
