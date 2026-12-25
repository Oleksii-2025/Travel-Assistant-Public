from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from app.modules.places.catalog import CatalogError
from app.modules.places.models import LANGUAGES

CITY_NAMES_PATH: Final = Path(__file__).with_name("city_names.json")
SCHEMA_VERSION: Final = 1
# Shorter aliases are codes of something else ("LHR" for Lahore, "GE" for Geneva). Names
# ("Рим", "Rom") have no such limit.
MIN_ALIAS: Final = 4


@dataclass(frozen=True)
class CityTexts:
    names: frozenset[str]
    aliases: frozenset[str]


def load_city_texts(path: Path = CITY_NAMES_PATH) -> Mapping[str, CityTexts]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["schema_version"] != SCHEMA_VERSION:
            raise ValueError
        return {
            code: _texts([data["cities"][qid] for qid in qids])
            for code, qids in data["airports"].items()
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise CatalogError(f"city names cannot be used: {path} ({type(exc).__name__})") from None


def _texts(cities: list[dict[str, dict]]) -> CityTexts:
    names = {name for city in cities for lang, name in city["names"].items() if lang in LANGUAGES}
    aliases = {
        alias
        for city in cities
        for lang, items in city["aliases"].items()
        if lang in LANGUAGES
        for alias in items
        if len(alias) >= MIN_ALIAS
    }
    return CityTexts(frozenset(names), frozenset(aliases))
