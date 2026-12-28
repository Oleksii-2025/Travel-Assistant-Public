"""/privacy, /deletedata (one-time confirmation) and the settings screen.

Same harness as the menu tests: the real ``Application`` and ``UsersService`` over the
in-memory repository, Bot API calls mocked (no network). Pending deletion requests use
a controllable monotonic clock; nonces are the real random ones, read from the button.
"""

from __future__ import annotations

import copy
import io
import logging
import re
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest, NetworkError, TimedOut

from app.bot import application as application_module
from app.bot import callbacks, search_drafts
from app.bot.application import quiet_library_loggers
from app.bot.deletion_requests import CONFIRMATION_TTL, NONCE_PATTERN, DeletionRequests
from app.bot.handlers import search as search_module
from app.bot.handlers.deletedata import REQUESTS_KEY
from app.core.logging import SecretMaskingFilter
from app.modules.i18n import SUPPORTED_LANGUAGES, load_catalog
from app.modules.users import UsersService
from app.modules.users.models import User
from app.modules.users.schemas import UserSettings, UserSettingsUpdate
from app.modules.users.service import LAST_SEEN_INTERVAL
from tests.test_bot_menu import (
    PRIVATE_TEXT,
    TOKEN,
    USER_ID,
    USER_NAME,
    Bot,
    _buttons,
    _last_markup,
    expected_help,
    expected_privacy,
    make_bot,
)

OTHER_USER_ID = 515_151_515
TTL = CONFIRMATION_TTL.total_seconds()


class MonotonicClock:
    def __init__(self) -> None:
        self.now = 10_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> MonotonicClock:
    return MonotonicClock()


@pytest.fixture
def bot(clock: MonotonicClock) -> Iterator[Bot]:
    with make_bot() as built:
        built.application.bot_data[REQUESTS_KEY] = DeletionRequests(clock=clock)
        yield built


def _registered(bot: Bot, language: str = "fr", user_id: int = USER_ID) -> None:
    update = bot.message("/start", language_code=language)
    if user_id != USER_ID:
        update = _from_user(update, user_id)
    bot.run(update)
    bot.telegram.send_message.reset_mock()
    bot.telegram.edit_message_text.reset_mock()
    bot.telegram.answer_callback_query.reset_mock()
    assert bot.users.get(user_id) is not None


def _from_user(update: dict[str, Any], user_id: int) -> dict[str, Any]:
    """The same update sent by another Telegram user (in their own private chat)."""
    other = copy.deepcopy(update)
    body = other.get("message") or other["callback_query"]
    body["from"]["id"] = user_id
    chat = body["chat"] if "chat" in body else body["message"]["chat"]
    chat["id"] = user_id
    return other


def _markups(bot: Bot) -> list[InlineKeyboardMarkup]:
    calls = [
        *bot.telegram.send_message.await_args_list,
        *bot.telegram.edit_message_text.await_args_list,
    ]
    return [c.kwargs["reply_markup"] for c in calls if c.kwargs.get("reply_markup") is not None]


def _confirm_data(bot: Bot) -> str:
    """Callback data of the most recently shown "Yes, delete" button."""
    for markup in reversed(_markups(bot)):
        for _, data in _buttons(markup):
            if data.startswith("deletedata:confirm."):
                return data
    raise AssertionError("no confirmation button was shown")


def _ask(bot: Bot) -> str:
    bot.run(bot.message("/deletedata"))
    return _confirm_data(bot)


def _no_markup(mock: Any) -> bool:
    return mock.await_args.kwargs.get("reply_markup") is None


def _store(bot: Bot) -> DeletionRequests:
    store = bot.application.bot_data[REQUESTS_KEY]
    assert isinstance(store, DeletionRequests)
    return store


def _all_texts(bot: Bot) -> list[str]:
    return bot.telegram.sent_texts() + bot.telegram.edited_texts()


# --- /privacy ----------------------------------------------------------------------------


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_text_in_every_language(bot: Bot, language: str) -> None:
    _registered(bot, language)
    bot.run(bot.message("/privacy"))

    # two messages — the bot, then the Mini App — the back button under the last.
    texts = bot.telegram.sent_texts()
    assert texts == expected_privacy(bot.t, language)
    text = texts[0]
    # Required by the privacy rules: how to delete, and Telegram history stays.
    # How to delete is named by the real button labels, not by a command (button-only).
    assert bot.t.t("deletedata.button", language) in text and "Telegram" in text
    for part in texts:
        assert not re.search(r"/[A-Za-z]", part)
    first_call, last_call = bot.telegram.send_message.await_args_list
    assert first_call.kwargs.get("reply_markup") is None
    assert [d for _, d in _buttons(last_call.kwargs["reply_markup"])] == ["menu:main"]


def test_privacy_texts_differ_between_languages(bot: Bot) -> None:
    texts = {bot.t.t("privacy.text", lang) for lang in SUPPORTED_LANGUAGES}
    assert len(texts) == len(SUPPORTED_LANGUAGES)


