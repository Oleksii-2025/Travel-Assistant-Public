"""Loading and validating the local places catalog (``data/places/places.json``).

The catalog is read once, from the local file, when the service is created; nothing is
fetched over the network (Wikidata is used only by the manual extraction script).
The file is never modified here.

Validation is strict: a missing or unreadable file, invalid JSON, a wrong schema
version, missing or malformed fields, duplicate codes or inconsistent city-airport links
raise ``CatalogError`` with a readable list of problems, so that the bot stops at start-up
instead of running with an empty or partial catalog. Fields the service does not use
(``qid``, ``revision``, ``region``, ...) are ignored.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

from app.modules.places.models import (
    DISPLAY_FALLBACK,
    LANGUAGES,
    Place,
    PlaceKind,
    SwissTier,
)

# backend/app/modules/places/catalog.py -> repository root -> data/places/places.json.
# Resolved from this file, not from the working directory.
DEFAULT_CATALOG_PATH: Final = (
    Path(__file__).resolve().parents[4] / "data" / "places" / "places.json"
)
SCHEMA_VERSION: Final = 4
MAX_REPORTED_PROBLEMS: Final = 20

_IATA: Final = re.compile(r"^[A-Z]{3}$")
_COUNTRY: Final = re.compile(r"^[A-Z]{2}$")
_CATEGORIES: Final = {
    PlaceKind.AIRPORT: frozenset({"destination", "swiss_departure"}),
    PlaceKind.CITY: frozenset({"destination_city"}),
}


class CatalogError(Exception):
    """The places catalog cannot be used. The message lists what is wrong."""


@dataclass(frozen=True)
class Catalog:
    as_of: str
    places: tuple[Place, ...]  # in file order
    by_code: Mapping[str, Place]


def load_catalog(path: Path | None = None) -> Catalog:
    """Read and validate the catalog file (default: the repository's ``places.json``)."""
    path = DEFAULT_CATALOG_PATH if path is None else path
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise CatalogError(f"places catalog not found: {path}") from None
    except OSError as exc:
        reason = type(exc).__name__
        raise CatalogError(f"places catalog cannot be read: {path} ({reason})") from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise CatalogError(f"places catalog is not UTF-8: {path}") from None
    except json.JSONDecodeError as exc:
        raise CatalogError(
            f"places catalog is not valid JSON: {path} (line {exc.lineno}, column {exc.colno})"
        ) from None
    try:
        return parse_catalog(data)
    except CatalogError as exc:
        raise CatalogError(f"invalid places catalog {path}: {exc}") from None


def parse_catalog(data: object) -> Catalog:
    """Validate already decoded catalog data; ``CatalogError`` lists every problem found."""
    problems: list[str] = []
    if not isinstance(data, dict):
        raise CatalogError("the top level must be a JSON object")
    if data.get("schema_version") != SCHEMA_VERSION:
        problems.append(f"schema_version must be {SCHEMA_VERSION}")
    languages = data.get("languages")
    if not isinstance(languages, list) or sorted(map(str, languages)) != sorted(LANGUAGES):
        problems.append(f"languages must be {list(LANGUAGES)}")
    as_of = data.get("as_of")
    if not isinstance(as_of, str) or not as_of:
        problems.append("as_of must be a non-empty string")
    entries = data.get("places")
    if not isinstance(entries, list) or not entries:
        problems.append("places must be a non-empty list")
        entries = []

    places: list[Place] = []
    for index, entry in enumerate(entries):
        place = _parse_place(index, entry, problems)
        if place is not None:
            places.append(place)

    by_code: dict[str, Place] = {}
    for place in places:
        if place.code in by_code:
            problems.append(f"duplicate code {place.code}")
        else:
            by_code[place.code] = place
    _check_links(by_code, problems)

    if problems:
        shown = problems[:MAX_REPORTED_PROBLEMS]
        more = len(problems) - len(shown)
        tail = f"; and {more} more" if more else ""
        raise CatalogError(f"{len(problems)} problem(s): " + "; ".join(shown) + tail)
    return Catalog(as_of=str(as_of), places=tuple(places), by_code=MappingProxyType(by_code))


# --- one place ----------------------------------------------------------------------------


def _parse_place(index: int, entry: object, problems: list[str]) -> Place | None:
    label = f"places[{index}]"
    if not isinstance(entry, dict):
        problems.append(f"{label}: must be an object")
        return None
    code = entry.get("code")
    if isinstance(code, str) and _IATA.match(code):
        label = f"{label} ({code})"
    else:
        problems.append(f"{label}: code must be three capital letters (IATA)")
        return None
    before = len(problems)

    kind = _enum(PlaceKind, entry.get("kind"))
    if kind is None:
        problems.append(f"{label}: kind must be 'airport' or 'city'")
    country = entry.get("country")
    if not isinstance(country, str) or not _COUNTRY.match(country):
        problems.append(f"{label}: country must be an ISO 3166-1 alpha-2 code")
    category = entry.get("category")
    if kind is not None and category not in _CATEGORIES[kind]:
        problems.append(f"{label}: category {category!r} does not fit kind {kind.value!r}")
    names = _names(label, entry.get("names"), problems)
    aliases = _aliases(label, entry.get("aliases", {}), problems)

    tier_value = entry.get("swiss_departure")
    tier = None if tier_value is None else _enum(SwissTier, tier_value)
    if tier_value is not None and tier is None:
        problems.append(f"{label}: swiss_departure must be null, 'main' or 'additional'")
    offered = entry.get("swiss_offered")
    if not isinstance(offered, bool):
        problems.append(f"{label}: swiss_offered must be true or false")
        offered = False
    if (category == "swiss_departure") != (tier_value is not None):
        problems.append(f"{label}: swiss_departure must be set only for swiss_departure places")
    if offered and tier is not SwissTier.MAIN:
        problems.append(f"{label}: only a 'main' Swiss departure airport can be offered")

    city_code = entry.get("city_code")
    airports: tuple[str, ...] = ()
    if kind is PlaceKind.AIRPORT:
        if city_code is not None and (not isinstance(city_code, str) or not _IATA.match(city_code)):
            problems.append(f"{label}: city_code must be null or an IATA code")
        if "airports" in entry:
            problems.append(f"{label}: an airport has no airports list")
    elif kind is PlaceKind.CITY:
        if city_code is not None:
            problems.append(f"{label}: a city has no city_code")
        listed = entry.get("airports")
        if (
            not isinstance(listed, list)
            or not listed
            or not all(isinstance(a, str) and _IATA.match(a) for a in listed)
            or len(set(listed)) != len(listed)
        ):
            problems.append(f"{label}: airports must be a non-empty list of distinct IATA codes")
        else:
            airports = tuple(listed)

    if len(problems) > before or kind is None:
        return None
    return Place(
        code=code,
        kind=kind,
        country=str(country),
        category=str(category),
        names=MappingProxyType(names),
        aliases=MappingProxyType(aliases),
        city_code=city_code if kind is PlaceKind.AIRPORT else None,
        airports=airports,
        swiss_departure=tier,
        swiss_offered=offered,
    )


def _enum[E: (PlaceKind, SwissTier)](enum: type[E], value: object) -> E | None:
    try:
        return enum(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _names(label: str, value: object, problems: list[str]) -> dict[str, str]:
    if not isinstance(value, dict):
        problems.append(f"{label}: names must be an object")
        return {}
    names: dict[str, str] = {}
    for language, name in value.items():
        if language not in LANGUAGES:
            problems.append(f"{label}: names has an unsupported language {language!r}")
        elif not isinstance(name, str) or not name.strip():
            problems.append(f"{label}: names.{language} must be a non-empty string")
        else:
            names[language] = name.strip()
    if not any(language in names for language in DISPLAY_FALLBACK):
        # Every place must be displayable in any language through the fallback chain.
        problems.append(f"{label}: names must contain at least one of {list(DISPLAY_FALLBACK)}")
    return names


def _aliases(label: str, value: object, problems: list[str]) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, dict):
        problems.append(f"{label}: aliases must be an object")
        return {}
    aliases: dict[str, tuple[str, ...]] = {}
    for language, items in value.items():
        if language not in LANGUAGES:
            problems.append(f"{label}: aliases has an unsupported language {language!r}")
        elif not isinstance(items, list) or not all(isinstance(i, str) for i in items):
            problems.append(f"{label}: aliases.{language} must be a list of strings")
        else:
            aliases[language] = tuple(i.strip() for i in items if i.strip())
    return aliases


# --- links between cities and airports ----------------------------------------------------


def _check_links(by_code: Mapping[str, Place], problems: list[str]) -> None:
    """Every link must be confirmed from both sides: city.airports <-> airport.city_code."""
    for place in by_code.values():
        if place.kind is PlaceKind.AIRPORT and place.city_code is not None:
            city = by_code.get(place.city_code)
            if city is None or city.kind is not PlaceKind.CITY:
                problems.append(f"{place.code}: city_code {place.city_code} is not a city")
            elif place.code not in city.airports:
                problems.append(f"{place.code}: city {city.code} does not list this airport")
        elif place.kind is PlaceKind.CITY:
            for code in place.airports:
                airport = by_code.get(code)
                if airport is None or airport.kind is not PlaceKind.AIRPORT:
                    problems.append(f"{place.code}: listed airport {code} is not an airport")
                elif airport.city_code != place.code:
                    problems.append(f"{place.code}: airport {code} belongs to {airport.city_code}")
