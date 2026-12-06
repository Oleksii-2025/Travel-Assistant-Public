"""The Mini App button in the main menu. Telegram rejects the message with the button ->
sent once more without it; only the exception class is logged. Bot API calls are mocked (see
``tests.test_bot_menu.make_bot``) — no network.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from app.bot import __main__ as bot_main
from app.bot import keyboards
from app.bot import services as services_module
from app.bot.services import SERVICES_KEY, BotServices
from app.core.config import load_settings
from app.modules.i18n import SUPPORTED_LANGUAGES, Translator, load_catalog
from tests.fakes import FAKE_SECRETS
from tests.test_bot_menu import TOKEN, USER_ID, Bot, make_bot

URL = "https://app.example.test/miniapp"
REJECTED = BadRequest(f"Inline keyboard button web app url '{URL}' is invalid")


@pytest.fixture
def bot() -> Iterator[Bot]:
    """URL set and the app declared ready: exercises the button mechanism."""
    with make_bot(miniapp_url=URL, miniapp_ready=True) as built:
        yield built


@pytest.fixture
def bot_not_ready() -> Iterator[Bot]:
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

    settings_row, miniapp_row, help_row = markup.inline_keyboard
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
    assert markup["inline_keyboard"][1] == [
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


def test_new_user_gets_language_picker_without_miniapp(bot: Bot) -> None:
    bot.run(bot.message("/start", language_code="de"))

    [markup] = _markups(bot.telegram.send_message)
    assert _web_app_urls(markup) == []


def test_main_menu_everywhere_has_miniapp_button(bot: Bot) -> None:
    bot.run(
        bot.message("/start", language_code="de"),
        bot.press("lang:it"),  # language changed -> main menu (edited)
        bot.message("/start"),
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


def test_miniapp_is_not_declared_ready_in_the_current_project() -> None:
    assert services_module.MINIAPP_READY is False


def test_services_give_no_url_until_the_app_is_ready(translator: Translator) -> None:
    settings = load_settings(_env_file=None, app_env="test", miniapp_url=URL, **FAKE_SECRETS)
    users = AsyncMock()

    not_ready = BotServices(settings=settings, users=users, translator=translator)
    ready = BotServices(settings=settings, users=users, translator=translator, miniapp_ready=True)
    no_url = BotServices(
        settings=load_settings(_env_file=None, app_env="test", **FAKE_SECRETS),
        users=users,
        translator=translator,
        miniapp_ready=True,
    )

    assert not_ready.miniapp_ready is False  # the default follows MINIAPP_READY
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
    assert [b.callback_data for b in _all_buttons(second.kwargs["reply_markup"])] == [
        "menu:settings",
        "menu:help",
    ]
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
    assert services.miniapp_ready is False
    assert services.miniapp_url is None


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