# The user-facing texts describe only what is implemented: no partner links, commissions,
# prices, booking, search history, analytics or click tracking yet, and no promise beyond
# deleting the record from the active database (the backup policy is not defined;
# Telegram keeps its own data). Notification *consent* is a stored setting and is named;
# sending notifications is not claimed. The trip search is implemented (the bot's search
# dialog) and is described in the privacy text, so it is no longer forbidden here.
_NOT_YET_IMPLEMENTED = {
    "en": ("partner", "commission", "price", "book", "analytic", "click", "backup"),
    "fr": ("partenaire", "commission", "prix", "réserv", "analyse", "clic", "sauvegarde"),
    "de": ("partner", "provision", "preis", "buch", "analyse", "klick", "sicherung"),
    "it": ("partner", "commission", "prezz", "prenot", "analisi", "clic", "backup"),
    "ru": ("партн", "комисс", "цен", "брон", "аналит", "клик", "резервн"),
}
# When the record is created: when the user starts the bot (the /start handler).
_CREATED_ON_START = {
    "en": "created when you start the bot",
    "fr": "créé lorsque vous lancez le bot",
    "de": "angelegt, wenn Sie den Bot starten",
    "it": "creato quando avvia il bot",
    "ru": "создаётся, когда вы запускаете бота",
}
# Confirmed stored settings, and the logs' exclusion of the username, in each language.
_STORED_SETTINGS_AND_LOGS = {
    "en": ("airport", "notifications", "username"),
    "fr": ("aéroport", "notifications", "nom d'utilisateur"),
    "de": ("abflughafen", "benachrichtigungen", "benutzernamen"),
    "it": ("aeroporto", "notifiche", "nome utente"),
    "ru": ("аэропорт", "уведомления", "имени пользователя"),
}
_ACTIVE_DATABASE = {
    "en": "active database",
    "fr": "base de données active",
    "de": "aktiven Datenbank",
    "it": "database attivo",
    "ru": "активной базы данных",
}
_PROMISES_EVERYTHING = {
    "en": "everything",
    "fr": "tout ce",
    "de": "alles",
    "it": "tutto ciò",
    "ru": "всё",
}


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_and_deletion_texts_promise_only_what_is_implemented(
    bot: Bot, language: str
) -> None:
    keys = ("privacy.text", "deletedata.prompt", "deletedata.done")
    for key in keys:
        text = bot.t.t(key, language)
        lowered = text.lower()
        for term in _NOT_YET_IMPLEMENTED[language]:
            assert term not in lowered, (key, term)
        assert _PROMISES_EVERYTHING[language] not in lowered, key
        assert _ACTIVE_DATABASE[language] in text, key
    privacy = bot.t.t("privacy.text", language)
    # Only /start registers, but the text describes it as starting the bot, not as a
    # command to type (button-only UX).
    assert "/start" not in privacy
    assert _CREATED_ON_START[language] in privacy
    for term in _STORED_SETTINGS_AND_LOGS[language]:
        assert term in privacy.lower(), term


# Settings are stored only once set (a new record has ``settings = {}``): the policy
# says "if set" for both the airport and the notification consent.
_IF_SET = {
    "en": "if set",
    "fr": "s'il est défini",
    "de": "falls festgelegt",
    "it": "se impostato",
    "ru": "если задан",
}
# A pending deletion request is *valid* for 10 minutes, but nothing deletes it on a
# timer (``DeletionRequests`` purges lazily): it leaves memory when used, cancelled,
# replaced by a new request, or on restart. The policy must say exactly that.
_VALID_FOR_TEN_MINUTES = {
    "en": "valid for 10 minutes",
    "fr": "valable 10 minutes",
    "de": "10 minuten gültig",
    "it": "valida 10 minuti",
    "ru": "действует 10 минут",
}
_LEAVES_MEMORY_WHEN = {
    "en": ("use or cancel", "new request", "restarts"),
    "fr": ("utilisez ou annulez", "nouvelle", "redémarre"),
    "de": ("verwenden oder abbrechen", "neue anfrage", "neu startet"),
    "it": ("usa o annulla", "nuova", "riavviato"),
    "ru": ("используете или отменяете", "новый запрос", "перезапускается"),
}
# Former wording that promised removal after at most 10 minutes, or any automatic removal.
_TIMED_REMOVAL_PROMISES = {
    "en": (
        "up to 10 minutes",
        "at most 10 minutes",
        "automatically",
        "removed after 10 minutes",
    ),
    "fr": (
        "10 minutes au maximum",
        "au plus 10 minutes",
        "automatiquement",
        "supprimée après 10 minutes",
    ),
    "de": (
        "höchstens 10 minuten",
        "maximal 10 minuten",
        "automatisch",
        "nach 10 minuten entfernt",
    ),
    "it": (
        "al massimo 10 minuti",
        "non più di 10 minuti",
        "automaticamente",
        "rimossa dopo 10 minuti",
    ),
    "ru": ("не более 10 минут", "не дольше 10 минут", "автоматически", "удаляется через 10 минут"),
}


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_describes_settings_and_pending_request_precisely(bot: Bot, language: str) -> None:
    privacy = bot.t.t("privacy.text", language).lower()

    assert privacy.count(_IF_SET[language]) >= 2  # the airport and the consent
    assert _VALID_FOR_TEN_MINUTES[language] in privacy
    for term in _LEAVES_MEMORY_WHEN[language]:
        assert term in privacy, term
    for promise in _TIMED_REMOVAL_PROMISES[language]:
        assert promise not in privacy, promise


