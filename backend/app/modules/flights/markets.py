from __future__ import annotations

import re
from typing import Final

OBSERVED_MARKETS: Final[frozenset[str]] = frozenset({"at", "de", "fr", "it", "ru", "us"})

_MARKET: Final = re.compile(r"[a-z]{2}")


def is_accepted_market(value: object, accepted: frozenset[str] = OBSERVED_MARKETS) -> bool:
    """``True`` only for a two-letter lower-case value from ``accepted``."""
    return isinstance(value, str) and _MARKET.fullmatch(value) is not None and value in accepted
