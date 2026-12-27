"""/start, language choice, main menu, callbacks and fallbacks.

Updates go through the real ``Application.process_update`` (routing, private-chat
guard, error handler). Bot API calls are AsyncMocks — no network. Users are handled
by the real ``UsersService`` over the in-memory repository of the user tests.
"""

from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from telegram import InlineKeyboardMarkup, Update, User
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ConversationHandler,
    ExtBot,
    MessageHandler,
)

from app.bot import callbacks
from app.bot.application import build_application, quiet_library_loggers
from app.bot.handlers import COMMANDS, GUARD_GROUP, SEARCH_GROUP
from app.bot.services import BotServices
from app.core.config import load_settings
from app.core.logging import SecretMaskingFilter
from app.modules.i18n import SUPPORTED_LANGUAGES, Translator, load_catalog
from app.modules.users import UsersService
from tests.fakes import FAKE_SECRETS
from tests.test_users import Clock, FakeDatabase

TOKEN = FAKE_SECRETS["telegram_bot_token"]
USER_ID = 424_242_424
USER_NAME = "Private Person"
PRIVATE_TEXT = "my-private-message-31337"
BOT_USER = {"id": 1, "is_bot": True, "first_name": "Bot", "username": "test_bot"}


@dataclass
class Telegram:
    """Recorded Bot API calls."""

    send_message: AsyncMock
    edit_message_text: AsyncMock
    answer_callback_query: AsyncMock

    def sent_texts(self) -> list[str]:
        return [c.kwargs["text"] for c in self.send_message.await_args_list]

    def edited_texts(self) -> list[str]:
        return [c.kwargs["text"] for c in self.edit_message_text.await_args_list]

    def answers(self) -> list[str | None]:
        return [c.kwargs.get("text") for c in self.answer_callback_query.await_args_list]


@dataclass
class Bot:
    application: Application  # type: ignore[type-arg]
    telegram: Telegram
    db: FakeDatabase
    users: UsersService
    t: Translator
    _next_id: int = 100

    def run(self, *updates: dict[str, Any]) -> None:
        async def scenario() -> None:
            async with self.application:
                for data in updates:
                    update = Update.de_json(data, self.application.bot)
                    await self.application.process_update(update)

        asyncio.run(scenario())

    # --- update builders ---------------------------------------------------------------

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _from(self, language_code: str | None) -> dict[str, Any]:
        sender: dict[str, Any] = {"id": USER_ID, "is_bot": False, "first_name": USER_NAME}
        if language_code is not None:
            sender["language_code"] = language_code
        return sender

    def message(
        self, text: str, *, chat_type: str = "private", language_code: str | None = "fr"
    ) -> dict[str, Any]:
        chat_id = USER_ID if chat_type == "private" else -1_000_000_000_000 - USER_ID
        message: dict[str, Any] = {
            "message_id": self._id(),
            "date": 1_764_000_000,
            "chat": {"id": chat_id, "type": chat_type},
            "from": self._from(language_code),
            "text": text,
        }
        if text.startswith("/"):
            command = text.split()[0]
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(command)}]
        return {"update_id": self._id(), "message": message}

    def press(self, data: str, *, language_code: str | None = "fr") -> dict[str, Any]:
        return {
            "update_id": self._id(),
            "callback_query": {
                "id": str(self._id()),
                "from": self._from(language_code),
                "chat_instance": "chat-instance",
                "data": data,
                "message": {
                    "message_id": 7,
                    "date": 1_764_000_000,
                    "chat": {"id": USER_ID, "type": "private"},
                    "from": BOT_USER,
                    "text": "previous menu",
                },
            },
        }


@pytest.fixture
def bot() -> Iterator[Bot]:
    with make_bot() as built:
        yield built