# --- the privacy text matches what the code does (search, logs, stored data) -------------

# The search parameters are kept in memory only, never in the database.
_SEARCH_NOT_IN_DATABASE = {
    "en": "search parameters are not written to the database",
    "fr": "critères de recherche ne sont pas écrits dans la base de données",
    "de": "suchangaben werden nicht in die datenbank geschrieben",
    "it": "parametri della ricerca non vengono scritti nel database",
    "ru": "параметры поиска в базу данных не записываются",
}
# When an open search is removed from memory (app.bot.handlers.search: confirm, cancel,
# leave, a new search, the time-out, a technical error, restart).
_SEARCH_ENDS_WHEN = {
    "en": ("confirm or cancel", "new search", "10 minutes", "technical error", "restarts"),
    "fr": (
        "confirmez ou l'annulez",
        "nouvelle recherche",
        "10 minutes",
        "erreur technique",
        "redémarre",
    ),
    "de": ("bestätigen oder abbrechen", "neue suche", "10 minuten", "technischer fehler", "neu"),
    "it": ("conferma o l'annulla", "nuova ricerca", "10 minuti", "errore tecnico", "riavviato"),
    "ru": (
        "подтверждаете или отменяете",
        "новый поиск",
        "10 минут",
        "техническая ошибка",
        "перезапускается",
    ),
}
# An expired deletion request is not removed on a timer but by the next clean-up of the
# request store (``DeletionRequests._purge`` on the next create/consume) or a restart.
_EXPIRED_REQUEST_CLEANUP = {
    "en": "next clean-up",
    "fr": "prochain nettoyage",
    "de": "nächsten bereinigung",
    "it": "prossima pulizia",
    "ru": "при следующей очистке",
}
# ``last_seen_at`` is written at most once per ``LAST_SEEN_INTERVAL`` (one hour).
_ONCE_AN_HOUR = {
    "en": "once an hour",
    "fr": "une fois par heure",
    "de": "einmal pro stunde",
    "it": "una volta all'ora",
    "ru": "одного раза в час",
}
# The logs sentence names its exception: rare internal failures of the Telegram library
# may log received data in full (python-telegram-bot logs raw updates on parse errors).
_LOGS_EXCEPTION = {
    "en": "rare internal failure",
    "fr": "rare défaillance interne",
    "de": "seltenen internen fehler",
    "it": "raro errore interno",
    "ru": "редкие внутренние сбои",
}
# Not for users: internal names, and no legal claims (this is no legal opinion).
_INTERNAL_NAMES = re.compile(
    r"bot_data|user_data|draft|searchdraft|conversationhandler|python-telegram-bot"
    r"|\b[a-z]+_[a-z_]+\b"
)
_LEGAL_OR_ANONYMITY_CLAIMS = re.compile(
    r"ndsg|revfadp|dsgvo|gdpr|rgpd|соответств|conform|konform|аноним|anonym"
)


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_describes_the_search_data_as_the_code_handles_it(language: str) -> None:
    privacy = load_catalog()[language]["privacy.text"].lower()

    assert _SEARCH_NOT_IN_DATABASE[language] in privacy
    for term in _SEARCH_ENDS_WHEN[language]:
        assert term in privacy, term
    # The 10 minutes of the text are the dialog's time-out.
    assert search_module.CONVERSATION_TIMEOUT == timedelta(minutes=10)


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_describes_the_deletion_request_as_the_code_handles_it(language: str) -> None:
    privacy = load_catalog()[language]["privacy.text"].lower()

    assert _EXPIRED_REQUEST_CLEANUP[language] in privacy
    assert _VALID_FOR_TEN_MINUTES[language] in privacy
    assert CONFIRMATION_TTL == timedelta(minutes=10)


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_names_the_activity_interval_and_the_logs_exception(language: str) -> None:
    privacy = load_catalog()[language]["privacy.text"].lower()

    assert _ONCE_AN_HOUR[language] in privacy
    assert LAST_SEEN_INTERVAL == timedelta(hours=1)
    assert _LOGS_EXCEPTION[language] in privacy


