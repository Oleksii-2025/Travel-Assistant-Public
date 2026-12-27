"""The bot's public texts per language (``app.bot.descriptions``). No network: a fake bot."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from telegram.constants import BotDescriptionLimit
from telegram.error import TimedOut

from app.bot import descriptions
from app.bot.descriptions import Texts, localized_texts, main, run
from app.modules.i18n import SUPPORTED_LANGUAGES, get_translator
from tests.fakes import FAKE_SECRETS

WANTED = localized_texts(get_translator())
OLD = Texts("Старое описание", "Старое")


class FakeBot:
    """Like Telegram: a language without its own text is answered with the default one."""

    username = "fake_bot"

    def __init__(self, default: Texts = OLD, *, frozen: bool = False) -> None:
        self.long: dict[str | None, str] = {None: default.description}
        self.short: dict[str | None, str] = {None: default.short_description}
        self.frozen = frozen
        self.writes = 0

    async def __aenter__(self) -> FakeBot:
        return self

    async def __aexit__(self, *_: object) -> None: ...

    async def get_my_description(self, language_code: str | None) -> Any:
        return SimpleNamespace(description=self.long.get(language_code) or self.long[None])

    async def get_my_short_description(self, language_code: str | None) -> Any:
        return SimpleNamespace(short_description=self.short.get(language_code) or self.short[None])

    async def set_my_description(self, text: str, language_code: str | None) -> None:
        self._write(self.long, language_code, text)

    async def set_my_short_description(self, text: str, language_code: str | None) -> None:
        self._write(self.short, language_code, text)

    def _write(self, store: dict[str | None, str], code: str | None, text: str) -> None:
        self.writes += 1
        if not self.frozen:
            store[code] = text


def test_every_language_has_its_own_texts_and_the_default_is_english() -> None:
    assert set(WANTED) == {*SUPPORTED_LANGUAGES, None}
    assert WANTED[None] == WANTED["en"]
    assert len({WANTED[code] for code in SUPPORTED_LANGUAGES}) == len(SUPPORTED_LANGUAGES)
    for texts in WANTED.values():
        assert 0 < len(texts.description) <= BotDescriptionLimit.MAX_DESCRIPTION_LENGTH
        assert 0 < len(texts.short_description) <= BotDescriptionLimit.MAX_SHORT_DESCRIPTION_LENGTH


@pytest.mark.parametrize("default", [OLD, WANTED["ru"]], ids=["other", "same-as-russian"])
def test_apply_replaces_every_language(default: Texts, capsys: pytest.CaptureFixture[str]) -> None:
    bot = FakeBot(default)
    assert asyncio.run(run(bot, WANTED, apply=True))  # type: ignore[arg-type]
    assert bot.long == {code: texts.description for code, texts in WANTED.items()}
    assert bot.short == {code: texts.short_description for code, texts in WANTED.items()}
    assert default.description in capsys.readouterr().out  # the old text stays on the screen


def test_current_changes_nothing() -> None:
    bot = FakeBot()
    assert asyncio.run(run(bot, WANTED, apply=False))  # type: ignore[arg-type]
    assert bot.writes == 0


def test_apply_reports_texts_that_did_not_change(capsys: pytest.CaptureFixture[str]) -> None:
    assert not asyncio.run(run(FakeBot(frozen=True), WANTED, apply=True))  # type: ignore[arg-type]
    assert "FAILED" in capsys.readouterr().out


def test_without_arguments_only_prints(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(descriptions, "MaskedTokenBot", None)  # would fail if used
    assert main([]) == 0
    out = capsys.readouterr().out
    assert WANTED["fr"].short_description in out and "Nothing was sent" in out


def test_missing_token_and_telegram_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--current"]) == 2
    assert "TELEGRAM_BOT_TOKEN" in capsys.readouterr().err

    async def refuse(*_: object, **__: object) -> bool:
        raise TimedOut(FAKE_SECRETS["telegram_bot_token"])

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", FAKE_SECRETS["telegram_bot_token"])
    descriptions.get_settings.cache_clear()
    monkeypatch.setattr(descriptions, "run", refuse)
    assert main(["--apply"]) == 1
    captured = capsys.readouterr()
    assert "TimedOut" in captured.err
    assert FAKE_SECRETS["telegram_bot_token"] not in captured.out + captured.err
