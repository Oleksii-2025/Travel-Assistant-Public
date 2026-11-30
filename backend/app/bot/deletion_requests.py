"""Pending ``/deletedata`` confirmations: server-side, one-time, short-lived.

The confirm button carries only a random nonce (``secrets.token_urlsafe``, 128 bits):
no Telegram id, no time, nothing personal. What the nonce means lives here, in the
bot process's memory:

* it belongs to one Telegram user and one user record (``users.id``) — a record
  created later (after deletion and ``/start``) has another id and is never matched;
* it is valid for ``ttl`` (10 minutes) by the server's monotonic clock — nothing the
  client sends decides whether it is still fresh;
* it is used at most once (``consume`` removes it before anything is deleted);
* a user has at most one pending request: asking again or cancelling invalidates the
  previous nonce.

No Redis or database: python-telegram-bot processes updates one at a time here (no
``concurrent_updates``), and a restart simply drops all pending requests (fail-safe:
an old button then deletes nothing). Expired entries are purged on every call.
"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

CONFIRMATION_TTL: Final = timedelta(minutes=10)
NONCE_BYTES: Final = 16  # 128 bits -> 22 URL-safe characters
NONCE_PATTERN: Final = re.compile(r"^[A-Za-z0-9_-]{22}$")


@dataclass(frozen=True)
class PendingDeletion:
    telegram_user_id: int
    record_id: int  # users.id of the record the user was asked about
    expires_at: float  # monotonic seconds


class DeletionRequests:
    def __init__(
        self,
        *,
        ttl: timedelta = CONFIRMATION_TTL,
        clock: Callable[[], float] = time.monotonic,
        new_nonce: Callable[[], str] = lambda: secrets.token_urlsafe(NONCE_BYTES),
    ) -> None:
        self._ttl = ttl.total_seconds()
        self._clock = clock
        self._new_nonce = new_nonce
        self._by_nonce: dict[str, PendingDeletion] = {}
        self._by_user: dict[int, str] = {}

    def create(self, telegram_user_id: int, record_id: int) -> str:
        """A new nonce for this user and record; any previous one of the user is void."""
        self._purge()
        self.cancel(telegram_user_id)
        nonce = self._new_nonce()
        while nonce in self._by_nonce:  # pragma: no cover - 128-bit collision
            nonce = self._new_nonce()
        self._by_nonce[nonce] = PendingDeletion(
            telegram_user_id, record_id, self._clock() + self._ttl
        )
        self._by_user[telegram_user_id] = nonce
        return nonce

    def cancel(self, telegram_user_id: int) -> None:
        nonce = self._by_user.pop(telegram_user_id, None)
        if nonce is not None:
            self._by_nonce.pop(nonce, None)

    def consume(self, nonce: str, telegram_user_id: int) -> PendingDeletion | None:
        """The pending request if ``nonce`` is valid for this user; it is then void.

        Another user's nonce is not consumed (and not revealed): it stays valid for
        its owner. Unknown, used, cancelled, replaced and expired nonces give ``None``.
        """
        self._purge()
        pending = self._by_nonce.get(nonce)
        if pending is None or pending.telegram_user_id != telegram_user_id:
            return None
        del self._by_nonce[nonce]
        self._by_user.pop(telegram_user_id, None)
        return pending

    def __len__(self) -> int:
        return len(self._by_nonce)

    def _purge(self) -> None:
        now = self._clock()
        for nonce, pending in list(self._by_nonce.items()):
            if pending.expires_at <= now:
                del self._by_nonce[nonce]
                if self._by_user.get(pending.telegram_user_id) == nonce:
                    del self._by_user[pending.telegram_user_id]