def test_stored_data_is_exactly_what_the_privacy_text_lists() -> None:
    """A new stored field must come with an update of the privacy text."""
    assert set(User.__table__.columns.keys()) == {
        "id",
        "telegram_user_id",
        "language",
        "settings",
        "created_at",
        "last_seen_at",
    }
    assert set(UserSettings.model_fields) == {
        "home_airport",
        "notifications_opt_in",
        "language_chosen",
    }


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_privacy_has_no_internal_names_or_legal_claims(language: str) -> None:
    privacy = load_catalog()[language]["privacy.text"].lower()

    assert not _INTERNAL_NAMES.search(privacy)
    assert not _LEGAL_OR_ANONYMITY_CLAIMS.search(privacy)


def test_expired_request_is_unusable_but_not_removed_on_a_timer(clock: MonotonicClock) -> None:
    """What the policy wording rests on: expiry makes the nonce unusable at once,
    while removal from memory happens on the next store call (no timer)."""
    store = DeletionRequests(clock=clock)
    nonce = store.create(1, 10)
    clock.now += TTL

    assert len(store) == 1  # nothing removed by time alone
    assert store.consume(nonce, 1) is None  # but it can no longer be used
    assert len(store) == 0  # removed on the next call


def test_privacy_does_not_register_unknown_user(bot: Bot) -> None:
    bot.run(bot.message("/privacy", language_code="de-CH"))

    assert bot.db.users == {}
    assert bot.telegram.sent_texts() == expected_privacy(bot.t, "de")
    # A menu button would be dead: none under either message.
    for call in bot.telegram.send_message.await_args_list:
        assert call.kwargs.get("reply_markup") is None


def test_privacy_from_settings(bot: Bot) -> None:
    _registered(bot, "it")
    bot.run(bot.press("menu:privacy"))

    # The pressed message becomes the first part; the second follows with the back button.
    first, second = expected_privacy(bot.t, "it")
    assert bot.telegram.edited_texts() == [first]
    assert bot.telegram.sent_texts()[-1] == second
    assert [d for _, d in _buttons(_last_markup(bot.telegram.send_message))] == ["menu:main"]


# --- settings ----------------------------------------------------------------------------


def test_settings_show_defaults(bot: Bot) -> None:
    _registered(bot, "en")
    bot.run(bot.message("/settings"))

    [text] = bot.telegram.sent_texts()
    assert text.splitlines() == [
        bot.t.t("settings.title", "en"),
        bot.t.t("settings.language", "en", language_name="English"),
        bot.t.t("settings.home_airport_not_set", "en"),
        bot.t.t("settings.notifications_off", "en"),
    ]
    assert [d for _, d in _buttons(_last_markup(bot.telegram.send_message))] == [
        "menu:language",
        "menu:privacy",
        "deletedata:ask",
        "menu:main",
    ]


def test_settings_show_stored_values(bot: Bot) -> None:
    _registered(bot, "de")
    bot.users.update_settings(
        USER_ID, UserSettingsUpdate(home_airport="ZRH", notifications_opt_in=True)
    )
    bot.run(bot.press("menu:settings"))

    [text] = bot.telegram.edited_texts()
    assert bot.t.t("settings.home_airport", "de", airport="ZRH") in text
    assert bot.t.t("settings.notifications_on", "de") in text


# --- finding 1: only /start registers -------------------------------------------------


def _deleted(bot: Bot, language: str = "ru") -> None:
    """A user who registered and then deleted their data."""
    _registered(bot, language)
    bot.run(bot.press(_ask(bot)))
    assert bot.db.users == {}
    bot.telegram.send_message.reset_mock()
    bot.telegram.edit_message_text.reset_mock()
    bot.telegram.answer_callback_query.reset_mock()


@pytest.mark.parametrize(
    "data",
    [
        "menu:main",
        "menu:settings",
        "menu:help",
        "menu:language",
        "menu:privacy",
        "lang:de",
        "lang:ru",
    ],
)
def test_old_buttons_after_deletion_create_no_record(bot: Bot, data: str) -> None:
    _deleted(bot)
    bot.run(bot.press(data, language_code="it"))

    assert bot.db.users == {}
    start_again = bot.t.t("errors.start_again", "it")  # no record: Telegram's language
    assert bot.telegram.answers() == [start_again]
    # The old message loses its dead buttons.
    assert bot.telegram.edited_texts() == [start_again]
    assert _no_markup(bot.telegram.edit_message_text)


@pytest.mark.parametrize("text", ["/help", "/settings", "/doesnotexist", PRIVATE_TEXT])
def test_messages_after_deletion_create_no_record(bot: Bot, text: str) -> None:
    _deleted(bot)
    bot.run(bot.message(text, language_code="de"))

    assert bot.db.users == {}
    assert bot.telegram.sent_texts() == [bot.t.t("errors.start_again", "de")]
    assert _no_markup(bot.telegram.send_message)