@contextmanager
def make_bot(
    miniapp_url: str | None = None,
    *,
    miniapp_ready: bool = False,
    trains_enabled: bool = False,
    flights_enabled: bool = False,
) -> Iterator[Bot]:
    """Application with the real handlers, real UsersService and a mocked Bot API.

    ``miniapp_ready`` is off unless a test asks for it: the menus without the Mini App
    button, as in the project without ``MINIAPP_URL``. ``trains_enabled`` is
    ``TRAINS_ENABLED`` (off by default, as in the project): the privacy notice.
    """
    clock = Clock()
    db = FakeDatabase(clock)
    users = UsersService(db.unit_of_work, clock=clock)
    t = Translator(load_catalog(), strict=True)
    settings = load_settings(
        _env_file=None,
        app_env="test",
        miniapp_url=miniapp_url,
        trains_enabled=trains_enabled,
        flights_enabled=flights_enabled,
        **FAKE_SECRETS,
    )
    services = BotServices(
        settings=settings, users=users, translator=t, miniapp_ready=miniapp_ready
    )
    application = build_application(services)
    telegram = Telegram(AsyncMock(), AsyncMock(), AsyncMock())

    async def get_me(self: ExtBot, *args: object, **kwargs: object) -> User:  # type: ignore[type-arg]
        self._bot_user = User(**BOT_USER)
        return self._bot_user

    with ExitStack() as stack:
        stack.enter_context(patch.object(ExtBot, "get_me", get_me))
        for name in ("send_message", "edit_message_text", "answer_callback_query"):
            stack.enter_context(patch.object(ExtBot, name, getattr(telegram, name)))
        yield Bot(application, telegram, db, users, t)


def expected_help(
    t: Translator,
    language: str,
    *,
    search: bool = False,
    miniapp: bool = False,
    flights: bool = False,
    trains: bool = False,
) -> str:
    """The help text as the bot composes it (the search line only with the search button,
    the Mini App lines only with the Mini App button; what the app searches only
    while that search is on)."""
    lines = [t.t("help.text_app" if miniapp else "help.text", language)]
    if search:
        lines.append(t.t("help.search", language))
    if miniapp:
        lines.append(t.t("help.miniapp", language))
        if flights:
            lines.append(t.t("help.app_flights", language))
        if trains:
            lines.append(t.t("help.app_trains", language))
    lines.append(t.t("help.buttons", language))
    return "\n".join(lines)


def expected_privacy(
    t: Translator,
    language: str,
    *,
    trains: bool = False,
    flights: bool = False,
    session_hours: int = 12,
) -> list[str]:
    """The privacy messages: the bot, then the Mini App (+ OJP when on), then the
    flight search when on."""
    app = t.t("privacy.miniapp", language, session_hours=session_hours)
    if trains:
        app += "\n\n" + t.t("privacy.trains", language)
    texts = [t.t("privacy.text", language), app]
    return [*texts, t.t("privacy.flights", language)] if flights else texts


def _buttons(markup: object) -> list[tuple[str, str]]:
    assert isinstance(markup, InlineKeyboardMarkup)
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def _last_markup(mock: AsyncMock) -> object:
    return mock.await_args.kwargs["reply_markup"]


# --- registration ----------------------------------------------------------------------


def test_handlers_are_registered_in_order(bot: Bot) -> None:
    handlers = bot.application.handlers
    # Guard, then the search dialog (6.6, its own group), then the feature handlers.
    assert list(handlers) == [GUARD_GROUP, SEARCH_GROUP, 0]
    [search] = handlers[SEARCH_GROUP]
    assert isinstance(search, ConversationHandler)
    commands = [h for h in handlers[0] if isinstance(h, CommandHandler)]
    assert [sorted(h.commands)[0] for h in commands] == list(COMMANDS)
    kinds = [type(h) for h in handlers[0]]
    # Commands first, then the unknown-command catch-all, callbacks, then plain text.
    assert kinds == [
        *[CommandHandler] * len(COMMANDS),
        MessageHandler,
        CallbackQueryHandler,  # lang:
        CallbackQueryHandler,  # menu:
        CallbackQueryHandler,  # deletedata:
        CallbackQueryHandler,  # anything else
        MessageHandler,
    ]


