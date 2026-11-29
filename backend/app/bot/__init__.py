"""Telegram bot (python-telegram-bot 22.x, long polling).

Lives inside the backend package so it can call module services directly;
it is a thin layer without business logic of its
own. Entry point: ``python -m app.bot``. The bot token is read from settings only
when the bot starts (``settings.require(Feature.TELEGRAM_BOT)``).

Importing this package needs no token and opens no connections.
"""