@pytest.mark.parametrize("data", ["deletedata:ask", "deletedata:cancel"])
def test_deletion_buttons_after_deletion_create_no_record(bot: Bot, data: str) -> None:
    _deleted(bot)
    bot.run(bot.press(data, language_code="en"))

    assert bot.db.users == {}
    assert len(_store(bot)) == 0


def test_only_start_registers_and_no_reply_asks_for_a_command(bot: Bot) -> None:
    """Button-only texts change nothing about registration: after
    deletion every button and message is answered without creating a record and without
    naming a command; only the /start handler (Telegram's Start button) registers.
    The search entry without a record is covered in ``test_bot_search`` (it needs the
    running JobQueue of that test bot)."""
    _deleted(bot, "en")
    updates = [
        bot.press("menu:main", language_code="en"),
        bot.press("lang:en", language_code="en"),
        bot.press("deletedata:ask", language_code="en"),
        bot.message("/help", language_code="en"),
        bot.message("/privacy", language_code="en"),
        bot.message("/cancel", language_code="en"),
        bot.message(PRIVATE_TEXT, language_code="en"),
    ]
    for update in updates:
        bot.run(update)
        assert bot.db.users == {}

    replies = [*_all_texts(bot), *[a for a in bot.telegram.answers() if a]]
    assert replies
    assert not any(re.search(r"/[A-Za-z]", text) for text in replies)

    bot.run(bot.message("/start", language_code="en"))
    assert bot.users.get(USER_ID) is not None


def test_start_after_deletion_registers_again(bot: Bot) -> None:
    _deleted(bot, "de")
    bot.run(bot.message("/start", language_code="it"), bot.press("menu:settings"))

    profile = bot.users.get(USER_ID)
    assert profile is not None and profile.language == "it"
    assert bot.t.t("welcome.choose_language", "it") in bot.telegram.sent_texts()[0]
    assert bot.t.t("settings.title", "it") in bot.telegram.edited_texts()[0]


def test_existing_user_buttons_still_work_and_record_activity(bot: Bot) -> None:
    _registered(bot, "en")
    before = bot.users.get(USER_ID)
    assert before is not None
    bot.db.clock.now += CONFIRMATION_TTL * 12  # two hours: past the touch throttle
    bot.run(bot.press("menu:help"), bot.press("lang:fr"))

    after = bot.users.get(USER_ID)
    assert after is not None and after.language == "fr"
    assert after.last_seen_at > before.last_seen_at
    assert bot.telegram.edited_texts()[0] == expected_help(bot.t, "en")


# --- finding 2: one-time confirmation bound to user and request ------------------------


def test_deletedata_asks_and_deletes_nothing_without_confirmation(bot: Bot) -> None:
    _registered(bot, "ru")
    bot.run(bot.message("/deletedata"))

    assert bot.users.get(USER_ID) is not None
    assert bot.telegram.sent_texts() == [bot.t.t("deletedata.prompt", "ru")]
    labels = [label for label, _ in _buttons(_last_markup(bot.telegram.send_message))]
    assert labels == [bot.t.t("deletedata.confirm", "ru"), bot.t.t("deletedata.cancel", "ru")]


def test_confirmation_button_carries_only_a_random_nonce(bot: Bot) -> None:
    _registered(bot)
    first, second = _ask(bot), _ask(bot)

    for data in (first, second):
        prefix, nonce = data.split(".", 1)
        assert prefix == "deletedata:confirm"
        assert NONCE_PATTERN.match(nonce)
        assert str(USER_ID) not in data
        assert len(data.encode()) <= callbacks.MAX_CALLBACK_DATA_BYTES
    assert first != second


def test_confirm_deletes_the_record(bot: Bot) -> None:
    _registered(bot, "it")
    bot.run(bot.press(_ask(bot)))

    assert bot.users.get(USER_ID) is None
    assert bot.telegram.edited_texts() == [bot.t.t("deletedata.done", "it")]
    assert _no_markup(bot.telegram.edit_message_text)
    assert len(_store(bot)) == 0


def test_settings_button_asks_and_its_confirmation_deletes(bot: Bot) -> None:
    _registered(bot, "fr")
    bot.run(bot.press("deletedata:ask"))
    assert bot.users.get(USER_ID) is not None
    assert bot.telegram.edited_texts() == [bot.t.t("deletedata.prompt", "fr")]

    bot.run(bot.press(_confirm_data(bot)))
    assert bot.users.get(USER_ID) is None


def test_used_confirmation_cannot_delete_the_new_record(bot: Bot) -> None:
    _registered(bot, "de")
    confirm = _ask(bot)
    bot.run(bot.press(confirm), bot.message("/start", language_code="de"))
    assert bot.users.get(USER_ID) is not None  # registered again
    bot.telegram.edit_message_text.reset_mock()

    bot.run(bot.press(confirm), bot.press(confirm))  # the same, already used button

    assert bot.users.get(USER_ID) is not None
    assert bot.telegram.edited_texts() == [bot.t.t("deletedata.expired", "de")] * 2


