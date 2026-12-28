"""One language for the bot's greeting and the Mini App.

The bot's real handlers and the real API share one storage here: ``/start`` goes through the
bot, opening the app through signed ``initData``, a choice through ``PATCH /api/v1/me``.
Priority: the user's own choice, else Telegram's ``language_code``, else English.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from tests.test_auth_api import init_data, make_client
from tests.test_bot_menu import USER_ID, Bot, make_bot


class Interfaces:
    def __init__(self, bot: Bot, client: TestClient) -> None:
        self.bot = bot
        self.client = client

    def start(self, telegram: str | None) -> str:
        """Sends ``/start``; the language of the greeting and its button."""
        self.bot.run(self.bot.message("/start", language_code=telegram))
        text = self.bot.telegram.sent_texts()[-1]
        markup = self.bot.telegram.send_message.await_args.kwargs["reply_markup"]
        t = self.bot.t
        [language] = [
            code
            for code in ("ru", "en", "de", "fr", "it")
            if text == f"{t.t('welcome.greeting', code)}\n\n{t.t('welcome.intro_app', code)}"
        ]
        assert markup.inline_keyboard[0][0].text == t.t("menu.open_miniapp", language)
        return language

    def open_app(self, telegram: str | None) -> dict[str, str]:
        """Opens the Mini App; the headers of its session."""
        user = {"id": USER_ID} | ({} if telegram is None else {"language_code": telegram})
        answer = self.client.post("/api/v1/auth/telegram", json={"init_data": init_data(user=user)})
        return {"Authorization": f"Bearer {answer.json()['access_token']}"}

    def app(self, telegram: str | None) -> str:
        """The language the Mini App opens in."""
        me = self.client.get("/api/v1/me", headers=self.open_app(telegram))
        language: str = me.json()["language"]
        return language

    def choose_in_app(self, telegram: str | None, language: str) -> None:
        answer = self.client.patch(
            "/api/v1/me", headers=self.open_app(telegram), json={"language": language}
        )
        assert answer.status_code == 200


@pytest.fixture
def both(settings: Settings) -> Iterator[Interfaces]:
    with (
        make_bot("https://app.example.test/", miniapp_ready=True) as bot,
        make_client(settings, bot.users) as client,
    ):
        yield Interfaces(bot, client)


@pytest.mark.parametrize("code", ["de", "fr", "it", "ru", "en"])
def test_new_user_gets_telegrams_language(both: Interfaces, code: str) -> None:
    assert (both.start(code), both.app(code)) == (code, code)


def test_english_chosen_by_hand_wins_over_russian_telegram(both: Interfaces) -> None:
    assert (both.start("ru"), both.app("ru")) == ("ru", "ru")
    both.choose_in_app("ru", "en")
    assert (both.start("ru"), both.app("ru")) == ("en", "en")


def test_german_changed_to_english_by_hand(both: Interfaces) -> None:
    assert (both.start("de"), both.app("de")) == ("de", "de")
    both.choose_in_app("de", "en")
    assert (both.app("de"), both.start("de")) == ("en", "en")


def test_repeated_start_keeps_the_choice(both: Interfaces) -> None:
    both.start("ru")
    both.choose_in_app("ru", "it")
    assert [both.start(code) for code in ("ru", "ru", "de", None)] == ["it"] * 4
    assert both.app("ru") == "it"
    both.choose_in_app("ru", "fr")  # can be changed at any time
    assert (both.start("ru"), both.app("ru")) == ("fr", "fr")


@pytest.mark.parametrize("code", [None, "", "pt-BR", "uk", "zh-hans"])
def test_missing_or_unsupported_language(both: Interfaces, code: str | None) -> None:
    assert (both.start(code), both.app(code)) == ("en", "en")
    both.choose_in_app(code, "de")
    assert (both.start(code), both.app(code)) == ("de", "de")


def test_a_choice_in_the_bot_counts_in_the_app(both: Interfaces) -> None:
    both.start("ru")
    both.bot.run(both.bot.press("lang:en", language_code="ru"))
    assert (both.app("ru"), both.start("ru")) == ("en", "en")


def test_reading_the_profile_writes_nothing(both: Interfaces) -> None:
    both.start("de")
    headers = both.open_app("de")
    before = both.bot.users.get(USER_ID)
    for _ in range(3):
        both.client.get("/api/v1/me", headers=headers)
    assert both.bot.users.get(USER_ID) == before
