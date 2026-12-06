"""Telegram bot skeleton. No network: Telegram calls are mocked.

The token used here is the clearly fake test value from tests/fakes.py.
"""

from __future__ import annotations

import asyncio
import importlib
import io
import logging
import sys
import threading
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import Chat, Message, Update, User
from telegram.error import InvalidToken, NetworkError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    ExtBot,
    MessageHandler,
    TypeHandler,
    Updater,
    filters,
)

from app.bot import __main__ as bot_main
from app.bot import callbacks, keyboards
from app.bot.application import (
    ALLOWED_UPDATES,
    MaskedTokenBot,
    build_application,
    quiet_library_loggers,
    run_polling,
)
from app.bot.handlers import GUARD_GROUP
from app.bot.handlers.errors import ignore_non_private_chats, on_error
from app.bot.keyboards import inline_keyboard
from app.bot.services import SERVICES_KEY, BotServices, get_services, run_sync
from app.core.config import ConfigurationError, Settings, load_settings
from app.core.logging import SecretMaskingFilter
from app.modules.i18n import Translator, load_catalog
from tests.fakes import FAKE_DB_PASSWORD, FAKE_SECRETS

TOKEN = FAKE_SECRETS["telegram_bot_token"]
SECRET_TEXT = "user-typed-private-text-4242"
USER_NAME = "Private Name"
USER_ID = 987_654_321


# --- fixtures ----------------------------------------------------------------------------


@pytest.fixture
def translator() -> Translator:
    return Translator(load_catalog(), strict=True)


@pytest.fixture
def bot_settings() -> Settings:
    return load_settings(_env_file=None, app_env="test", **FAKE_SECRETS)


@pytest.fixture
def services(bot_settings: Settings, translator: Translator) -> BotServices:
    return BotServices(settings=bot_settings, users=MagicMock(), translator=translator)


@pytest.fixture
def application(services: BotServices) -> Application:  # type: ignore[type-arg]
    return build_application(services)


@pytest.fixture
def telegram_offline() -> Iterator[dict[str, AsyncMock]]:
    """Mock every network call; the real bot initialize/shutdown still run.

    ``get_me`` is the only request ``initialize`` makes; polling is mocked on the
    Updater. ``bot_shutdown`` records calls and runs the real shutdown, which closes
    the HTTP clients — so the tests also check that resources are released.
    """
    real_shutdown = ExtBot.shutdown
    bot_user = User(id=1, first_name="Test", is_bot=True, username="test_bot")
    mocks = {
        "get_me": AsyncMock(),
        "bot_shutdown": AsyncMock(),
        "start_polling": AsyncMock(),
        "updater_stop": AsyncMock(),
        "send_message": AsyncMock(),
        "edit_message_text": AsyncMock(),
        "answer_callback_query": AsyncMock(),
    }

    async def get_me(self: ExtBot, *args: object, **kwargs: object) -> User:  # type: ignore[type-arg]
        # Like the real Bot.get_me in PTB 22.8: stores the result in _bot_user,
        # which Application.start() reads through bot.id / bot.username.
        await mocks["get_me"]()
        self._bot_user = bot_user
        return bot_user

    async def shutdown_spy(self: ExtBot) -> None:  # type: ignore[type-arg]
        await mocks["bot_shutdown"]()
        await real_shutdown(self)

    with ExitStack() as stack:
        stack.enter_context(patch.object(ExtBot, "get_me", get_me))
        stack.enter_context(patch.object(ExtBot, "shutdown", shutdown_spy))
        stack.enter_context(patch.object(Updater, "start_polling", mocks["start_polling"]))
        stack.enter_context(patch.object(Updater, "stop", mocks["updater_stop"]))
        for name in ("send_message", "edit_message_text", "answer_callback_query"):
            stack.enter_context(patch.object(ExtBot, name, mocks[name]))
        yield mocks


