"""``PlacesService``: localized lookup in the local places catalog.

Search is deterministic. The query and every searched text are normalized the same way
(case, diacritics, ``ё``/``е``, punctuation, spaces; see ``search_text``) and names of all
five languages are searched whatever the interface language is. An airport is searched by
its own names and by the names of the cities it serves (``cities``). In this order of rank:

0. the query is the IATA code of a place;
1. the query equals a name or alias, also with German digraphs ("Zuerich");
2. the query's words appear, consecutively and as whole words, in a name or in an alias
   of an airport, or the query equals an alias of a city the airport serves. Words inside
   the aliases of cities do not count here: these are nicknames such as "New Amsterdam".

Only when nothing is found so far:

3. the same as 1 and 2 for Latin spellings of the Russian names ("Parizh", "Stambul"),
   and words inside the aliases of a catalog city;
4. the query is the beginning of a name ("Пари", "Stamb", "New Yo"), then
5. of a word inside a name.

The code of a catalog place that is not offered (BRN) is not matched this way. Ranks 2-5
need at least ``MIN_WORD_QUERY`` characters. There is no other fuzzy matching.

With ``kind=city`` the cities themselves are searched the same way: the catalog's and the
listed ones of ``cities``. A city is also found by the code of any of its airports. A city
that the catalog has no code for gets the code of its only airport (Zurich: ZRH); with
several airports (New York: EWR, JFK, LGA) its ``code`` is empty — nothing is invented, one
of ``airports`` has to be chosen.

Results are ordered by rank, then cities before airports, then code; a city is followed
by its linked airports (catalog links); every place appears once. Only available places
are returned (see ``Place.is_available``). Each result is shown in one language: the
user's, else English, French, German, Italian — never translated, transliterated or
invented; the city names and spellings above are for search only, like
``PROJECT_SEARCH_ALIASES``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

from app.modules.places.catalog import Catalog, load_catalog
from app.modules.places.cities import City, load_cities
from app.modules.places.models import (
    DISPLAY_FALLBACK,
    SWISS_DEPARTURE_ORDER,
    LocalizedPlace,
    Place,
    PlaceKind,
)
from app.modules.places.search_text import fold, spellings, transliterations

MAX_RESULTS: Final = 20  # bound on one lookup; callers may show fewer

# Search-only aliases approved one by one by the project, outside places.json.
# Project decision, made before the city names existed: places.json has no Russian
# "Женева" for GVA (only "Женевский международный аэропорт"). It is searched in every
# interface language but never displayed: display_name / display_lang come from the catalog
# names. Do not add entries: names of cities belong to city_names.json.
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
    def __init__(self, catalog: Catalog, cities: Iterable[City] = ()) -> None:
        self._catalog = catalog
        self._entries: dict[str, _Entry] = {}
        cities = tuple(cities)
        served: dict[str, list[City]] = {}
        for city in cities:
            for code in city.airports:
                served.setdefault(code, []).append(city)
        for place in catalog.places:
            if not place.is_available:
                continue
            self._entries[place.code] = _entry(place, served.get(place.code, ()))
        self._cities = self._city_entries(cities)

    @classmethod
    def from_file(cls, path: Path | None = None) -> PlacesService:
        """Load the catalog (``CatalogError`` if it cannot be used)."""
        return cls(load_catalog(path), load_cities())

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
        the airports linked to a matching city stay in the result. With
        ``kind=city`` the result also has cities that are not catalog places of their own.
        """
        if not isinstance(query, str) or limit <= 0:
            return []
        normalized = fold(query)
        if not normalized:
            return []
        if kind is PlaceKind.CITY:
            return self._find_cities(normalized, language, limit)
        ranks: dict[str, int] = {}
        code = normalized.upper()
        if _IATA.match(code) and code in self._entries:
            ranks[code] = 0
        # A known code that is not offered (BRN) is no beginning of another place's name.
        _rank(self._entries, ranks, normalized, approximate=code not in self._catalog.by_code)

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

    def _city_entries(self, cities: Iterable[City]) -> dict[str, _Entry]:
        """The cities offered with ``kind=city``, by catalog code or Wikidata item."""
        entries = {c: e for c, e in self._entries.items() if e.place.kind is PlaceKind.CITY}
        for city in cities:
            codes = [code for code in city.airports if code in self._entries]
            # An airport the catalog links to another city (DCA: Washington) is left to it
            # when this city (Baltimore) has one of its own.
            free = [code for code in codes if self._entries[code].place.city_code is None]
            codes = free or codes
            if not city.listed or not codes:
                continue
            place = Place(
                code=codes[0] if len(codes) == 1 else "",
                kind=PlaceKind.CITY,
                country=city.country,
                category="destination_city",
                names=city.names,
                airports=tuple(codes),
            )
            entries[city.id] = _entry(place, (city,))
        return entries

    def _find_cities(self, query: str, language: str, limit: int) -> list[LocalizedPlace]:
        code = query.upper()
        ranks = {
            key: 0
            for key, entry in self._cities.items()
            if code == entry.place.code or code in entry.place.airports
        }
        _rank(self._cities, ranks, query, approximate=code not in self._catalog.by_code)

        def order(key: str) -> tuple[int, str, str]:
            place = self._cities[key].place
            return ranks[key], place.code or place.airports[0], key

        return [localize(self._cities[key].place, language) for key in sorted(ranks, key=order)][
            :limit
        ]

    def _linked_airports(self, place: Place) -> Iterable[Place]:
        if place.kind is not PlaceKind.CITY:
            return ()
        return [self._entries[c].place for c in place.airports if c in self._entries]


