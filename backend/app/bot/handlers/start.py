"""``/start``: registers the user (``UsersService``) and greets them.

With the Mini App button everybody gets the same: a short greeting and one
button that opens the app. No questions: the language is the one the user chose by hand,
else Telegram's own, the same as in the app (``UsersService``).

Without it (the app is not declared ready or has no URL):

* First contact: greeting, short introduction and the language picker (the language
  was guessed from Telegram's ``language_code``; the user confirms or changes it).
* Returning user: greeting and the main menu.
"""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from app.bot import keyboards
from app.bot.handlers.common import register_user, reply
from app.bot.handlers.menu import main_menu_markup, miniapp_button_shown
from app.bot.services import get_services


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    registered = await register_user(update, context)
    if registered is None or message is None:
        return
    profile, created = registered
    services = get_services(context)
    t = services.translator
    lang = profile.language

    url = services.miniapp_url
    if url is not None and miniapp_button_shown(services):
        text = "\n\n".join([t.t("welcome.greeting", lang), t.t("welcome.intro_app", lang)])
        await reply(message, text, keyboards.open_app_keyboard(t, lang, url))
        return

    if created:
        text = "\n\n".join(
            [
                t.t("welcome.greeting", lang),
                t.t("welcome.intro", lang),
                t.t("welcome.choose_language", lang),
            ]
        )
        await message.reply_text(text, reply_markup=keyboards.language_keyboard(t, lang))
        return

    text = "\n\n".join([t.t("welcome.greeting", lang), t.t("menu.title", lang)])
    await reply(message, text, main_menu_markup(services, lang))