# --- /start ----------------------------------------------------------------------------


def test_start_registers_new_user_with_telegram_language(bot: Bot) -> None:
    bot.run(bot.message("/start", language_code="de-CH"))

    profile = bot.users.get(USER_ID)
    assert profile is not None and profile.language == "de"
    [text] = bot.telegram.sent_texts()
    assert bot.t.t("welcome.greeting", "de") in text
    assert bot.t.t("welcome.intro", "de") in text
    assert bot.t.t("welcome.choose_language", "de") in text
    buttons = _buttons(_last_markup(bot.telegram.send_message))
    assert [data for _, data in buttons] == [f"lang:{code}" for code in SUPPORTED_LANGUAGES]
    assert ("✓ Deutsch", "lang:de") in buttons
    assert sum(label.startswith("✓") for label, _ in buttons) == 1


def test_start_for_unsupported_telegram_language_uses_default(bot: Bot) -> None:
    bot.run(bot.message("/start", language_code="pt-BR"))
    assert bot.users.get(USER_ID).language == "en"  # type: ignore[union-attr]


def test_start_again_shows_menu_without_duplicate(bot: Bot) -> None:
    bot.run(bot.message("/start", language_code="it"), bot.message("/start", language_code="ru"))

    assert len(bot.db.users) == 1
    assert bot.users.get(USER_ID).language == "ru"  # type: ignore[union-attr]
    second = bot.telegram.sent_texts()[1]
    assert bot.t.t("welcome.greeting", "ru") in second
    assert bot.t.t("menu.title", "ru") in second
    assert [d for _, d in _buttons(_last_markup(bot.telegram.send_message))] == [
        "menu:settings",
        "menu:help",
    ]


# --- language --------------------------------------------------------------------------


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_language_choice_is_saved_and_confirmed(bot: Bot, language: str) -> None:
    bot.run(bot.message("/start", language_code="en"), bot.press(f"lang:{language}"))

    assert bot.users.get(USER_ID).language == language  # type: ignore[union-attr]
    assert bot.telegram.answer_callback_query.await_count == 1
    [edited] = bot.telegram.edited_texts()
    name = bot.t.t(f"language.name.{language}", language)
    assert bot.t.t("language.changed", language, language_name=name) in edited
    assert bot.t.t("menu.title", language) in edited
    assert [d for _, d in _buttons(_last_markup(bot.telegram.edit_message_text))] == [
        "menu:settings",
        "menu:help",
    ]


def test_language_persists_for_later_messages(bot: Bot) -> None:
    bot.run(bot.message("/start", language_code="en"), bot.press("lang:ru"), bot.message("/help"))
    assert bot.telegram.sent_texts()[-1] == expected_help(bot.t, "ru")


def test_repeated_press_is_harmless(bot: Bot) -> None:
    bot.telegram.edit_message_text.side_effect = [
        None,
        BadRequest("Message is not modified: specified new message content is the same"),
    ]
    bot.run(bot.message("/start"), bot.press("lang:fr"), bot.press("lang:fr"))

    assert bot.users.get(USER_ID).language == "fr"  # type: ignore[union-attr]
    assert bot.telegram.answer_callback_query.await_count == 2
    # No generic error reply: only the /start greeting was sent as a new message.
    assert len(bot.telegram.sent_texts()) == 1


def test_expired_callback_is_harmless(bot: Bot) -> None:
    bot.telegram.answer_callback_query.side_effect = BadRequest(
        "Query is too old and response timeout expired or query id is invalid"
    )
    bot.run(bot.message("/start"), bot.press("lang:de"))

    assert bot.users.get(USER_ID).language == "de"  # type: ignore[union-attr]
    assert len(bot.telegram.edited_texts()) == 1
    assert len(bot.telegram.sent_texts()) == 1  # no error reply


def test_language_press_from_unknown_user_creates_no_record(bot: Bot) -> None:
    # 6.5: only /start registers (an old picker after /deletedata must not).
    bot.run(bot.press("lang:it", language_code="de"))
    assert bot.db.users == {}
    assert bot.telegram.answers() == [bot.t.t("errors.start_again", "de")]


