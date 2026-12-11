"""The bot with the Mini App switched on, end to end (tests only). Help names the app
exactly when the menu shows the button (function level, every combination), the Mini App
part of Privacy does not depend on the button, Help through the bot. Bot API calls are
mocked (no network); users live in the in-memory database of the user tests; places come
from ``FakePlaces``.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from telegram import InlineKeyboardMarkup

from app.bot import services as services_module
from app.bot.handlers import search as search_module
from app.modules.i18n import SUPPORTED_LANGUAGES
from tests.test_bot_menu import expected_help, expected_privacy
from tests.test_bot_search import (
    MINIAPP_URL,
    NOON_DEC_1,
    FakePlaces,
    S,
    SearchBot,
    _last_call,
    make_search_bot,
)

# A row of the main menu: (label, callback data, Web App URL) for each button.
Row = list[tuple[str, str | None, str | None]]


def _rows(markup: object) -> list[Row]:
    assert isinstance(markup, InlineKeyboardMarkup)
    return [
        [(b.text, b.callback_data, b.web_app.url if b.web_app else None) for b in row]
        for row in markup.inline_keyboard
    ]


def _last_rows(bot: SearchBot) -> list[Row]:
    return _rows(_last_call(bot.telegram).kwargs.get("reply_markup"))


def _web_app_urls(rows: list[Row]) -> list[str]:
    return [url for row in rows for _, _, url in row if url is not None]


def _expected_menu(bot: SearchBot, language: str, *, app: bool) -> list[Row]:
    """The main menu with places configured:"""
    t = bot.t
    rows: list[Row] = [
        [(t.t("menu.search", language), "search:start", None)],
        [(t.t("menu.settings", language), "menu:settings", None)],
    ]
    if app:
        rows.append([(t.t("menu.open_miniapp", language), None, MINIAPP_URL)])
    rows.append([(t.t("menu.help", language), "menu:help", None)])
    return rows


@pytest.fixture(autouse=True)
def zurich_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dialog's clock, as in ``test_bot_search.py``: 2026-12-01 noon in Zurich."""
    monkeypatch.setattr(search_module, "utc_now", lambda: NOON_DEC_1)


@pytest.fixture
def places() -> FakePlaces:
    return FakePlaces()


@pytest.fixture
def enabled(places: FakePlaces) -> Iterator[SearchBot]:
    """Places configured, ``MINIAPP_URL`` set and the app declared ready in the test."""
    with make_search_bot(places, miniapp_url=MINIAPP_URL, miniapp_ready=True) as built:
        yield built


def _open_menu(bot: SearchBot, language: str) -> list[Row]:
    """A new user: ``/start`` -> language picker -> the language -> the main menu."""
    bot.run_steps(bot.message("/start", language_code=language), bot.press(f"lang:{language}"))
    # "The language is now: …" above the menu title.
    assert bot.last_text().endswith(bot.t.t("menu.title", language))
    return _last_rows(bot)


def test_the_constant_stays_off() -> None:
    assert services_module.MINIAPP_READY is False


# --- 1. search and Mini App in one menu ------------------------------------------------------


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_the_menu_offers_search_and_the_app_together(enabled: SearchBot, language: str) -> None:
    rows = _open_menu(enabled, language)

    assert rows == _expected_menu(enabled, language, app=True)
    assert _web_app_urls(rows) == [MINIAPP_URL]  # exactly one Mini App button


def _until_summary_from_the_menu(bot: SearchBot) -> list[dict[str, object]]:
    return [
        bot.press(S("start")),
        bot.press(S("from")),
        bot.press(S("ap.GVA")),
        bot.message("London Heathrow"),
        bot.press(S("oneway")),
        bot.message("15.01.2027"),
    ]