def _update(chat_type: str, *, update_id: int = 1, language_code: str | None = "fr") -> Update:
    user = User(id=USER_ID, first_name=USER_NAME, is_bot=False, language_code=language_code)
    chat_id = USER_ID if chat_type == Chat.PRIVATE else -100000 - USER_ID
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=chat_id, type=chat_type),
        from_user=user,
        text=SECRET_TEXT,
    )
    return Update(update_id=update_id, message=message)


# --- import and configuration ------------------------------------------------------------


BOT_MODULES = (
    "app.bot",
    "app.bot.__main__",
    "app.bot.application",
    "app.bot.services",
    "app.bot.keyboards",
    "app.bot.callbacks",
    "app.bot.handlers",
    "app.bot.handlers.errors",
)


def test_bot_modules_import_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    # Fresh import of every bot module, then restore the originals so that class
    # identities seen by the other tests stay the same.
    saved = {name: sys.modules.pop(name) for name in BOT_MODULES if name in sys.modules}
    try:
        for name in BOT_MODULES:
            importlib.import_module(name)
    finally:
        for name in BOT_MODULES:
            sys.modules.pop(name, None)
        sys.modules.update(saved)


def test_build_without_token_is_a_clear_configuration_error(translator: Translator) -> None:
    settings = load_settings(_env_file=None, app_env="test")
    services = BotServices(settings=settings, users=MagicMock(), translator=translator)

    with pytest.raises(ConfigurationError, match="TELEGRAM_BOT_TOKEN"):
        build_application(services)


def test_main_without_token_exits_with_message(capsys: pytest.CaptureFixture[str]) -> None:
    assert bot_main.main() == bot_main.EXIT_CONFIG
    err = capsys.readouterr().err
    assert "TELEGRAM_BOT_TOKEN" in err
    assert "Traceback" not in err


def test_main_without_database_url_exits_with_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)

    assert bot_main.main() == bot_main.EXIT_CONFIG
    err = capsys.readouterr().err
    assert "DATABASE_URL" in err
    assert TOKEN not in err


# --- application -------------------------------------------------------------------------


def test_application_is_built_with_services_and_without_persistence(
    application: Application,  # type: ignore[type-arg]
    services: BotServices,
) -> None:
    assert isinstance(application, Application)
    assert application.bot_data[SERVICES_KEY] is services
    assert application.persistence is None
    assert application.updater is not None


def test_guard_runs_first_and_error_handler_is_registered(
    application: Application,  # type: ignore[type-arg]
) -> None:
    # Feature handlers live in group 0; their order is checked in
    # tests/test_bot_menu.py. The guard must be alone in the earliest group.
    assert min(application.handlers) == GUARD_GROUP
    [guard] = application.handlers[GUARD_GROUP]
    assert isinstance(guard, TypeHandler)
    assert guard.callback is ignore_non_private_chats
    assert list(application.error_handlers) == [on_error]


def test_allowed_updates_are_minimal() -> None:
    assert ALLOWED_UPDATES == ("message", "callback_query")


def test_token_is_not_exposed_by_application_or_settings(
    application: Application,  # type: ignore[type-arg]
    bot_settings: Settings,
) -> None:
    assert TOKEN not in repr(bot_settings)
    # python-telegram-bot's default repr would contain the plain token.
    assert isinstance(application.bot, MaskedTokenBot)
    assert repr(application.bot) == "MaskedTokenBot[token=***]"
    assert TOKEN not in repr(application)
    assert TOKEN not in str(application.bot)
    assert application.bot.token == TOKEN  # still used for API calls


def test_library_logger_never_runs_at_debug() -> None:
    logging.getLogger("telegram").setLevel(logging.DEBUG)
    quiet_library_loggers()
    assert logging.getLogger("telegram").getEffectiveLevel() >= logging.INFO
    assert logging.getLogger("telegram.ext").getEffectiveLevel() >= logging.INFO


# --- private chats only ------------------------------------------------------------------