# --- menu ------------------------------------------------------------------------------


def test_menu_settings_shows_current_language(bot: Bot) -> None:
    bot.run(bot.message("/start", language_code="de"), bot.press("menu:settings"))

    [edited] = bot.telegram.edited_texts()
    assert bot.t.t("settings.title", "de") in edited
    assert bot.t.t("settings.language", "de", language_name="Deutsch") in edited
    assert [d for _, d in _buttons(_last_markup(bot.telegram.edit_message_text))] == [
        "menu:language",
        "menu:privacy",
        "deletedata:ask",
        "menu:main",
    ]


def test_menu_language_opens_picker_with_current_mark(bot: Bot) -> None:
    bot.run(bot.message("/start", language_code="it"), bot.press("menu:language"))

    assert bot.telegram.edited_texts() == [bot.t.t("language.prompt", "it")]
    assert ("✓ Italiano", "lang:it") in _buttons(_last_markup(bot.telegram.edit_message_text))


def test_menu_help_and_back_to_main(bot: Bot) -> None:
    bot.run(
        bot.message("/start", language_code="en"), bot.press("menu:help"), bot.press("menu:main")
    )

    assert bot.telegram.edited_texts() == [expected_help(bot.t, "en"), bot.t.t("menu.title", "en")]
    assert bot.telegram.answer_callback_query.await_count == 2


def test_commands_help_and_settings(bot: Bot) -> None:
    bot.run(
        bot.message("/start", language_code="fr"), bot.message("/help"), bot.message("/settings")
    )

    texts = bot.telegram.sent_texts()
    assert texts[1] == expected_help(bot.t, "fr")
    assert bot.t.t("settings.title", "fr") in texts[2]


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_help_describes_buttons_not_commands(bot: Bot, language: str) -> None:
    bot.run(bot.message("/start", language_code=language), bot.message("/help"))

    text = bot.telegram.sent_texts()[-1]
    # Navigation is described by the real button labels, without slash commands.
    for key in ("menu.settings", "menu.help", "menu.back"):
        assert bot.t.t(key, language) in text
    assert "/" not in text
    # Without the places service there is no search button, so help does not offer it.
    assert bot.t.t("menu.search", language) not in text
    assert [d for _, d in _buttons(_last_markup(bot.telegram.send_message))] == ["menu:main"]


# --- unknown input ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    ["lang:es", "lang:FR", "lang:fr:x", "menu:search", "menu:", "xyz", "deletedata:yes", ""],
)
def test_unknown_callback_data_changes_nothing(bot: Bot, data: str) -> None:
    bot.run(bot.message("/start", language_code="de"), bot.press(data))

    assert bot.users.get(USER_ID).language == "de"  # type: ignore[union-attr]
    assert bot.telegram.edited_texts() == []
    assert bot.telegram.answers() == [bot.t.t("errors.unknown_action", "de")]


@pytest.mark.parametrize(
    ("language_code", "expected"), [("it-CH", "it"), ("pt-BR", "en"), (None, "en")]
)
def test_unknown_callback_from_unknown_user_creates_no_record(
    bot: Bot, language_code: str | None, expected: str
) -> None:
    bot.run(bot.press("menu:search", language_code=language_code))

    assert bot.users.get(USER_ID) is None
    assert len(bot.db.users) == 0
    assert bot.telegram.edited_texts() == []
    assert bot.telegram.sent_texts() == []
    assert bot.telegram.answers() == [bot.t.t("errors.unknown_action", expected)]


def test_unknown_callback_does_not_record_activity(bot: Bot) -> None:
    bot.run(bot.message("/start", language_code="de"))
    before = bot.users.get(USER_ID)
    assert before is not None
    bot.db.clock.now += timedelta(hours=2)  # past the touch throttle: a touch would write
    bot.run(bot.press("xyz"))

    assert bot.users.get(USER_ID) == before
    assert before.last_seen_at < bot.db.clock.now
    assert bot.telegram.answers() == [bot.t.t("errors.unknown_action", "de")]