@pytest.mark.parametrize(
    ("leave", "notice"),
    [
        ("button", "search.results_unavailable"),
        ("cancel_button", "search.cancelled"),
        ("cancel_command", "search.cancelled"),
    ],
)
def test_the_menu_after_the_search_keeps_the_app_button(
    enabled: SearchBot, leave: str, notice: str
) -> None:
    menu = _open_menu(enabled, "en")
    enabled.run_steps(*_until_summary_from_the_menu(enabled))
    assert _web_app_urls(_last_rows(enabled)) == []

    enabled.run_steps(
        {
            "button": enabled.press(S("confirm")),
            "cancel_button": enabled.press(S("cancel")),
            "cancel_command": enabled.message("/cancel"),
        }[leave]
    )

    assert enabled.last_text().startswith(enabled.t.t(notice, "en"))
    assert _last_rows(enabled) == menu
    assert enabled.draft() is None
    assert not enabled.conversation.timeout_jobs


def test_the_buttons_of_the_menu_after_the_search_still_work(enabled: SearchBot) -> None:
    menu = _open_menu(enabled, "en")
    enabled.run_steps(*_until_summary_from_the_menu(enabled), enabled.press(S("confirm")))

    enabled.run_steps(enabled.press(S("start")))
    assert enabled.last_text() == enabled.t.t("search.direction_prompt", "en")
    assert _web_app_urls(_last_rows(enabled)) == []

    enabled.run_steps(
        enabled.press(S("cancel")), enabled.press("menu:help"), enabled.press("menu:main")
    )
    assert _last_rows(enabled) == menu
    assert enabled.telegram.edited_texts()[-2] == expected_help(
        enabled.t, "en", search=True, miniapp=True
    )


# --- 2. menu, Help and Privacy agree in the enabled state -------------------------------------


def _observe(bot: SearchBot, language: str) -> dict[str, object]:
    """Menu, Help (button, command) and Privacy (button, command) of one session."""
    seen: dict[str, object] = {"menu": _open_menu(bot, language)}
    bot.run_steps(bot.press("menu:help"))
    seen["help_button"] = bot.telegram.edited_texts()[-1]
    seen["help_keyboard"] = _last_rows(bot)
    bot.run_steps(bot.message("/help"))
    seen["help_command"] = bot.telegram.sent_texts()[-1]
    bot.run_steps(bot.press("menu:settings"), bot.press("menu:privacy"))
    seen["privacy_button"] = [bot.telegram.edited_texts()[-1], bot.telegram.sent_texts()[-1]]
    seen["privacy_keyboard"] = _last_rows(bot)
    bot.run_steps(bot.message("/privacy"))
    seen["privacy_command"] = bot.telegram.sent_texts()[-2:]
    return seen


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_menu_help_and_privacy_agree_when_the_app_is_on(places: FakePlaces, language: str) -> None:
    with make_search_bot(places, miniapp_url=MINIAPP_URL, miniapp_ready=True) as bot:
        on = _observe(bot, language)
        t = bot.t
    with make_search_bot(places, miniapp_url=MINIAPP_URL) as bot:
        off = _observe(bot, language)

    label = t.t("menu.open_miniapp", language)
    assert _web_app_urls(on["menu"]) == [MINIAPP_URL]  # type: ignore[arg-type]
    assert _web_app_urls(off["menu"]) == []  # type: ignore[arg-type]
    assert [r for r in on["menu"] if not _web_app_urls([r])] == off["menu"]  # type: ignore[attr-defined]

    # Help: the same text through the button and the command; it names the app exactly
    # when the menu shows the button, with that button's label.
    assert (
        on["help_button"]
        == on["help_command"]
        == expected_help(t, language, search=True, miniapp=True)
    )
    assert off["help_button"] == off["help_command"] == expected_help(t, language, search=True)
    assert label in str(on["help_button"]) and label not in str(off["help_button"])
    # Help and Privacy screens never carry the Mini App button themselves.
    for state in (on, off):
        assert _web_app_urls(state["help_keyboard"]) == []  # type: ignore[arg-type]
        assert state["privacy_keyboard"] == [[(t.t("menu.back", language), "menu:main", None)]]

    # Privacy: the Mini App part is there in both states and is identical (the app can be
    # opened without the menu button); OJP is not mentioned (TRAINS_ENABLED off).
    privacy = expected_privacy(t, language)
    for state in (on, off):
        assert state["privacy_button"] == privacy
        assert state["privacy_command"] == privacy
    assert t.t("privacy.trains", language) not in privacy[1]
