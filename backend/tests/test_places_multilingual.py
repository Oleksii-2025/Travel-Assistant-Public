"""Multilingual place search: the names of the served cities (``city_names.json``),
spellings, transliteration and unfinished words. Real catalog, no network."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.modules.places import CatalogError, LocalizedPlace, PlaceKind, PlacesService
from app.modules.places.cities import CITY_NAMES_PATH, load_cities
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
    airports = {p.code for p in service.catalog.places if p.kind is PlaceKind.AIRPORT}
    assert {code for city in load_cities() for code in city.airports} == airports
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


# --- kind=city: the "Cities" tab ------------------------------------------------------------


def _cities(service: PlacesService, query: str, language: str = "ru") -> list[LocalizedPlace]:
    return service.find(query, language, limit=20, kind=PlaceKind.CITY)


@pytest.mark.parametrize(
    ("language", "name"),
    [("en", "Zurich"), ("de", "Zürich"), ("fr", "Zurich"), ("it", "Zurigo"), ("ru", "Цюрих")],
)
@pytest.mark.parametrize(
    "query", ["Zürich", "Zurich", "Zuerich", "Zurigo", "Цюрих", "Цюр", "Tsyurikh", "ZRH", "zrh"]
)
def test_zurich_is_a_city_in_every_language(
    service: PlacesService, query: str, language: str, name: str
) -> None:
    [city] = _cities(service, query, language)
    assert (city.kind, city.code, city.country) == (PlaceKind.CITY, "ZRH", "CH")
    assert (city.name, city.display_name) == (name, f"{name} (ZRH)")
    assert (city.city_code, city.airports) == (None, ("ZRH",))


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    ("query", "code", "airports"),
    [
        ("Мадрид", "MAD", ("MAD",)),
        ("Praga", "PRG", ("PRG",)),
        ("Amsterdam", "AMS", ("AMS",)),
        ("Genève", "GVA", ("GVA",)),
        ("München", "MUC", ("MUC",)),
        ("Тайбэй", "TPE", ("TPE",)),
        # codes of the catalog, as before
        ("Париж", "PAR", ("CDG", "ORY")),
        ("Milano", "MIL", ("BGY", "LIN", "MXP")),
        ("CDG", "PAR", ("CDG", "ORY")),
        # several airports and no code of the city in the catalog
        ("Нью-Йорк", "", ("EWR", "JFK", "LGA")),
        ("Rom", "", ("CIA", "FCO")),
        ("Стамбул", "", ("IST", "SAW")),
        ("IST", "", ("IST", "SAW")),
    ],
)
def test_other_cities(
    service: PlacesService, query: str, code: str, airports: tuple[str, ...], language: str
) -> None:
    [city] = _cities(service, query, language)
    assert (city.kind, city.code, city.airports) == (PlaceKind.CITY, code, airports)
    assert city.display_name == (f"{city.name} ({code})" if code else city.name)


def test_every_listed_city_is_offered_by_each_of_its_names(service: PlacesService) -> None:
    checked = 0
    for city in load_cities():
        offered = [code for code in city.airports if service.get(code, "en")]
        if not city.listed or not offered:  # Bern, Lugano, Sion: airports are not offered
            continue
        for language, name in city.names.items():
            found = [c for c in _cities(service, name, language) if c.name == name]
            assert any(set(c.airports) <= set(city.airports) for c in found), (city.id, name)
            assert len(found) == len({c.airports for c in found}), name  # not twice
        checked += 1
    assert checked > 280


def test_every_airport_belongs_to_a_city_of_the_list(service: PlacesService) -> None:
    for place in service.catalog.places:
        if place.kind is PlaceKind.CITY or not place.is_available or place.code == "GPS":
            continue  # GPS: Baltra, an uninhabited island
        cities = _cities(service, place.code)
        assert cities and place.code in cities[0].airports, place.code


def test_an_airport_abroad_does_not_change_the_country_of_a_city(service: PlacesService) -> None:
    countries = {q: _cities(service, q)[0].country for q in ("Базель", "Мюлуз", "Фрайбург")}
    assert countries == {"Базель": "CH", "Мюлуз": "FR", "Фрайбург": "DE"}


@pytest.mark.parametrize("query", ["Lombardy", "Vermont", "Bahrain", "Bern", "BRN", "Atlantis"])
def test_regions_and_unavailable_cities_are_not_listed(service: PlacesService, query: str) -> None:
    assert [c for c in _cities(service, query) if query in (c.name, c.code)] == []


def test_the_other_tabs_have_no_new_entries(service: PlacesService) -> None:
    assert [(p.code, p.kind) for p in service.find("Цюрих", "ru")] == [("ZRH", PlaceKind.AIRPORT)]
    airports = service.find("Нью-Йорк", "ru", kind=PlaceKind.AIRPORT)
    assert [p.code for p in airports] == ["EWR", "JFK", "LGA"]


@pytest.mark.parametrize("content", [None, "", "{", "[]", '{"schema_version": 1}'])
def test_an_unusable_file_is_a_catalog_error(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "city_names.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(CatalogError, match="city names cannot be used"):
        load_cities(path)
