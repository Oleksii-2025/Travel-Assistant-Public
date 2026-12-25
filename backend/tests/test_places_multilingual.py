"""Multilingual place search: the names of the served cities (``city_names.json``),
spellings, transliteration and unfinished words. Real catalog, no network."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.modules.places import CatalogError, PlaceKind, PlacesService
from app.modules.places.cities import CITY_NAMES_PATH, load_city_texts
from app.modules.places.models import LANGUAGES
from app.modules.places.search_text import fold, spellings, transliterations


@pytest.fixture(scope="module")
def service() -> PlacesService:
    return PlacesService.from_file()


def _codes(service: PlacesService, query: str, language: str = "ru") -> list[str]:
    return [place.code for place in service.find(query, language)]


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    ("query", "first"),
    [
        # Russian
        ("Париж", "PAR"),
        ("Стамбул", "IST"),
        ("Цюрих", "ZRH"),
        ("Мадрид", "MAD"),
        ("Прага", "PRG"),
        ("Амстердам", "AMS"),
        ("Бангкок", "BKK"),
        ("Тель-Авив", "TLV"),
        ("тель авив", "TLV"),
        ("Анталия", "AYT"),
        ("Анталья", "AYT"),
        # English
        ("Paris", "PAR"),
        ("Zurich", "ZRH"),
        ("Prague", "PRG"),
        # German
        ("Zürich", "ZRH"),
        ("Zu\u0308rich", "ZRH"),  # the diacritic as a separate character
        ("Zuerich", "ZRH"),
        ("München", "MUC"),
        ("Muenchen", "MUC"),
        ("Köln", "CGN"),
        ("Prag", "PRG"),
        # French
        ("Genève", "GVA"),
        ("Vienne", "VIE"),
        ("Lisbonne", "LIS"),
        ("Copenhague", "CPH"),
        # Italian
        ("Parigi", "PAR"),
        ("Istanbul", "IST"),
        ("Zurigo", "ZRH"),
        ("Praga", "PRG"),
        ("Monaco di Baviera", "MUC"),
        ("Pechino", "PEK"),
        # letters without a decomposition
        ("København", "CPH"),
        ("Kobenhavn", "CPH"),
        ("İstanbul", "IST"),
        # codes
        ("IST", "IST"),
        ("CDG", "CDG"),
        ("ZRH", "ZRH"),
        ("zrh", "ZRH"),
    ],
)
def test_a_city_is_found_in_every_interface_language(
    service: PlacesService, query: str, first: str, language: str
) -> None:
    assert _codes(service, query, language)[0] == first


def test_the_interface_language_changes_only_the_shown_name(service: PlacesService) -> None:
    for query in ("Мадрид", "New York", "Parigi", "Köln"):
        assert len({tuple(_codes(service, query, lang)) for lang in LANGUAGES}) == 1
    [madrid] = service.find("Мадрид", "en")
    assert madrid.name == service.catalog.by_code["MAD"].names["en"]


def test_every_name_of_every_served_city_finds_its_airport(service: PlacesService) -> None:
    data = json.loads(CITY_NAMES_PATH.read_text(encoding="utf-8"))
    checked = 0
    for code, cities in data["airports"].items():
        if service.get(code, "en") is None:  # BRN, LUG, SIR are not offered
            continue
        for city in cities:
            for name in data["cities"][city]["names"].values():
                assert code in _codes(service, name), (code, name)
                checked += 1
    assert checked > 1500


def test_the_names_cover_the_catalog(service: PlacesService) -> None:
    texts = load_city_texts()
    airports = {p.code for p in service.catalog.places if p.kind is PlaceKind.AIRPORT}
    assert set(texts) == airports
    # Set by hand in the script: Wikidata names no city served by Taoyuan.
    assert _codes(service, "Тайбэй") == _codes(service, "Taipei") == ["TPE"]


@pytest.mark.parametrize("query", ["Париж", "Paris", "Parigi", "Пари", "Parizh", "PAR"])
def test_no_place_is_repeated_and_the_city_comes_first(service: PlacesService, query: str) -> None:
    codes = _codes(service, query)
    assert codes[:3] == ["PAR", "CDG", "ORY"]
    assert len(codes) == len(set(codes))


@pytest.mark.parametrize(
    ("query", "codes"),
    [
        ("Нью-Йорк", ["EWR", "JFK", "LGA"]),
        ("Рим", ["CIA", "FCO"]),  # not Moscow, "the third Rome"
        ("Амстердам", ["AMS"]),  # not New York, "New Amsterdam"
        ("LHR", ["LHR"]),  # an alias of Lahore in Wikidata
    ],
)
def test_nicknames_and_short_codes_of_cities_do_not_mix_in(
    service: PlacesService, query: str, codes: list[str]
) -> None:
    assert _codes(service, query) == codes


def test_the_name_of_a_city_comes_before_an_old_name_of_another(service: PlacesService) -> None:
    assert _codes(service, "Philadelphia") == ["PHL", "AMM"]


@pytest.mark.parametrize(
    ("query", "first"),
    [("Parizh", "PAR"), ("Stambul", "IST"), ("Tsyurikh", "ZRH"), ("Tsiurikh", "ZRH")],
)
def test_transliterated_russian(service: PlacesService, query: str, first: str) -> None:
    assert _codes(service, query)[0] == first


@pytest.mark.parametrize(
    ("query", "first"),
    [("Пари", "PAR"), ("Стамб", "IST"), ("Мадр", "MAD"), ("New Yo", "EWR"), ("Zür", "ZRH")],
)
def test_an_unfinished_name(service: PlacesService, query: str, first: str) -> None:
    assert _codes(service, query)[0] == first


@pytest.mark.parametrize("query", ["Па", "Parix", "Прагу", "Атлантида", "BRN", "LUG"])
def test_what_is_still_not_found(service: PlacesService, query: str) -> None:
    assert _codes(service, query) == []


def test_kind_and_limit_apply_to_the_new_matches(service: PlacesService) -> None:
    assert [p.code for p in service.find("Пари", "ru", kind=PlaceKind.CITY)] == ["PAR"]
    assert [p.code for p in service.find("Нью-Йорк", "ru", limit=2)] == ["EWR", "JFK"]


def test_text_forms() -> None:
    assert fold("København") == "kobenhavn"
    assert spellings("Zürich") == {"zurich", "zuerich"}
    assert {"parizh", "parij"} <= transliterations("Париж")
    assert transliterations("Paris") == frozenset()


@pytest.mark.parametrize("content", [None, "", "{", "[]", '{"schema_version": 2}'])
def test_an_unusable_file_is_a_catalog_error(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "city_names.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(CatalogError, match="city names cannot be used"):
        load_city_texts(path)
