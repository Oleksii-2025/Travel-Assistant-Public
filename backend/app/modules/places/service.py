"""``PlacesService``: localized lookup in the local places catalog. Search is deterministic.
The query and every searched text are normalized the same way (case, diacritics,
``ё``/``е``, punctuation, spaces; see ``search_text``) and names of all five languages are
searched whatever the interface language is. An airport is searched by its own names and by
the names of the cities it serves (``cities``). In this order of rank: 0. the query is the
IATA code of a place; 1. the query equals a name or alias, also with German digraphs
("Zuerich"); 2. the query's words appear, consecutively and as whole words, in a name or in
an alias of an airport, or the query equals an alias of a city the airport serves. Words
inside the aliases of cities do not count here: these are nicknames such as "New Amsterdam".
Only when nothing is found so far: 3. the same as 1 and 2 for Latin spellings of the Russian
names ("Parizh", "Stambul"), and words inside the aliases of a catalog city; 4. the query is
the beginning of a name ("Пари", "Stamb", "New Yo"), then 5. of a word inside a name. The
code of a catalog place that is not offered (BRN) is not matched this way. Ranks 2-5 need at
least ``MIN_WORD_QUERY`` characters. There is no other fuzzy matching. Results are ordered
by rank, then cities before airports, then code; a city is followed by its linked airports
(catalog links); every place appears once. Only available places are returned (see
``Place.is_available``). Each result is shown in one language: the user's, else English,
French, German, Italian — never translated, transliterated or invented; the city names and
spellings above are for search only, like ``PROJECT_SEARCH_ALIASES``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

from app.modules.places.catalog import Catalog, load_catalog
from app.modules.places.cities import CityTexts, load_city_texts
from app.modules.places.models import (
    DISPLAY_FALLBACK,
    SWISS_DEPARTURE_ORDER,
    LocalizedPlace,
    Place,
    PlaceKind,
)
from app.modules.places.search_text import fold, spellings, transliterations

MAX_RESULTS: Final = 20  # bound on one lookup; callers may show fewer

# It is searched in every interface language but never displayed: display_name /
# display_lang come from the catalog names. Do not add entries: names of cities belong to
# city_names.json.
PROJECT_SEARCH_ALIASES: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {"GVA": ("Женева",)}
)
MIN_WORD_QUERY: Final = 3  # shorter queries match only codes, names and aliases exactly
_IATA: Final = re.compile(r"^[A-Z]{3}$")

_Words = tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class _Entry:
    place: Place
    texts: frozenset[str]  # normalized names and aliases, matched as a whole
    words: _Words  # names (and an airport's own aliases) split into words
    nicknames: frozenset[str]  # aliases of the served cities, matched as a whole
    latin_texts: frozenset[str]  # Latin spellings of the Russian ones of all the above
    more_words: _Words  # Latin spellings of ``words``; a city's aliases


class PlacesService:
    def __init__(self, catalog: Catalog, cities: Mapping[str, CityTexts] | None = None) -> None:
        self._catalog = catalog
        self._entries: dict[str, _Entry] = {}
        for place in catalog.places:
            if not place.is_available:
                continue
            self._entries[place.code] = _entry(place, (cities or {}).get(place.code))

    @classmethod
    def from_file(cls, path: Path | None = None) -> PlacesService:
        """Load the catalog (``CatalogError`` if it cannot be used)."""
        return cls(load_catalog(path), load_city_texts())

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
        normalized = fold(query)
        if not normalized:
            return []
        ranks: dict[str, int] = {}
        code = normalized.upper()
        if _IATA.match(code) and code in self._entries:
            ranks[code] = 0
        # A known code that is not offered (BRN) is no beginning of another place's name.
        self._rank(ranks, normalized, approximate=code not in self._catalog.by_code)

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

    def _rank(self, ranks: dict[str, int], query: str, *, approximate: bool) -> None:
        words = tuple(query.split())
        long_enough = len(query) >= MIN_WORD_QUERY
        for code, entry in self._entries.items():
            if query in entry.texts:
                ranks.setdefault(code, 1)
            elif query in entry.nicknames or (
                long_enough and any(_contains(w, words) for w in entry.words)
            ):
                ranks.setdefault(code, 2)
        if ranks or not long_enough or not approximate:
            return
        for code, entry in self._entries.items():
            if query in entry.latin_texts or any(_contains(w, words) for w in entry.more_words):
                ranks[code] = 3
        if ranks:
            return
        for code, entry in self._entries.items():
            texts = (*entry.words, *entry.more_words)
            if any(_begins(w, words) for w in texts):
                ranks[code] = 4
            elif any(_begins(w[i:], words) for w in texts for i in range(1, len(w))):
                ranks[code] = 5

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


def _entry(place: Place, cities: CityTexts | None) -> _Entry:
    """The searchable texts of a place: its own and those of the cities it serves."""
    names = set(place.names.values())
    aliases = {alias for items in place.aliases.values() for alias in items}
    aliases.update(PROJECT_SEARCH_ALIASES.get(place.code, ()))
    is_airport = place.kind is PlaceKind.AIRPORT
    city_names = cities.names if cities else frozenset()
    nicknames = cities.aliases if cities else frozenset()
    by_words = names | city_names | (aliases if is_airport else set())
    texts = names | aliases | city_names
    more = _forms(transliterations, by_words)
    if not is_airport:
        more |= _forms(spellings, aliases)
    return _Entry(
        place,
        texts=_forms(spellings, texts),
        words=_split(_forms(spellings, by_words)),
        nicknames=_forms(spellings, nicknames),
        latin_texts=_forms(transliterations, texts | nicknames),
        more_words=_split(more),
    )


def _forms(form: Callable[[str], frozenset[str]], texts: Iterable[str]) -> frozenset[str]:
    return frozenset(item for text in texts for item in form(text))


def _split(texts: Iterable[str]) -> _Words:
    return tuple(tuple(text.split()) for text in sorted(texts))


def _contains(haystack: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    """Whether ``needle`` occurs in ``haystack`` as consecutive whole words."""
    size = len(needle)
    return any(haystack[i : i + size] == needle for i in range(len(haystack) - size + 1))


def _begins(text: tuple[str, ...], query: tuple[str, ...]) -> bool:
    """Whether ``text`` starts with ``query``, whose last word may be incomplete."""
    size = len(query)
    return (
        len(text) >= size
        and text[: size - 1] == query[:-1]
        and text[size - 1].startswith(query[-1])
    )