@pytest.mark.parametrize("chat_type", [Chat.GROUP, Chat.SUPERGROUP, Chat.CHANNEL])
def test_guard_stops_non_private_chats(chat_type: str) -> None:
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(ignore_non_private_chats(_update(chat_type), MagicMock()))


def test_guard_stops_updates_without_chat() -> None:
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(ignore_non_private_chats(Update(update_id=9), MagicMock()))
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(ignore_non_private_chats(object(), MagicMock()))


def test_guard_lets_private_chats_through() -> None:
    asyncio.run(ignore_non_private_chats(_update(Chat.PRIVATE), MagicMock()))


def test_group_updates_never_reach_feature_handlers(
    application: Application,  # type: ignore[type-arg]
    telegram_offline: dict[str, AsyncMock],
) -> None:
    seen: list[int] = []

    async def record(update: Update, context: object) -> None:
        seen.append(update.update_id)

    # First in group 0, ahead of the feature handlers (first match wins in a group).
    application.handlers[0].insert(0, MessageHandler(filters.ALL, record))

    async def scenario() -> None:
        async with application:
            await application.process_update(_update(Chat.GROUP, update_id=1))
            await application.process_update(_update(Chat.SUPERGROUP, update_id=2))
            await application.process_update(_update(Chat.PRIVATE, update_id=3))

    asyncio.run(scenario())
    assert seen == [3]


# --- error handler -----------------------------------------------------------------------


def _context(services: BotServices, error: BaseException | None) -> MagicMock:
    context = MagicMock()
    context.application.bot_data = {SERVICES_KEY: services}
    context.error = error
    return context


def _mock_update(chat_type: str, language_code: str | None) -> MagicMock:
    update = MagicMock(spec=Update)
    update.update_id = 77
    update.effective_chat.type = chat_type
    update.effective_user.language_code = language_code
    update.effective_user.full_name = USER_NAME
    update.effective_user.id = USER_ID
    update.effective_chat.id = USER_ID
    update.effective_message.text = SECRET_TEXT
    update.effective_message.reply_text = AsyncMock()
    return update


def test_error_handler_replies_generic_text_in_user_language(
    services: BotServices, translator: Translator, caplog: pytest.LogCaptureFixture
) -> None:
    update = _mock_update(Chat.PRIVATE, "de-CH")
    error = RuntimeError(f"failure with {TOKEN} and {SECRET_TEXT} and {FAKE_DB_PASSWORD}")

    with caplog.at_level(logging.DEBUG, logger="app.bot"):
        asyncio.run(on_error(update, _context(services, error)))

    update.effective_message.reply_text.assert_awaited_once_with(
        translator.t("errors.generic", "de"),
        reply_markup=keyboards.back_to_menu_keyboard(translator, "de"),
    )
    assert "RuntimeError" in caplog.text
    assert "update_id=77" in caplog.text
    assert "frames only" in caplog.text  # the DEBUG traceback was logged...
    for leaked in (TOKEN, SECRET_TEXT, FAKE_DB_PASSWORD, USER_NAME, str(USER_ID)):
        assert leaked not in caplog.text  # ...without the exception message, at any level


def test_error_handler_falls_back_to_default_language(services: BotServices) -> None:
    update = _mock_update(Chat.PRIVATE, None)
    asyncio.run(on_error(update, _context(services, RuntimeError("x"))))
    update.effective_message.reply_text.assert_awaited_once_with(
        services.translator.t("errors.generic", "en"),
        reply_markup=keyboards.back_to_menu_keyboard(services.translator, "en"),
    )


def test_error_handler_does_not_reply_in_groups(services: BotServices) -> None:
    update = _mock_update(Chat.GROUP, "fr")
    asyncio.run(on_error(update, _context(services, RuntimeError("x"))))
    update.effective_message.reply_text.assert_not_awaited()