def test_new_request_invalidates_the_previous_one(bot: Bot) -> None:
    _registered(bot, "en")
    old, new = _ask(bot), _ask(bot)

    bot.run(bot.press(old))
    assert bot.users.get(USER_ID) is not None
    assert bot.telegram.edited_texts() == [bot.t.t("deletedata.expired", "en")]

    bot.run(bot.press(new))
    assert bot.users.get(USER_ID) is None


def test_cancel_keeps_the_record_and_invalidates_the_confirmation(bot: Bot) -> None:
    _registered(bot, "de")
    before = bot.users.get(USER_ID)
    confirm = _ask(bot)
    bot.run(bot.press("deletedata:cancel"))

    assert bot.users.get(USER_ID) == before
    assert bot.telegram.edited_texts() == [bot.t.t("deletedata.cancelled", "de")]
    assert [d for _, d in _buttons(_last_markup(bot.telegram.edit_message_text))] == ["menu:main"]

    bot.run(bot.press(confirm))
    assert bot.users.get(USER_ID) is not None


def test_confirmation_expires_after_ten_minutes(bot: Bot, clock: MonotonicClock) -> None:
    _registered(bot, "en")
    confirm = _ask(bot)
    clock.now += TTL

    bot.run(bot.press(confirm))

    assert bot.users.get(USER_ID) is not None
    assert bot.telegram.edited_texts() == [bot.t.t("deletedata.expired", "en")]
    # The record still exists: the menu button is the way to ask again (no command).
    assert _buttons(_last_markup(bot.telegram.edit_message_text)) == [
        (bot.t.t("menu.back", "en"), "menu:main")
    ]


def test_confirmation_is_valid_just_before_expiry(bot: Bot, clock: MonotonicClock) -> None:
    _registered(bot)
    confirm = _ask(bot)
    clock.now += TTL - 1

    bot.run(bot.press(confirm))
    assert bot.users.get(USER_ID) is None


def test_another_users_confirmation_cannot_be_used(bot: Bot) -> None:
    _registered(bot, "fr")
    _registered(bot, "en", user_id=OTHER_USER_ID)
    confirm = _ask(bot)  # issued to USER_ID

    bot.run(_from_user(bot.press(confirm), OTHER_USER_ID))

    assert bot.users.get(OTHER_USER_ID) is not None
    assert bot.users.get(USER_ID) is not None
    # Not consumed by the other user's attempt: still valid for its owner.
    bot.run(bot.press(confirm))
    assert bot.users.get(USER_ID) is None
    assert bot.users.get(OTHER_USER_ID) is not None


def test_confirmation_for_an_earlier_record_deletes_nothing(bot: Bot) -> None:
    """A nonce issued for another record of the same Telegram user never matches."""
    _registered(bot)
    profile = bot.users.get(USER_ID)
    assert profile is not None
    nonce = _store(bot).create(USER_ID, profile.id + 1)

    bot.run(bot.press(f"deletedata:confirm.{nonce}"))

    assert bot.users.get(USER_ID) is not None
    assert bot.telegram.edited_texts() == [bot.t.t("deletedata.expired", "fr")]


def test_confirmation_does_not_survive_a_restart(bot: Bot, clock: MonotonicClock) -> None:
    _registered(bot)
    confirm = _ask(bot)
    bot.application.bot_data[REQUESTS_KEY] = DeletionRequests(clock=clock)  # new process

    bot.run(bot.press(confirm))
    assert bot.users.get(USER_ID) is not None


def test_well_formed_but_never_issued_nonce_deletes_nothing(bot: Bot) -> None:
    _registered(bot, "it")
    _ask(bot)
    bot.run(bot.press("deletedata:confirm." + "A" * 22))

    assert bot.users.get(USER_ID) is not None
    assert bot.telegram.edited_texts()[-1] == bot.t.t("deletedata.expired", "it")


@pytest.mark.parametrize(
    "data",
    [
        "deletedata:confirm",
        "deletedata:confirm.",
        "deletedata:confirm.abc",
        "deletedata:confirm.1800000000",
        "deletedata:confirm." + "A" * 21,
        "deletedata:confirm." + "A" * 23,
        "deletedata:confirm.AAAAAAAAAAAAAAAAAAAAA.",
        "deletedata:yes",
        "deletedata:Confirm." + "A" * 22,
        "deletedata:",
    ],
)
def test_malformed_confirmation_deletes_nothing(bot: Bot, data: str) -> None:
    _registered(bot, "de")
    bot.run(bot.press(data))

    assert bot.users.get(USER_ID) is not None
    assert bot.telegram.edited_texts() == []
    assert bot.telegram.answers() == [bot.t.t("errors.unknown_action", "de")]


