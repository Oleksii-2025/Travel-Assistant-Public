"""The bot's public texts in Telegram, in every language: ``python -m app.bot.descriptions``.

The description (shown in an empty chat, before ``/start``) and the short description
(profile page, shared links) are kept by Telegram, not sent by the bot. A text typed into
BotFather is a single one and is shown to everybody; only the Bot API takes one per
language. A user whose language has no text of its own sees the default one: English.

* without arguments: prints the texts; needs no token and no network;
* ``--current``: also reads what Telegram shows now; changes nothing;
* ``--apply``: prints the current texts, replaces them, reads them back.

The running bot never calls this: changing the public texts is a separate, deliberate step.
Exit codes: 0 done, 1 Telegram refused or shows something else, 2 configuration error.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from telegram import Bot
from telegram.error import TelegramError

from app.bot.application import MaskedTokenBot, quiet_library_loggers
from app.bot.services import TranslatorPort
from app.core.config import ConfigurationError, Feature, get_settings
from app.modules.i18n import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES, get_translator


@dataclass(frozen=True, slots=True)
class Texts:
    description: str
    short_description: str


def localized_texts(t: TranslatorPort) -> dict[str | None, Texts]:
    """The texts by ``language_code``; ``None`` is the default for all other languages."""

    def texts(language: str) -> Texts:
        return Texts(t.t("welcome.intro_app", language), t.t("bot.short_description", language))

    return {**{code: texts(code) for code in SUPPORTED_LANGUAGES}, None: texts(DEFAULT_LANGUAGE)}


async def read_texts(bot: Bot, language: str | None) -> Texts:
    description = await bot.get_my_description(language_code=language)
    short = await bot.get_my_short_description(language_code=language)
    return Texts(description.description, short.short_description)


async def write_texts(bot: Bot, language: str | None, texts: Texts) -> None:
    await bot.set_my_description(texts.description, language_code=language)
    await bot.set_my_short_description(texts.short_description, language_code=language)


def _show(title: str, texts: Texts) -> None:
    print(f"  {title}\n    description: {texts.description!r}")
    print(f"    short:       {texts.short_description!r}")


async def run(bot: Bot, wanted: dict[str | None, Texts], *, apply: bool) -> bool:
    """Show the texts of every language; with ``apply`` replace them and check the result.

    All are written, also those that look right already: Telegram may answer for a language
    with the default text, which is then replaced by another one.
    """
    async with bot:
        print(f"Bot: @{bot.username}")
        for language, texts in wanted.items():
            current = await read_texts(bot, language)
            _show(f"[{language or 'default'}] {'same' if current == texts else 'DIFFERS'}", current)
        if not apply:
            return True
        for language, texts in wanted.items():
            await write_texts(bot, language, texts)
        shown = {code: await read_texts(bot, code) for code in wanted}
    wrong = [code or "default" for code in wanted if shown[code] != wanted[code]]
    print(f"FAILED, Telegram shows another text: {', '.join(wrong)}" if wrong else "All replaced.")
    return not wrong


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.bot.descriptions")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--current", action="store_true", help="read Telegram's texts only")
    mode.add_argument("--apply", action="store_true", help="replace Telegram's texts")
    args = parser.parse_args(argv)
    if isinstance(sys.stdout, io.TextIOWrapper):  # a Windows console may not have every letter
        sys.stdout.reconfigure(encoding="utf-8")

    wanted = localized_texts(get_translator())
    if not (args.current or args.apply):
        for language, texts in wanted.items():
            _show(f"[{language or 'default'}]", texts)
        print("Nothing was sent to Telegram.")
        return 0

    try:
        settings = get_settings()
        settings.require(Feature.TELEGRAM_BOT)
    except ConfigurationError as exc:  # names the variable only
        print(f"Configuration error: {exc}. See .env.example.", file=sys.stderr)
        return 2
    token = settings.telegram_bot_token.get_secret_value() if settings.telegram_bot_token else ""
    quiet_library_loggers()
    try:
        return 0 if asyncio.run(run(MaskedTokenBot(token), wanted, apply=args.apply)) else 1
    except TelegramError as exc:  # the class only: the text may quote the request
        print(f"Telegram error: {type(exc).__name__}. It is safe to run again.", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
