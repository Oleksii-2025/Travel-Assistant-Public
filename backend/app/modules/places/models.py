"""Place types of the local catalog.

A ``Place`` is one entry of ``data/places/places.json`` (built by
``scripts/places/extract.py`` from Wikidata, CC0): an airport or a city (a metropolitan
area code such as PAR, linked to its airports). A ``LocalizedPlace`` is what the service
returns: the place with the one name chosen for the user's language.

Names are shown only as the catalog has them: no machine translation, no
transliteration, no invented or overridden names.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from app.modules.i18n.languages import SUPPORTED_LANGUAGES

LANGUAGES: Final = SUPPORTED_LANGUAGES  # fr, de, it, en, ru
# After the user's language: English, then French, German, Italian.
DISPLAY_FALLBACK: Final = ("en", "fr", "de", "it")
# Order of the offered Swiss departure airports (project decision, recorded in
# data/places/selection.json: "ZRH, GVA, BSL in this order"). places.json is sorted by
# code and does not carry this order; a test checks that both files agree with it.
SWISS_DEPARTURE_ORDER: Final = ("ZRH", "GVA", "BSL")


class PlaceKind(StrEnum):
    AIRPORT = "airport"
    CITY = "city"


class SwissTier(StrEnum):
    """Swiss departure airports: ``main`` ones are offered, ``additional`` ones are known
    but not offered until data availability is confirmed."""

    MAIN = "main"
    ADDITIONAL = "additional"


@dataclass(frozen=True)
class Place:
    code: str  # IATA code (airport or city code)
    kind: PlaceKind
    country: str  # ISO 3166-1 alpha-2
    category: str  # destination | destination_city | swiss_departure
    names: Mapping[str, str]  # language -> name, only the languages the catalog has
    aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    city_code: str | None = None  # airport: the city it belongs to (if the catalog links it)
    airports: tuple[str, ...] = ()  # city: its airports, in catalog order
    swiss_departure: SwissTier | None = None
    swiss_offered: bool = False

    @property
    def is_available(self) -> bool:
        """Whether the place may be offered to users at all.

        Places closed before the catalog date never reach ``places.json`` (see
        ``scripts/places/extract.py``). Swiss departure airports of the ``additional`` tier (BRN,
        LUG, SIR) are
        in the catalog but not offered: only ZRH, GVA and BSL are.
        """
        return self.swiss_departure is None or self.swiss_offered


@dataclass(frozen=True)
class LocalizedPlace:
    """A place with the name chosen for one language.

    ``display_name`` is ``"Name (IATA)"``; ``code`` is empty only for a city with several
    ``airports`` and no code of its own (``PlacesService.find`` with ``kind=city``).
    ``display_lang`` is the language the name actually comes from (the user's language or a
    fallback).
    """

    code: str
    kind: PlaceKind
    name: str
    display_name: str
    display_lang: str
    country: str
    city_code: str | None = None
    airports: tuple[str, ...] = ()
