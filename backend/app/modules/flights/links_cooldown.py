"""The quiet time after a failure of the Links API that the next search would only repeat.

One per ``PartnerLinksService``, so per Travelpayouts project, in the memory of this process:
a refused token stays refused until it is corrected (which needs a restart), an outage may be
short. While it lasts nothing is sent and no budget slot is taken; cached links are still
answered and the user gets the plain Aviasales link at once instead of waiting for another
timeout. It is neither the request budget nor the pause after a 429: those are shared between
processes in PostgreSQL (``links_budget``).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Final

from app.core.errors import ProviderError, ProviderUnavailable
from app.modules.flights.links_client import (
    PROVIDER,
    LinksAuthError,
    LinksConnectionError,
    LinksServerError,
    LinksTimeout,
)

AUTH_COOLDOWN: Final = 15 * 60.0  # seconds after 401 / 403 (project choice)
OUTAGE_COOLDOWN: Final = 60.0  # seconds after 5xx, a timeout or a network failure


class LinksCooldown:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._until: float | None = None

    def check(self) -> None:
        """``ProviderUnavailable`` (``links_cooldown``) while the quiet time lasts."""
        if self._until is not None and self._clock() < self._until:
            raise ProviderUnavailable(PROVIDER, "links_cooldown")

    def after(self, failure: ProviderError) -> None:
        """Starts the quiet time that ``failure`` calls for, if any."""
        if isinstance(failure, LinksAuthError):
            self._until = self._clock() + AUTH_COOLDOWN
        elif isinstance(failure, (LinksServerError, LinksTimeout, LinksConnectionError)):
            self._until = self._clock() + OUTAGE_COOLDOWN
