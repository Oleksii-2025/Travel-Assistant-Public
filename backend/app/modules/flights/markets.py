"""The Travelpayouts ``market`` of Travel Assistant.

**The project's one market is ``ch`` (Switzerland)** — ``PROJECT_MARKET``, the only value in
``ACCEPTED_MARKETS``. The service is aimed at users in Switzerland, and every request names
its market explicitly.

* The value still has to be configured explicitly (``TRAVELPAYOUTS_MARKET=ch``): there is
  no default, the code never fills it in, and an unset value means no flights service.
* Any other value — another valid market included — is refused: no fallback, no second
  market, never several at once.
* ``currency=chf`` is a separate request parameter (``schemas.API_CURRENCY``), not derived
  from the market.

Changing the market is a reviewed code change here, not only a configuration change.
"""

from __future__ import annotations

import re
from typing import Final

PROJECT_MARKET: Final = "ch"
ACCEPTED_MARKETS: Final[frozenset[str]] = frozenset({PROJECT_MARKET})

_MARKET: Final = re.compile(r"[a-z]{2}")


def is_accepted_market(value: object, accepted: frozenset[str] = ACCEPTED_MARKETS) -> bool:
    """``True`` only for a two-letter lower-case value from ``accepted``."""
    return isinstance(value, str) and _MARKET.fullmatch(value) is not None and value in accepted