def _rank(
    entries: Mapping[str, _Entry], ranks: dict[str, int], query: str, *, approximate: bool
) -> None:
    """Add the entries matching ``query`` with their rank (see the module docstring)."""
    words = tuple(query.split())
    long_enough = len(query) >= MIN_WORD_QUERY
    for code, entry in entries.items():
        if query in entry.texts:
            ranks.setdefault(code, 1)
        elif query in entry.nicknames or (
            long_enough and any(_contains(w, words) for w in entry.words)
        ):
            ranks.setdefault(code, 2)
    if ranks or not long_enough or not approximate:
        return
    for code, entry in entries.items():
        if query in entry.latin_texts or any(_contains(w, words) for w in entry.more_words):
            ranks[code] = 3
    if ranks:
        return
    for code, entry in entries.items():
        texts = (*entry.words, *entry.more_words)
        if any(_begins(w, words) for w in texts):
            ranks[code] = 4
        elif any(_begins(w[i:], words) for w in texts for i in range(1, len(w))):
            ranks[code] = 5


def localize(place: Place, language: str) -> LocalizedPlace:
    """The place with the name for ``language`` (fallback: English, French, German,
    Italian), shown as ``"Name (IATA)"``; without a code (see ``find``) only the name."""
    chain = (language, *DISPLAY_FALLBACK)
    display_lang = next(lang for lang in chain if lang in place.names)  # validated: non-empty
    name = place.names[display_lang]
    return LocalizedPlace(
        code=place.code,
        kind=place.kind,
        name=name,
        display_name=f"{name} ({place.code})" if place.code else name,
        display_lang=display_lang,
        country=place.country,
        city_code=place.city_code,
        airports=place.airports,
    )


def _entry(place: Place, cities: Iterable[City]) -> _Entry:
    """The searchable texts of a place: its own and those of the cities it serves."""
    names = set(place.names.values())
    aliases = {alias for items in place.aliases.values() for alias in items}
    aliases.update(PROJECT_SEARCH_ALIASES.get(place.code, ()))
    is_airport = place.kind is PlaceKind.AIRPORT
    city_names = {name for city in cities for name in city.names.values()}
    nicknames = {alias for city in cities for alias in city.aliases}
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