@pytest.mark.parametrize("command", ["/deletedata", "ask"])
def test_unknown_user_has_nothing_to_delete_and_is_not_registered(bot: Bot, command: str) -> None:
    update = (
        bot.message(command, language_code="it")
        if command.startswith("/")
        else bot.press("deletedata:ask", language_code="it")
    )
    bot.run(update)

    assert bot.db.users == {}
    assert _all_texts(bot) == [bot.t.t("deletedata.nothing", "it")]
    assert len(_store(bot)) == 0


def test_confirm_without_record_creates_none(bot: Bot) -> None:
    bot.run(bot.press("deletedata:confirm." + "B" * 22, language_code="fr"))

    assert bot.db.users == {}
    assert bot.telegram.edited_texts() == [bot.t.t("deletedata.nothing", "fr")]


# --- the store itself -------------------------------------------------------------------


def test_store_nonce_is_one_time_and_per_user(clock: MonotonicClock) -> None:
    store = DeletionRequests(clock=clock)
    first = store.create(1, 10)
    second = store.create(1, 10)  # replaces the first
    other = store.create(2, 20)

    assert store.consume(first, 1) is None
    assert store.consume(other, 1) is None  # wrong user: refused, not consumed
    pending = store.consume(second, 1)
    assert pending is not None and pending.record_id == 10
    assert store.consume(second, 1) is None  # used
    assert store.consume(other, 2) is not None
    assert len(store) == 0


def test_store_purges_expired_requests(clock: MonotonicClock) -> None:
    store = DeletionRequests(clock=clock)
    for user in range(1, 51):
        store.create(user, user)
    clock.now += TTL
    store.create(99, 99)
    assert len(store) == 1


def test_store_nonces_are_unique_and_unguessable_format() -> None:
    store = DeletionRequests()
    nonces = {store.create(user, user) for user in range(1, 2_001)}
    assert len(nonces) == 2_000
    assert all(NONCE_PATTERN.match(n) for n in nonces)


# --- finding 3: errors ------------------------------------------------------------------


@pytest.fixture
def library_loggers_as_in_production() -> Iterator[None]:
    """The ``telegram`` library loggers at the level the real start-up sets.

    ``python -m app.bot`` calls ``quiet_library_loggers()``: python-telegram-bot logs
    request parameters and conversation keys (chat and user id) only at DEBUG. Without
    this, a test that captures DEBUG would see that library output or not depending on
    whether an earlier test happened to quiet the loggers. As in production with
    ``LOG_LEVEL=DEBUG`` (``configure_logging`` first, then ``quiet_library_loggers``),
    the root logger is set to DEBUG before quieting: ``quiet_library_loggers`` only
    raises loggers whose effective level is below INFO. Our own loggers stay at DEBUG,
    so their output is still fully checked. All levels are restored afterwards.
    """
    names = ("", *application_module._LIBRARY_LOGGERS)
    saved = {name: logging.getLogger(name).level for name in names}
    logging.getLogger().setLevel(logging.DEBUG)
    quiet_library_loggers()
    try:
        yield
    finally:
        for name, level in saved.items():
            logging.getLogger(name).setLevel(level)


def _drafts(bot: Bot) -> dict[int, Any]:
    return bot.application.bot_data.setdefault(search_drafts.SEARCH_DRAFTS_KEY, {})


def test_successful_deletion_also_removes_a_search_draft(bot: Bot) -> None:
    _registered(bot, "en")
    _registered(bot, "de", OTHER_USER_ID)
    _drafts(bot)[USER_ID] = object()  # e.g. left behind by an earlier failure
    _drafts(bot)[OTHER_USER_ID] = other = object()

    bot.run(bot.press(_ask(bot)))

    assert bot.users.get(USER_ID) is None
    assert USER_ID not in _drafts(bot)
    assert _drafts(bot)[OTHER_USER_ID] is other  # only the sender's draft
    assert USER_ID not in bot.application.user_data
    assert bot.telegram.edited_texts()[-1] == bot.t.t("deletedata.done", "en")


def test_failed_deletion_keeps_the_search_draft(bot: Bot) -> None:
    _registered(bot, "en")
    _drafts(bot)[USER_ID] = draft = object()
    confirm = _ask(bot)

    with patch.object(UsersService, "delete", side_effect=RuntimeError("db down")):
        bot.run(bot.press(confirm))

    assert bot.users.get(USER_ID) is not None
    assert _drafts(bot)[USER_ID] is draft  # nothing cleared before a successful deletion
    assert bot.telegram.edited_texts()[-1] == bot.t.t("deletedata.failed", "en")
    assert bot.t.t("deletedata.done", "en") not in _all_texts(bot)


