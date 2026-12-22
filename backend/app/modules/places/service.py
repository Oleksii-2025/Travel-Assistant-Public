"""``PlacesService``: localized lookup in the local places catalog. Only available places
are returned (see ``Place.is_available``).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

from app.modules.places.catalog import Catalog, load_catalog
from app.modules.places.models import (
    DISPLAY_FALLBACK,
    SWISS_DEPARTURE_ORDER,
    LocalizedPlace,
    Place,
    PlaceKind,
)

MAX_RESULTS: Final = 20  # bound on one lookup; callers may show fewer

PROJECT_SEARCH_ALIASES: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {"GVA": ("Женева",)}
)
MIN_WORD_QUERY: Final = 3  # shorter queries match only codes, names and aliases exactly
_IATA: Final = re.compile(r"^[A-Z]{3}$")
_NOT_WORD: Final = re.compile(r"[^\w]+|_+")


def normalize(text: str) -> str:
    """Lower-case text without diacritics, punctuation or repeated spaces.

    ``ё`` becomes ``е`` (and ``й`` becomes ``и``) like every other letter with a
    diacritic; the same function is applied to queries and catalog strings.
    """
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(_NOT_WORD.sub(" ", stripped.casefold()).split())


@dataclass(frozen=True)
class _Entry:
    place: Place
    texts: frozenset[str]  # normalized names and aliases
    words: tuple[tuple[str, ...], ...]


class PlacesService:
    def __init__(self, catalog: Catalog) -> None:
        self._catalog = catalog
        self._entries: dict[str, _Entry] = {}
        for place in catalog.places:
            if not place.is_available:
                continue
            texts = frozenset(filter(None, (normalize(t) for t in _all_texts(place))))
            self._entries[place.code] = _Entry(
                place, texts, tuple(tuple(t.split()) for t in sorted(texts))
            )

    @classmethod
    def from_file(cls, path: Path | None = None) -> PlacesService:
        """Load the catalog (``CatalogError`` if it cannot be used)."""
        return cls(load_catalog(path))

    @property
    def catalog(self) -> Catalog:
        return self._catalog

    # --- lookups ------------------------------------------------------------------------

    def swiss_airports(self, language: str) -> list[LocalizedPlace]:
        """The Swiss departure airports offered to users, in the approved order.

        ``SWISS_DEPARTURE_ORDER`` (ZRH, GVA, BSL); an offered airport not listed there
        (none in the current catalog) would follow, by code — never a random order.
        """
        offered = [e.place for e in self._entries.values() if e.place.swiss_offered]

        def position(place: Place) -> tuple[int, str]:
            if place.code in SWISS_DEPARTURE_ORDER:
                return SWISS_DEPARTURE_ORDER.index(place.code), place.code
            return len(SWISS_DEPARTURE_ORDER), place.code

        return [localize(place, language) for place in sorted(offered, key=position)]

    def get(self, code: str, language: str) -> LocalizedPlace | None:
        """The available place with this IATA code, or ``None``."""
        if not isinstance(code, str):
            return None
        entry = self._entries.get(code.strip().upper())
        return localize(entry.place, language) if entry else None

    def airport_city(self, code: str) -> str | None:
        """The city code the catalog links this airport to; ``None`` when it has no such
        link, for a city and for an unknown code."""
        entry = self._entries.get(code)
        if entry is None or entry.place.kind is not PlaceKind.AIRPORT:
            return None
        return entry.place.city_code

    def city_airports(self, code: str, language: str) -> list[LocalizedPlace]:
        """The available airports linked to a city (empty for anything else)."""
        entry = self._entries.get(code.strip().upper()) if isinstance(code, str) else None
        if entry is None or entry.place.kind is not PlaceKind.CITY:
            return []
        return [localize(p, language) for p in self._linked_airports(entry.place)]

    def find(
        self,
        query: str,
        language: str,
        *,
        limit: int = MAX_RESULTS,
        kind: PlaceKind | None = None,
    ) -> list[LocalizedPlace]:
        """Places matching ``query`` (see the module docstring), at most ``limit``.

        ``kind`` keeps only cities or only airports; it is applied before ``limit``, so
        the result is not cut short by places of the other kind. With ``kind=airport``,
        the airports linked to a matching city stay in the result.
        """
        if not isinstance(query, str) or limit <= 0:
            return []
        normalized = normalize(query)
        if not normalized:
            return []
        ranks: dict[str, int] = {}
        code = normalized.upper()
        if _IATA.match(code) and code in self._entries:
            ranks[code] = 0
        words = tuple(normalized.split())
        word_search = len(normalized) >= MIN_WORD_QUERY
        for place_code, entry in self._entries.items():
            if place_code in ranks:
                continue
            if normalized in entry.texts:
                ranks[place_code] = 1
            elif word_search and any(_contains(w, words) for w in entry.words):
                ranks[place_code] = 2

        def order(place_code: str) -> tuple[int, int, str]:
            kind = self._entries[place_code].place.kind
            return ranks[place_code], 0 if kind is PlaceKind.CITY else 1, place_code

        results: list[Place] = []
        seen: set[str] = set()
        for place_code in sorted(ranks, key=order):
            place = self._entries[place_code].place
            for item in (place, *self._linked_airports(place)):
                if kind is not None and item.kind is not kind:
                    continue
                if item.code not in seen:
                    seen.add(item.code)
                    results.append(item)
        return [localize(place, language) for place in results[:limit]]

    def _linked_airports(self, place: Place) -> Iterable[Place]:
        if place.kind is not PlaceKind.CITY:
            return ()
        return [self._entries[c].place for c in place.airports if c in self._entries]


def localize(place: Place, language: str) -> LocalizedPlace:
    """The place with the name for ``language`` (fallback:"""
    chain = (language, *DISPLAY_FALLBACK)
    display_lang = next(lang for lang in chain if lang in place.names)  # validated: non-empty
    name = place.names[display_lang]
    return LocalizedPlace(
        code=place.code,
        kind=place.kind,
        name=name,
        display_name=f"{name} ({place.code})",
        display_lang=display_lang,
        country=place.country,
        city_code=place.city_code,
        airports=place.airports,
    )


def _all_texts(place: Place) -> Iterable[str]:
    yield from place.names.values()
    for items in place.aliases.values():
        yield from items
    yield from PROJECT_SEARCH_ALIASES.get(place.code, ())


def _contains(haystack: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    """Whether ``needle`` occurs in ``haystack`` as consecutive whole words."""
    size = len(needle)
    return any(haystack[i : i + size] == needle for i in range(len(haystack) - size + 1))
