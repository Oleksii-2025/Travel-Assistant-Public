"""The Mini App button in the main menu.

* Two conditions: the app is declared ready in code (``services.MINIAPP_READY``, on)
  and ``MINIAPP_URL`` is valid. Either one missing: no button anywhere and the
  chat's menu button is left alone. The tests of the mechanism set readiness explicitly.
* ``MINIAPP_URL`` unset or empty -> the bot starts, no Mini App button anywhere.
* invalid ``MINIAPP_URL`` -> configuration error at start-up,
  the value is never echoed.
* valid https URL -> a ``web_app`` button (``WebAppInfo``) in every main menu, with
  the localized label; never in other keyboards.
* Telegram rejects the message with the button -> sent once more without it; only
  the exception class is logged.

Bot API calls are mocked (see ``tests.test_bot_menu.make_bot``) — no network.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TimedOut
from telegram.ext import Application, ExtBot, Updater

from app.bot import __main__ as bot_main
from app.bot import keyboards
from app.bot import services as services_module
from app.bot.application import build_application, run_polling, set_menu_button
from app.bot.handlers import menu
from app.bot.services import SERVICES_KEY, BotServices
from app.core.config import load_settings
from app.modules.i18n import SUPPORTED_LANGUAGES, Translator, load_catalog
from tests.fakes import FAKE_SECRETS
from tests.test_bot_menu import TOKEN, USER_ID, Bot, make_bot
from tests.test_users import TELEGRAM_OVER_PROFILE

URL = "https://app.example.test/miniapp"
REJECTED = BadRequest(f"Inline keyboard button web app url '{URL}' is invalid")


@pytest.fixture
def bot() -> Iterator[Bot]:
    """URL set and the app declared ready: exercises the button mechanism."""
    with make_bot(miniapp_url=URL, miniapp_ready=True) as built:
        yield built


@pytest.fixture
def bot_not_ready() -> Iterator[Bot]:
    """URL set, but the app not declared ready."""
    with make_bot(miniapp_url=URL) as built:
        yield built


@pytest.fixture
def bot_without_url() -> Iterator[Bot]:
    with make_bot() as built:
        yield built


@pytest.fixture
def translator() -> Translator:
    return Translator(load_catalog(), strict=True)


def _all_buttons(markup: object) -> list[InlineKeyboardButton]:
    assert isinstance(markup, InlineKeyboardMarkup)
    return [button for row in markup.inline_keyboard for button in row]


def _web_app_urls(markup: object) -> list[str]:
    return [b.web_app.url for b in _all_buttons(markup) if b.web_app is not None]


def _markups(mock: AsyncMock) -> list[object]:
    return [c.kwargs["reply_markup"] for c in mock.await_args_list]


# --- keyboard ----------------------------------------------------------------------------


@pytest.mark.parametrize("url", [None, ""])
def test_main_menu_without_url_has_no_miniapp_button(
    translator: Translator, url: str | None
) -> None:
    markup = keyboards.main_menu_keyboard(translator, "en", url)

    assert _web_app_urls(markup) == []
    assert [b.callback_data for b in _all_buttons(markup)] == ["menu:settings", "menu:help"]


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_main_menu_with_url_has_localized_web_app_button(
    translator: Translator, language: str
) -> None:
    markup = keyboards.main_menu_keyboard(translator, language, URL)

    miniapp_row, settings_row, help_row = markup.inline_keyboard  # the app comes first
    [button] = miniapp_row
    assert button.text == translator.t("menu.open_miniapp", language)
    assert button.web_app is not None
    assert button.web_app.url == URL
    # A Web App button, not a plain link (a link would not pass initData to the app)
    # and not a callback button.
    assert button.url is None
    assert button.callback_data is None
    assert [b.callback_data for b in (*settings_row, *help_row)] == ["menu:settings", "menu:help"]


def test_miniapp_labels_differ_per_language(translator: Translator) -> None:
    labels = {translator.t("menu.open_miniapp", lang) for lang in SUPPORTED_LANGUAGES}
    assert len(labels) == len(SUPPORTED_LANGUAGES)


def test_miniapp_button_serializes_as_web_app(translator: Translator) -> None:
    markup = keyboards.main_menu_keyboard(translator, "fr", URL).to_dict()
    assert markup["inline_keyboard"][0] == [
        {"text": translator.t("menu.open_miniapp", "fr"), "web_app": {"url": URL}}
    ]


def test_without_web_app_removes_only_web_app_buttons(translator: Translator) -> None:
    with_button = keyboards.main_menu_keyboard(translator, "de", URL)
    without = keyboards.main_menu_keyboard(translator, "de")

    stripped = keyboards.without_web_app(with_button)

    assert stripped == without  # same rows, labels and callback data; no empty row


@pytest.mark.parametrize("language", ["en", "ru"])
def test_without_web_app_is_none_for_keyboards_without_it(
    translator: Translator, language: str
) -> None:
    for markup in (
        keyboards.main_menu_keyboard(translator, language),
        keyboards.settings_keyboard(translator, language),
        keyboards.back_to_menu_keyboard(translator, language),
        keyboards.language_keyboard(translator, language),
    ):
        assert keyboards.without_web_app(markup) is None


# --- handlers ----------------------------------------------------------------------------


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_start_is_one_greeting_with_one_button_for_everybody(bot: Bot, language: str) -> None:
    """A new user, the same user again and once more — no question, no second
    message, one button that opens the app."""
    for _ in range(3):
        bot.run(bot.message("/start", language_code=language))

    keys = ("welcome.greeting", "welcome.intro_app")
    greeting = "\n\n".join(bot.t.t(key, language) for key in keys)
    assert bot.telegram.sent_texts() == [greeting] * 3
    label = bot.t.t("menu.open_miniapp", language)
    assert "Travel Assistant" in label
    for markup in _markups(bot.telegram.send_message):
        [button] = _all_buttons(markup)
        assert button.text == label
        assert button.web_app is not None and button.web_app.url == URL


@pytest.mark.parametrize(("telegram", "stored", "expected"), TELEGRAM_OVER_PROFILE)
def test_start_is_in_telegrams_language_without_a_choice(
    bot: Bot, telegram: str | None, stored: str, expected: str
) -> None:
    bot.users.get_or_create(USER_ID, stored)
    bot.run(bot.message("/start", language_code=telegram))

    [text] = bot.telegram.sent_texts()
    keys = ("welcome.greeting", "welcome.intro_app")
    assert text == "\n\n".join(bot.t.t(key, expected) for key in keys)
    [button] = _all_buttons(_markups(bot.telegram.send_message)[-1])
    assert button.text == bot.t.t("menu.open_miniapp", expected)


# --- the chat's menu button --------------------------------------------------


def _set_menu_button(bot: Bot, monkeypatch: pytest.MonkeyPatch, **result: object) -> AsyncMock:
    call = AsyncMock(**result)
    monkeypatch.setattr(type(bot.application.bot), "set_chat_menu_button", call)
    asyncio.run(set_menu_button(bot.application))
    return call


def test_the_menu_button_gets_the_address_of_the_settings(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = _set_menu_button(bot, monkeypatch)

    call.assert_awaited_once()
    assert call.await_args is not None
    assert set(call.await_args.kwargs) == {"menu_button"}  # all chats, no user named
    assert call.await_args.kwargs["menu_button"].to_dict() == {
        "type": "web_app",
        "text": "Travel Assistant",
        "web_app": {"url": URL},
    }


def test_the_menu_button_is_left_alone_until_the_app_is_ready(
    bot_not_ready: Bot, bot_without_url: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bot in (bot_not_ready, bot_without_url):
        _set_menu_button(bot, monkeypatch).assert_not_awaited()


def test_a_refused_menu_button_does_not_stop_the_bot(
    bot: Bot, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for error in (BadRequest(f"wrong url {URL}"), TimedOut()):
        _set_menu_button(bot, monkeypatch, side_effect=error)
    assert "Menu button not set (BadRequest)" in caplog.text
    assert "Menu button not set (TimedOut)" in caplog.text
    assert URL not in caplog.text


def test_main_menu_everywhere_has_miniapp_button(bot: Bot) -> None:
    bot.run(
        bot.message("/start", language_code="de"),
        bot.press("lang:it"),  # language changed -> main menu (edited)
        bot.message("/start", language_code="it"),  # the greeting with the same button
        bot.press("menu:main"),
        bot.message("/doesnotexist"),
        bot.message("free text"),
    )

    sent = _markups(bot.telegram.send_message)
    edited = _markups(bot.telegram.edit_message_text)
    assert [_web_app_urls(m) for m in sent[1:]] == [[URL], [URL], [URL]]
    assert [_web_app_urls(m) for m in edited] == [[URL], [URL]]
    label = bot.t.t("menu.open_miniapp", "it")
    assert all(
        label in [b.text for b in _all_buttons(m) if b.web_app] for m in [*sent[1:], *edited]
    )


def test_other_screens_have_no_miniapp_button(bot: Bot) -> None:
    bot.run(
        bot.message("/start", language_code="en"),
        bot.message("/help"),
        bot.message("/settings"),
        bot.press("menu:help"),
        bot.press("menu:settings"),
        bot.press("menu:language"),
    )

    markups = _markups(bot.telegram.send_message)[1:] + _markups(bot.telegram.edit_message_text)
    assert len(markups) == 5
    assert all(_web_app_urls(m) == [] for m in markups)


def test_without_url_main_menu_has_no_miniapp_button(bot_without_url: Bot) -> None:
    bot = bot_without_url
    bot.run(bot.message("/start"), bot.message("/start"), bot.press("menu:main"))

    markups = _markups(bot.telegram.send_message) + _markups(bot.telegram.edit_message_text)
    assert len(markups) == 3
    assert all(_web_app_urls(m) == [] for m in markups)


# --- readiness: the URL alone is not enough ------------------------------------------------


def test_the_flag_belongs_to_the_bot_alone() -> None:
    """The API (sign-in, sessions, guests, CSP) never reads it, so it can relax nothing."""
    root = Path(services_module.__file__).parents[1]
    users = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        if re.search(r"MINIAPP_READY|miniapp_ready", path.read_text(encoding="utf-8"))
    }
    assert users == {"bot/services.py"}


def test_services_give_no_url_until_the_app_is_ready(translator: Translator) -> None:
    settings = load_settings(_env_file=None, app_env="test", miniapp_url=URL, **FAKE_SECRETS)
    users = AsyncMock()

    not_ready = BotServices(
        settings=settings, users=users, translator=translator, miniapp_ready=False
    )
    ready = BotServices(settings=settings, users=users, translator=translator)
    no_url = BotServices(
        settings=load_settings(_env_file=None, app_env="test", **FAKE_SECRETS),
        users=users,
        translator=translator,
    )

    assert ready.miniapp_ready is True  # the default follows MINIAPP_READY
    assert not_ready.miniapp_url is None
    assert ready.miniapp_url == URL
    assert no_url.miniapp_url is None


def test_url_set_but_app_not_ready_shows_no_button_anywhere(bot_not_ready: Bot) -> None:
    bot = bot_not_ready
    bot.run(
        bot.message("/start", language_code="de"),
        bot.press("lang:it"),
        bot.message("/start"),
        bot.press("menu:main"),
        bot.message("/doesnotexist"),
        bot.message("free text"),
        bot.message("/help"),
        bot.press("menu:settings"),
    )

    markups = _markups(bot.telegram.send_message) + _markups(bot.telegram.edit_message_text)
    assert len(markups) == 8
    assert all(_web_app_urls(m) == [] for m in markups)
    label = bot.t.t("menu.open_miniapp", "it")
    assert all(label not in [b.text for b in _all_buttons(m)] for m in markups)


# --- Telegram rejects the button -----------------------------------------------------------


def test_rejected_button_is_resent_without_it(bot: Bot, caplog: pytest.LogCaptureFixture) -> None:
    bot.run(bot.message("/start", language_code="fr"))  # user exists
    bot.telegram.send_message.reset_mock()
    bot.telegram.send_message.side_effect = [REJECTED, None]

    with caplog.at_level(logging.DEBUG):
        bot.run(bot.message("/start"))

    first, second = bot.telegram.send_message.await_args_list
    assert first.kwargs["text"] == second.kwargs["text"]  # same message, no error text
    assert _web_app_urls(first.kwargs["reply_markup"]) == [URL]
    assert _web_app_urls(second.kwargs["reply_markup"]) == []
    assert _all_buttons(second.kwargs["reply_markup"]) == []  # any message shows the menu
    assert "Mini App button rejected by Telegram (BadRequest)" in caplog.text
    assert URL not in caplog.text
    assert "app.example.test" not in caplog.text


def test_rejected_button_on_edit_is_resent_without_it(bot: Bot) -> None:
    bot.run(bot.message("/start", language_code="en"))
    bot.telegram.edit_message_text.side_effect = [REJECTED, None]

    bot.run(bot.press("menu:main"))

    markups = _markups(bot.telegram.edit_message_text)
    assert [_web_app_urls(m) for m in markups] == [[URL], []]
    assert len(bot.telegram.send_message.await_args_list) == 1  # no error reply


def test_not_modified_is_not_retried_without_button(bot: Bot) -> None:
    bot.run(bot.message("/start", language_code="en"))
    bot.telegram.edit_message_text.side_effect = BadRequest("Message is not modified")

    bot.run(bot.press("menu:main"))

    # One edit only: a retry would strip the button from an unchanged menu.
    assert bot.telegram.edit_message_text.await_count == 1
    assert len(bot.telegram.send_message.await_args_list) == 1  # no error reply


def test_rejected_edit_whose_fallback_is_already_shown_is_harmless(bot: Bot) -> None:
    # The message already shows the menu without the button (an earlier fallback):
    # the retry is "not modified", which is not an error.
    bot.run(bot.message("/start", language_code="en"))
    bot.telegram.edit_message_text.side_effect = [
        REJECTED,
        BadRequest("Message is not modified"),
    ]

    bot.run(bot.press("menu:main"))

    assert bot.telegram.edit_message_text.await_count == 2
    assert len(bot.telegram.send_message.await_args_list) == 1  # no error reply


def test_second_rejection_goes_to_error_handler(bot: Bot, caplog: pytest.LogCaptureFixture) -> None:
    bot.run(bot.message("/start", language_code="it"))
    bot.telegram.send_message.reset_mock()
    bot.telegram.send_message.side_effect = [REJECTED, REJECTED, None]

    # The error handler answers in Telegram's language_code, without the database.
    with caplog.at_level(logging.DEBUG):
        bot.run(bot.message("/start", language_code="it"))

    texts = [c.kwargs["text"] for c in bot.telegram.send_message.await_args_list]
    assert len(texts) == 3  # with button, without button, then the generic error
    assert texts[2] == bot.t.t("errors.generic", "it")
    # The button was not the cause: no misleading "sent without it" record.
    assert "Mini App button rejected" not in caplog.text
    assert URL not in caplog.text


def test_without_url_bad_request_is_not_retried(bot_without_url: Bot) -> None:
    bot = bot_without_url
    bot.run(bot.message("/start", language_code="en"))
    bot.telegram.send_message.reset_mock()
    bot.telegram.send_message.side_effect = [BadRequest("Something else"), None]

    bot.run(bot.message("/start", language_code="en"))

    texts = [c.kwargs["text"] for c in bot.telegram.send_message.await_args_list]
    assert texts[1] == bot.t.t("errors.generic", "en")  # existing behavior unchanged


# --- start-up: MINIAPP_URL from the environment --------------------------------------------


@pytest.fixture
def configured_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("DATABASE_URL", FAKE_SECRETS["database_url"])


def _run_main() -> tuple[int, BotServices | None]:
    started: list[BotServices] = []

    async def run_bot(application: object) -> None:
        started.append(application.bot_data[SERVICES_KEY])  # type: ignore[attr-defined]

    with patch.object(bot_main, "run_bot", run_bot), patch.object(bot_main.Database, "dispose"):
        code = bot_main.main()
    return code, (started[0] if started else None)


@pytest.mark.usefixtures("configured_env")
@pytest.mark.parametrize(("env_value", "expected"), [(None, None), ("", None), (URL, URL)])
def test_bot_starts_with_unset_empty_or_valid_url(
    monkeypatch: pytest.MonkeyPatch, env_value: str | None, expected: str | None
) -> None:
    if env_value is not None:
        monkeypatch.setenv("MINIAPP_URL", env_value)

    code, services = _run_main()

    assert code == bot_main.EXIT_OK
    assert services is not None
    assert services.settings.miniapp_url == expected
    # The real start-up: the app is declared ready, so the address alone decides.
    assert services.miniapp_ready is True
    assert services.miniapp_url == expected
    assert menu.miniapp_button_shown(services) is (expected is not None)


@pytest.mark.usefixtures("configured_env")
@pytest.mark.parametrize("url", [None, "", URL])
def test_the_real_start_up_sets_the_menu_button_only_with_an_address(
    monkeypatch: pytest.MonkeyPatch, url: str | None
) -> None:
    """The order of ``run_polling``: the menu button first, then the updates."""
    if url is not None:
        monkeypatch.setenv("MINIAPP_URL", url)
    _, services = _run_main()
    assert services is not None
    application = build_application(services)
    order: list[str] = []
    calls = {
        (Application, "initialize"): None,
        (Application, "start"): None,
        (Application, "stop"): None,
        (Application, "shutdown"): None,
        (Updater, "start_polling"): "polling",
        (Updater, "stop"): None,
        (ExtBot, "set_chat_menu_button"): "menu button",
    }
    with ExitStack() as stack:
        for (owner, name), label in calls.items():

            async def call(*args: object, _label: str | None = label, **kwargs: object) -> None:
                if _label is not None:
                    order.append(_label)

            stack.enter_context(patch.object(owner, name, call))
        stop = asyncio.Event()
        stop.set()
        asyncio.run(run_polling(application, stop))

    assert order == (["menu button", "polling"] if url else ["polling"])


@pytest.mark.usefixtures("configured_env")
@pytest.mark.parametrize(
    "url",
    [
        "http://app.example.test/miniapp",
        "https://app.example.test/miniapp?token=fake-0011",
        "https://user:fake-pw-0012@app.example.test/",
    ],
)
def test_invalid_url_stops_bot_at_start_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], url: str
) -> None:
    monkeypatch.setenv("MINIAPP_URL", url)

    code, services = _run_main()

    assert code == bot_main.EXIT_CONFIG
    assert services is None  # never got as far as building the bot
    err = capsys.readouterr().err
    assert "MINIAPP_URL" in err
    for fragment in ("app.example.test", "fake-0011", "fake-pw-0012", TOKEN):
        assert fragment not in err


def test_user_id_is_never_part_of_the_miniapp_url(bot: Bot) -> None:
    """The bot passes the configured URL as is: identity reaches the app only through
    Telegram's signed initData, never through the URL."""
    bot.run(bot.message("/start"), bot.message("/start"))

    [url] = _web_app_urls(_markups(bot.telegram.send_message)[1])
    assert url == URL
    assert str(USER_ID) not in url
