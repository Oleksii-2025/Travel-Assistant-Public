"""Approved alternative codes of a requested airport in ``month-matrix`` records.

One closed, directed table: the code sent in the request → the other codes accepted in a
record's ``origin`` or ``destination`` for that same code. Used only by the route step of
``normalize.py``; never by the request, the router, the places catalog, the cache key or the
search links, which keep the requested code. A record's codes are never rewritten.

Only codes of one physical airport are listed, never a city code and never another airport
of the same city. The one entry, by project decision:

* ``BSL`` ← ``EAP``: EuroAirport Basel-Mulhouse-Freiburg. Both codes belong to the one
  Wikidata element Q156971 of the places catalog, so a record may carry either.

Not approved, so a mismatch: ``MLH`` for ``BSL`` (same airport, no decision yet), ``ROM`` or
``CIA`` for ``FCO`` (a city code / another airport), a city and its airports (``PAR`` and
``CDG``), and any code not written exactly (case, spaces, missing).
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

ROUTE_CODE_ALIASES: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {"BSL": frozenset({"EAP"})}
)


def is_alias(requested: str, received: object) -> bool:
    """``received`` is an approved alternative of ``requested`` (never the code itself)."""
    return isinstance(received, str) and received in ROUTE_CODE_ALIASES.get(requested, ())
