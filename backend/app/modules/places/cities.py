"""The cities the catalog's airports serve (``city_names.json``).

Most airports are not named after their city, so ``places.json`` alone does not find AMS
by "Амстердам" or PRG by "Прага", and it has city entries only for ten metropolitan codes
(PAR, LON, ...). The file is built by ``scripts/places/city_names.py`` from Wikidata (CC0):
the cities of P931 with labels, aliases and country. It is part of the package and read
once from disk. Names and aliases of all its items are searched; the items that are really
cities and not in ``places.json`` themselves are also offered as cities (``listed``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from app.modules.places.catalog import CatalogError
from app.modules.places.models import DISPLAY_FALLBACK, LANGUAGES

CITY_NAMES_PATH: Final = Path(__file__).with_name("city_names.json")
SCHEMA_VERSION: Final = 2
# Shorter aliases are codes of something else ("LHR" for Lahore, "GE" for Geneva). Names
# ("Рим", "Rom") have no such limit.
MIN_ALIAS: Final = 4


@dataclass(frozen=True)
class City:
    id: str  # Wikidata item
    names: Mapping[str, str]  # language -> name
    aliases: frozenset[str]
    country: str  # ISO 3166-1 alpha-2, of the city (Basel: CH, its airport BSL: FR)
    airports: tuple[str, ...]  # codes of the airports that serve it, sorted
    listed: bool


def load_cities(path: Path = CITY_NAMES_PATH) -> tuple[City, ...]:
    """The cities of the file. ``CatalogError`` if it is unusable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["schema_version"] != SCHEMA_VERSION:
            raise ValueError
        served: dict[str, list[str]] = {}
        for code, ids in sorted(data["airports"].items()):
            for city in ids:
                served.setdefault(city, []).append(code)
        unlisted = set(data["unlisted"])
        return tuple(
            _city(city, data["cities"][city], codes, city not in unlisted)
            for city, codes in sorted(served.items())
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise CatalogError(f"city names cannot be used: {path} ({type(exc).__name__})") from None


def _city(city: str, entry: dict[str, dict], airports: list[str], listed: bool) -> City:
    names = {lang: name for lang, name in entry["names"].items() if lang in LANGUAGES}
    if listed and not any(lang in names for lang in DISPLAY_FALLBACK):
        raise ValueError  # a listed city must be displayable in every language
    aliases = {
        alias
        for lang, items in entry["aliases"].items()
        if lang in LANGUAGES
        for alias in items
        if len(alias) >= MIN_ALIAS
    }
    country = str(entry["country"])
    return City(city, names, frozenset(aliases), country, tuple(airports), listed)