def test_unknown_command_and_free_text(bot: Bot) -> None:
    bot.run(
        bot.message("/start", language_code="en"),
        bot.message("/doesnotexist"),
        bot.message(PRIVATE_TEXT),
    )

    texts = bot.telegram.sent_texts()
    assert texts[1] == bot.t.t("errors.unknown_command", "en")
    assert texts[2] == bot.t.t("menu.title", "en")
    # The unknown-command reply carries the main menu: the way on is a button.
    first_reply = bot.telegram.send_message.await_args_list[1].kwargs["reply_markup"]
    assert [d for _, d in _buttons(first_reply)] == ["menu:settings", "menu:help"]


@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
def test_group_chats_get_no_answer_and_no_record(bot: Bot, chat_type: str) -> None:
    bot.run(bot.message("/start", chat_type=chat_type), bot.message("hello", chat_type=chat_type))

    assert bot.db.users == {}
    bot.telegram.send_message.assert_not_awaited()


def test_callback_data_constants_are_valid() -> None:
    for value in callbacks.MENU_ITEMS:
        assert callbacks.decode(callbacks.encode(callbacks.MENU, value)) == ("menu", value)


# --- errors and privacy ----------------------------------------------------------------


def test_service_failure_gets_generic_reply(bot: Bot) -> None:
    with patch.object(UsersService, "get_or_create", side_effect=RuntimeError("db down")):
        bot.run(bot.message("/start", language_code="it"))

    assert bot.telegram.sent_texts() == [bot.t.t("errors.generic", "it")]
    # A way back to the menu without typing a command.
    assert _buttons(_last_markup(bot.telegram.send_message)) == [
        (bot.t.t("menu.back", "it"), "menu:main")
    ]


def test_menu_button_after_an_error_leads_to_the_main_menu(bot: Bot) -> None:
    bot.run(bot.message("/start", language_code="en"))
    with patch.object(UsersService, "get", side_effect=RuntimeError("db down")):
        bot.run(bot.message("/settings", language_code="en"))
    assert bot.telegram.sent_texts()[-1] == bot.t.t("errors.generic", "en")

    bot.run(bot.press("menu:main", language_code="en"))  # the database works again

    assert bot.telegram.edited_texts() == [bot.t.t("menu.title", "en")]
    assert [d for _, d in _buttons(_last_markup(bot.telegram.edit_message_text))] == [
        "menu:settings",
        "menu:help",
    ]


def test_logs_never_contain_private_data(bot: Bot) -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretMaskingFilter([TOKEN]))
    root = logging.getLogger()
    saved = {name: logging.getLogger(name).level for name in ("", "telegram")}
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    quiet_library_loggers()
    bot.telegram.edit_message_text.side_effect = [
        None,
        BadRequest(f"Message is not modified {PRIVATE_TEXT}"),
        None,
    ]
    calls = {"touch": 0}
    real_touch = UsersService.touch

    def touch(self: UsersService, telegram_user_id: int) -> bool:
        calls["touch"] += 1
        if calls["touch"] == 4:  # the free-text message: fail with private data inside
            raise RuntimeError(PRIVATE_TEXT)
        return real_touch(self, telegram_user_id)

    try:
        with patch.object(UsersService, "touch", touch):
            bot.run(
                bot.message("/start", language_code="de"),
                bot.press("lang:fr"),
                bot.press("lang:fr"),
                bot.message(PRIVATE_TEXT),
                bot.press("forged:" + PRIVATE_TEXT[:10]),
            )
    finally:
        root.removeHandler(handler)
        for name, level in saved.items():
            logging.getLogger(name).setLevel(level)

    output = stream.getvalue()
    assert "Bot handler failed: RuntimeError" in output
    for leaked in (TOKEN, PRIVATE_TEXT, USER_NAME, str(USER_ID)):
        assert leaked not in output
