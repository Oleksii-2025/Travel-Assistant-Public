"""``/start``: registers the user (``UsersService``) and greets them. First contact:
greeting, short introduction and the language picker (the language was guessed from
Telegram's ``language_code``; the user confirms or changes it).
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

    if created:
        intro = "welcome.intro_app" if miniapp_button_shown(services) else "welcome.intro"
        text = "\n\n".join(
            [
                t.t("welcome.greeting", lang),
                t.t(intro, lang),
                t.t("welcome.choose_language", lang),
            ]
        )
        await message.reply_text(text, reply_markup=keyboards.language_keyboard(t, lang))
        return

    text = "\n\n".join([t.t("welcome.greeting", lang), t.t("menu.title", lang)])
    await reply(message, text, main_menu_markup(services, lang))