@pytest.mark.usefixtures("library_loggers_as_in_production")
def test_database_error_on_delete_is_reported_and_keeps_record(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    _registered(bot, "en")
    confirm = _ask(bot)
    with (
        patch.object(UsersService, "delete", side_effect=RuntimeError(PRIVATE_TEXT)),
        caplog.at_level(logging.DEBUG),
    ):
        bot.run(bot.press(confirm))

    assert bot.users.get(USER_ID) is not None
    assert bot.telegram.answer_callback_query.await_count == 1  # no endless loading
    assert bot.telegram.edited_texts() == [bot.t.t("deletedata.failed", "en")]
    # The record still exists, so the way to try again is the menu button.
    assert _buttons(_last_markup(bot.telegram.edit_message_text)) == [
        (bot.t.t("menu.back", "en"), "menu:main")
    ]
    assert bot.t.t("errors.generic", "en") not in _all_texts(bot)
    assert "Data deletion failed: RuntimeError" in caplog.text
    assert PRIVATE_TEXT not in caplog.text
    assert str(USER_ID) not in caplog.text
    # The used nonce is void; a new request works once the database is back.
    bot.run(bot.press(confirm))
    assert bot.users.get(USER_ID) is not None
    bot.run(bot.press(_ask(bot)))
    assert bot.users.get(USER_ID) is None


@pytest.mark.parametrize(
    "error", [TimedOut(), NetworkError("down"), BadRequest("Message to edit not found")]
)
def test_edit_failure_after_deletion_still_reports_success(bot: Bot, error: Exception) -> None:
    _registered(bot, "it")
    confirm = _ask(bot)
    bot.telegram.edit_message_text.side_effect = error

    bot.run(bot.press(confirm))

    assert bot.users.get(USER_ID) is None
    # Sent as a new message instead; never "failed" and never the generic error.
    assert bot.telegram.sent_texts()[-1] == bot.t.t("deletedata.done", "it")
    texts = _all_texts(bot)
    assert bot.t.t("deletedata.failed", "it") not in texts
    assert bot.t.t("errors.generic", "it") not in texts


def test_edit_and_resend_failure_after_deletion_raises_no_error_reply(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    _registered(bot, "fr")
    confirm = _ask(bot)
    bot.telegram.send_message.reset_mock()  # forget the prompt itself
    bot.telegram.edit_message_text.side_effect = TimedOut()
    bot.telegram.send_message.side_effect = NetworkError(PRIVATE_TEXT)

    with caplog.at_level(logging.DEBUG):
        bot.run(bot.press(confirm))

    assert bot.users.get(USER_ID) is None
    assert "Bot handler failed" not in caplog.text  # the global error handler not reached
    assert "Could not send the deletion result: NetworkError" in caplog.text
    assert PRIVATE_TEXT not in caplog.text
    # Only the one failed attempt at the result; no generic error message attempted.
    assert bot.telegram.send_message.await_count == 1


def test_callback_answer_failure_does_not_stop_deletion(bot: Bot) -> None:
    _registered(bot)
    confirm = _ask(bot)
    bot.telegram.answer_callback_query.side_effect = TimedOut()

    bot.run(bot.press(confirm))

    assert bot.users.get(USER_ID) is None
    assert bot.telegram.edited_texts() == [bot.t.t("deletedata.done", "fr")]


def test_storage_failure_before_deletion_answers_callback_and_deletes_nothing(bot: Bot) -> None:
    _registered(bot, "en")
    confirm = _ask(bot)
    with patch.object(UsersService, "get", side_effect=RuntimeError("db down")):
        bot.run(bot.press(confirm, language_code="en"))

    assert bot.users.get(USER_ID) is not None
    assert bot.telegram.answer_callback_query.await_count >= 1
    assert bot.telegram.sent_texts()[-1] == bot.t.t("errors.generic", "en")


def test_error_in_any_button_handler_answers_the_callback(bot: Bot) -> None:
    _registered(bot, "de")
    with patch.object(UsersService, "get", side_effect=RuntimeError("db down")):
        bot.run(bot.press("menu:settings", language_code="de"))

    assert bot.telegram.answer_callback_query.await_count == 1
    assert bot.telegram.sent_texts() == [bot.t.t("errors.generic", "de")]


# --- logs and constants -----------------------------------------------------------------


def test_callback_constants_are_valid() -> None:
    confirm = f"{callbacks.DELETE_CONFIRM}.{'A' * 22}"
    for value in (callbacks.DELETE_ASK, callbacks.DELETE_CANCEL, confirm):
        assert callbacks.decode(callbacks.encode(callbacks.DELETE, value)) == ("deletedata", value)


@pytest.mark.usefixtures("library_loggers_as_in_production")
def test_deletion_logs_contain_no_user_data(bot: Bot) -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretMaskingFilter([TOKEN]))
    root = logging.getLogger()
    saved = {name: logging.getLogger(name).level for name in ("",)}
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        _registered(bot, "fr")
        confirm = _ask(bot)
        bot.run(bot.press(confirm), bot.press(confirm), bot.press("menu:main"))
    finally:
        root.removeHandler(handler)
        for name, level in saved.items():
            logging.getLogger(name).setLevel(level)

    output = stream.getvalue()
    assert "User data deleted on request" in output
    for leaked in (TOKEN, USER_NAME, str(USER_ID), confirm.split(".", 1)[1]):
        assert leaked not in output