def test_error_handler_survives_non_update_and_failed_reply(
    services: BotServices, caplog: pytest.LogCaptureFixture
) -> None:
    asyncio.run(on_error(None, _context(services, NetworkError("down"))))

    update = _mock_update(Chat.PRIVATE, "fr")
    update.effective_message.reply_text.side_effect = NetworkError(f"down {TOKEN}")
    with caplog.at_level(logging.WARNING, logger="app.bot"):
        asyncio.run(on_error(update, _context(services, RuntimeError("x"))))
    assert "Could not send the error reply: NetworkError" in caplog.text
    assert TOKEN not in caplog.text


# --- lifecycle ---------------------------------------------------------------------------


async def _wait_for_polling(task: asyncio.Task[None], start_polling: AsyncMock) -> None:
    """Wait (max 5 s) until polling started; surface the task's error if it failed first."""
    async with asyncio.timeout(5):
        while not start_polling.await_count:
            if task.done():
                task.result()  # re-raises the failure
                raise AssertionError("run_polling ended before polling started")
            await asyncio.sleep(0.01)


def test_run_polling_starts_and_cleans_up(
    application: Application,  # type: ignore[type-arg]
    telegram_offline: dict[str, AsyncMock],
) -> None:
    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(run_polling(application, stop))
        await _wait_for_polling(task, telegram_offline["start_polling"])
        assert application.running
        assert application.bot.id == 1  # initialized like a real PTB bot
        telegram_offline["get_me"].assert_awaited()
        stop.set()
        await task

    asyncio.run(scenario())

    telegram_offline["start_polling"].assert_awaited_once_with(
        allowed_updates=list(ALLOWED_UPDATES)
    )
    telegram_offline["updater_stop"].assert_awaited_once()
    telegram_offline["bot_shutdown"].assert_awaited()
    assert not application.running


def test_run_polling_cleans_up_when_cancelled(
    application: Application,  # type: ignore[type-arg]
    telegram_offline: dict[str, AsyncMock],
) -> None:
    async def scenario() -> None:
        task = asyncio.create_task(run_polling(application, asyncio.Event()))
        await _wait_for_polling(task, telegram_offline["start_polling"])
        task.cancel()  # what Ctrl+C does on Windows
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    telegram_offline["updater_stop"].assert_awaited_once()
    telegram_offline["bot_shutdown"].assert_awaited()
    assert not application.running


def test_run_polling_cleans_up_when_polling_fails(
    application: Application,  # type: ignore[type-arg]
    telegram_offline: dict[str, AsyncMock],
) -> None:
    telegram_offline["start_polling"].side_effect = NetworkError("unreachable")

    with pytest.raises(NetworkError):
        asyncio.run(run_polling(application, asyncio.Event()))

    telegram_offline["updater_stop"].assert_not_awaited()  # polling never started
    telegram_offline["bot_shutdown"].assert_awaited()
    assert not application.running


# --- main(): errors, token in logs, resources --------------------------------------------


@pytest.fixture
def configured_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("DATABASE_URL", FAKE_SECRETS["database_url"])


