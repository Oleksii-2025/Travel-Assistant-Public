"""Where open search dialogs keep their draft: one entry per Telegram user, in memory.

The drafts live in the application's existing ``bot_data`` (a plain ``dict`` of
python-telegram-bot, no persistence configured) under one key, as
``{telegram_user_id: draft}``. Not in ``user_data``: python-telegram-bot creates a
``user_data`` entry on every read and keeps it until restart (and ``drop_user_data``
would only move the id to an internal set that is never emptied without persistence).
Here an entry exists exactly while the user's search is open:

* reading never creates anything;
* ``store_draft`` is called once a search has actually started;
* ``drop_draft`` removes the entry, so no Telegram id is left behind.

Updates are processed one at a time and time-out jobs run in the same event loop, so
these plain ``dict`` operations need no lock.
"""

from __future__ import annotations

from typing import Any, Final

from telegram.ext import ContextTypes

SEARCH_DRAFTS_KEY: Final = "travel_assistant.search_drafts"


def _store(context: ContextTypes.DEFAULT_TYPE) -> dict[int, Any] | None:
    store = context.application.bot_data.get(SEARCH_DRAFTS_KEY)
    return store if isinstance(store, dict) else None


def get_draft(context: ContextTypes.DEFAULT_TYPE, user_id: int | None) -> Any:
    """The draft of ``user_id``, or ``None``; never creates an entry."""
    store = _store(context)
    if store is None or user_id is None:
        return None
    return store.get(user_id)


def store_draft(context: ContextTypes.DEFAULT_TYPE, user_id: int, draft: object) -> None:
    """Keep ``draft`` as the open search of ``user_id`` (replacing any older one)."""
    context.application.bot_data.setdefault(SEARCH_DRAFTS_KEY, {})[user_id] = draft


def drop_draft(context: ContextTypes.DEFAULT_TYPE, user_id: int | None) -> Any:
    """Remove and return the draft of ``user_id`` (``None`` if there was none)."""
    store = _store(context)
    if store is None or user_id is None:
        return None
    return store.pop(user_id, None)