@pytest.mark.usefixtures("configured_env")
@pytest.mark.parametrize(
    ("raised", "exit_code", "expected_log"),
    [
        (KeyboardInterrupt(), bot_main.EXIT_OK, "Bot interrupted"),
        (
            # The exact message python-telegram-bot 22.8 raises (telegram/_bot.py):
            # it contains the plain token, so main() must never log it.
            InvalidToken(f"The token `{TOKEN}` was rejected by the server."),
            bot_main.EXIT_FAILURE,
            "Telegram rejected TELEGRAM_BOT_TOKEN",
        ),
        (RuntimeError(f"boom {TOKEN}"), bot_main.EXIT_FAILURE, "Bot failed: RuntimeError"),
    ],
)
def test_main_handles_failures_without_leaking_token(
    raised: BaseException,
    exit_code: int,
    expected_log: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def fail(application: object) -> None:
        raise raised

    with (
        patch.object(bot_main, "run_bot", fail),
        patch.object(bot_main.Database, "dispose") as dispose,
        caplog.at_level(logging.DEBUG),
    ):
        assert bot_main.main() == exit_code

    dispose.assert_called_once()  # database connections are always released
    assert expected_log in caplog.text
    captured = capsys.readouterr()
    for text in (caplog.text, captured.out, captured.err):
        assert TOKEN not in text
        assert FAKE_DB_PASSWORD not in text


def test_full_logging_pipeline_never_contains_private_data(
    application: Application,  # type: ignore[type-arg]
    bot_settings: Settings,
    telegram_offline: dict[str, AsyncMock],
) -> None:
    """Real handlers, masking filter and library loggers, everything at DEBUG."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretMaskingFilter(bot_settings.secret_values()))
    root = logging.getLogger()
    saved_levels = {
        name: logging.getLogger(name).level for name in ("", "telegram", "telegram.ext")
    }

    private_values = (SECRET_TEXT, TOKEN, FAKE_DB_PASSWORD, USER_NAME, str(USER_ID))

    async def explode(update: Update, context: object) -> None:
        # Built from variables: the DEBUG traceback shows source lines (code), and the
        # test must prove that runtime values never appear in the log.
        raise RuntimeError(" ".join(private_values))

    application.handlers[0].insert(0, MessageHandler(filters.ALL, explode))
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    logging.getLogger("telegram").setLevel(logging.DEBUG)
    quiet_library_loggers()
    try:
        with patch.object(ExtBot, "send_message", AsyncMock()) as send_message:

            async def scenario() -> None:
                async with application:
                    for chat_type, update_id in ((Chat.PRIVATE, 11), (Chat.GROUP, 12)):
                        update = _update(chat_type, update_id=update_id)
                        # Updates fetched by PTB carry the bot; reply_text needs it.
                        update.message.set_bot(application.bot)  # type: ignore[union-attr]
                        await application.process_update(update)

            asyncio.run(scenario())
    finally:
        root.removeHandler(handler)
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)

    output = stream.getvalue()
    assert "Bot handler failed: RuntimeError (update_id=11)" in output
    assert "frames only" in output
    assert "update_id=12" not in output  # the group update never reached a handler
    send_message.assert_awaited_once()  # the generic error reply, private chat only
    for leaked in (*private_values, str(-100000 - USER_ID)):
        assert leaked not in output


# --- callbacks, keyboards, services ------------------------------------------------------


def test_callback_round_trip() -> None:
    assert callbacks.decode(callbacks.encode("lang", "fr")) == ("lang", "fr")


@pytest.mark.parametrize(
    "data",
    [None, 42, "", "lang", ":fr", "lang:", "LANG:fr", "lang:f r", "lang:" + "x" * 41, "a" * 65],
)
def test_callback_decode_rejects_unexpected_data(data: object) -> None:
    assert callbacks.decode(data) is None


@pytest.mark.parametrize(("namespace", "value"), [("Lang", "fr"), ("lang", ""), ("lang", "a:b")])
def test_callback_encode_rejects_invalid_parts(namespace: str, value: str) -> None:
    with pytest.raises(ValueError):
        callbacks.encode(namespace, value)


def test_inline_keyboard_uses_validated_callback_data() -> None:
    markup = inline_keyboard([[("Français", "lang", "fr"), ("Deutsch", "lang", "de")]])
    assert [b.callback_data for b in markup.inline_keyboard[0]] == ["lang:fr", "lang:de"]
    with pytest.raises(ValueError):
        inline_keyboard([[("Bad", "lang", "fr:extra")]])


def test_get_services_requires_configuration(services: BotServices) -> None:
    assert get_services(_context(services, None)) is services
    empty = MagicMock()
    empty.application.bot_data = {}
    with pytest.raises(RuntimeError, match="not configured"):
        get_services(empty)


def test_run_sync_uses_a_worker_thread() -> None:
    main_thread = threading.get_ident()
    worker = asyncio.run(run_sync(threading.get_ident))
    assert worker != main_thread
