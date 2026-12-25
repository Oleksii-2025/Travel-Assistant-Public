"""The places catalog, its loader and ``PlacesService``.

Two kinds of tests:

* the real ``data/places/places.json`` (read-only, never modified): the approved
  scenarios (Swiss airports, Geneva, Paris, Mulhouse/Basel, negatives, fallbacks);
* small synthetic catalogs for the loader's errors and the fallback chain.

No network: the catalog is a local file, and a test checks that loading and searching
open no socket.
"""

from __future__ import annotations

import copy
import json
import os
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from app.modules.places import (
    DEFAULT_CATALOG_PATH,
    CatalogError,
    PlaceKind,
    PlacesService,
    load_catalog,
    normalize,
    parse_catalog,
)
from app.modules.places.models import DISPLAY_FALLBACK, LANGUAGES, SWISS_DEPARTURE_ORDER
from app.modules.places.service import PROJECT_SEARCH_ALIASES

# --- fixtures -----------------------------------------------------------------------------


@pytest.fixture(scope="module")
def service() -> PlacesService:
    return PlacesService.from_file()


def _codes(places: list[Any]) -> list[str]:
    return [p.code for p in places]


def _airport(code: str, **changes: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "code": code,
        "kind": "airport",
        "category": "destination",
        "country": "FR",
        "city_code": None,
        "names": {lang: f"{code} {lang}" for lang in LANGUAGES},
        "aliases": {},
        "swiss_departure": None,
        "swiss_offered": False,
    }
    entry.update(changes)
    return entry


def _city(code: str, airports: list[str], **changes: Any) -> dict[str, Any]:
    entry = _airport(code, kind="city", category="destination_city", airports=airports)
    entry.pop("city_code")
    entry.update(changes)
    return entry


def _catalog(*places: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 4,
        "as_of": "2026-11-30",
        "languages": list(LANGUAGES),
        "places": list(places),
    }


def _valid() -> dict[str, Any]:
    return _catalog(
        _city("PAR", ["CDG", "ORY"]),
        _airport("CDG", city_code="PAR"),
        _airport("ORY", city_code="PAR"),
        _airport(
            "ZRH",
            category="swiss_departure",
            country="CH",
            swiss_departure="main",
            swiss_offered=True,
        ),
        _airport(
            "BRN",
            category="swiss_departure",
            country="CH",
            swiss_departure="additional",
            swiss_offered=False,
        ),
    )


def _write(tmp_path: Path, data: object) -> Path:
    path = tmp_path / "places.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


# --- the real catalog: loading ------------------------------------------------------------


def test_default_path_is_the_repository_catalog_independent_of_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    assert DEFAULT_CATALOG_PATH == repo_root / "data" / "places" / "places.json"
    monkeypatch.chdir(tmp_path)  # e.g. started from another directory
    catalog = load_catalog()
    assert len(catalog.places) == 320
    assert catalog.as_of == "2026-11-30"


def test_loading_does_not_modify_the_catalog_file() -> None:
    before = DEFAULT_CATALOG_PATH.read_bytes()
    PlacesService.from_file()
    assert DEFAULT_CATALOG_PATH.read_bytes() == before


def test_loading_and_searching_use_no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)

    service = PlacesService.from_file()
    assert _codes(service.find("Genf", "de")) == ["GVA"]
    assert service.get("PAR", "ru") is not None


# --- Swiss airports -----------------------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_swiss_airports_are_exactly_zrh_gva_bsl_in_this_order(
    service: PlacesService, language: str
) -> None:
    airports = service.swiss_airports(language)
    # The approved order, strictly — not the code order of places.json.
    assert _codes(airports) == ["ZRH", "GVA", "BSL"]
    assert _codes(service.swiss_airports(language)) == ["ZRH", "GVA", "BSL"]
    assert all(p.kind is PlaceKind.AIRPORT for p in airports)


def test_swiss_order_matches_selection_and_catalog() -> None:
    """The order constant is the decision recorded in selection.json (read here,
    in the test only; the service reads places.json alone)."""
    selection_path = DEFAULT_CATALOG_PATH.with_name("selection.json")
    selection = json.loads(selection_path.read_text(encoding="utf-8"))
    main = [e["code"] for e in selection["swiss_departure"] if e["tier"] == "main"]
    assert main == list(SWISS_DEPARTURE_ORDER) == ["ZRH", "GVA", "BSL"]
    assert "ZRH, GVA, BSL in this order" in selection["swiss_departure_note"]
    offered = {p.code for p in load_catalog().places if p.swiss_offered}
    assert offered == set(SWISS_DEPARTURE_ORDER)


def test_an_offered_airport_outside_the_order_comes_last_by_code() -> None:
    def swiss(code: str) -> dict[str, Any]:
        return _airport(
            code,
            category="swiss_departure",
            country="CH",
            swiss_departure="main",
            swiss_offered=True,
        )

    service = PlacesService(parse_catalog(_catalog(swiss("AAA"), swiss("BSL"), swiss("ZRH"))))
    assert _codes(service.swiss_airports("en")) == ["ZRH", "BSL", "AAA"]


@pytest.mark.parametrize("code", ["BRN", "LUG", "SIR"])
def test_additional_swiss_airports_are_not_offered(service: PlacesService, code: str) -> None:
    # In the catalog (tier "additional"), but not offered until data is confirmed.
    assert code in service.catalog.by_code
    assert service.get(code, "en") is None
    assert code not in _codes(service.find(code, "en"))
    name = service.catalog.by_code[code].names["en"]
    assert code not in _codes(service.find(name, "en"))


# --- Geneva -------------------------------------------------------------------------------


@pytest.mark.parametrize("query", ["Genf", "Genève", "Ginevra", "Geneva"])
def test_geneva_in_four_languages(service: PlacesService, query: str) -> None:
    assert _codes(service.find(query, "en")) == ["GVA"]


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("query", ["Женева", "женева", "  ЖЕНЕВА "])
def test_geneva_in_russian_in_every_interface_language(
    service: PlacesService, query: str, language: str
) -> None:
    # Project-approved search alias, the only one outside places.json.
    assert _codes(service.find(query, language)) == ["GVA"]


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_approved_alias_does_not_change_the_displayed_name(
    service: PlacesService, language: str
) -> None:
    [found] = service.find("Женева", language)
    place = service.catalog.by_code["GVA"]
    expected_lang = language  # GVA has names in all five languages
    assert found.display_lang == expected_lang
    assert found.name == place.names[expected_lang]
    assert found.display_name == f"{place.names[expected_lang]} (GVA)"
    assert "Женева" not in found.display_name
    assert service.get("GVA", language) == found


def test_project_aliases_are_exactly_one_and_not_in_the_catalog() -> None:
    assert dict(PROJECT_SEARCH_ALIASES) == {"GVA": ("Женева",)}
    gva = load_catalog().by_code["GVA"]
    catalog_texts = [*gva.names.values(), *(a for items in gva.aliases.values() for a in items)]
    assert "Женева" not in catalog_texts  # the catalog itself is unchanged


def test_the_approved_alias_has_no_other_forms(service: PlacesService) -> None:
    assert _codes(service.find("Женев", "ru")) == ["GVA"]  # the beginning of the name
    assert service.find("Женевы", "ru") == []  # no stemming


def test_geneva_russian_name_from_the_catalog_is_found(service: PlacesService) -> None:
    assert _codes(service.find("Женевский международный аэропорт", "ru")) == ["GVA"]


# --- Paris --------------------------------------------------------------------------------


def test_paris_is_the_city_first_then_its_linked_airports(service: PlacesService) -> None:
    found = service.find("Paris", "fr")
    assert found[0].code == "PAR"
    assert found[0].kind is PlaceKind.CITY
    assert found[0].display_name == "Paris (PAR)"
    # The city's linked airports follow it, in catalog order; then other airports whose
    # names contain "Paris" (BVA is in the catalog but not linked to PAR).
    assert _codes(found) == ["PAR", "CDG", "ORY", "BVA"]
    assert all(p.kind is PlaceKind.AIRPORT for p in found[1:])


def test_paris_city_and_airports_stay_separate_entities(service: PlacesService) -> None:
    par = service.get("PAR", "en")
    cdg = service.get("CDG", "en")
    assert par is not None and cdg is not None
    assert par.kind is PlaceKind.CITY and par.airports == ("CDG", "ORY")
    assert par.city_code is None
    assert cdg.kind is PlaceKind.AIRPORT and cdg.city_code == "PAR" and cdg.airports == ()
    assert _codes(service.city_airports("PAR", "en")) == ["CDG", "ORY"]
    assert service.city_airports("CDG", "en") == []
    assert service.city_airports("XXX", "en") == []


@pytest.mark.parametrize(("query", "language"), [("Parigi", "it"), ("Париж", "ru")])
def test_paris_in_other_languages(service: PlacesService, query: str, language: str) -> None:
    assert service.find(query, language)[0].code == "PAR"


# --- Mulhouse / Basel ---------------------------------------------------------------------


@pytest.mark.parametrize("query", ["Mulhouse", "Bâle-Mulhouse", "Мюлуз", "EuroAirport"])
def test_mulhouse_is_bsl(service: PlacesService, query: str) -> None:
    assert _codes(service.find(query, "fr")) == ["BSL"]


@pytest.mark.parametrize("code", ["MLH", "EAP"])
def test_mlh_and_eap_are_never_places(service: PlacesService, code: str) -> None:
    assert code not in service.catalog.by_code
    assert service.get(code, "en") is None
    # Typed as text they are aliases of BSL in the catalog: only BSL is offered.
    assert _codes(service.find(code, "en")) == ["BSL"]


# --- negative cases -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "query", ["XXX", "Atlantis", "", "   ", "!!!", "-", "a", "de", "Bern", "ZZZZ", "Q"]
)
def test_unknown_queries_give_nothing(service: PlacesService, query: str) -> None:
    assert service.find(query, "en") == []


@pytest.mark.parametrize("code", ["XXX", "", "zz", "ABCD", "MLH", "EAP", "BRN", " "])
def test_unknown_or_unavailable_code_gives_none(service: PlacesService, code: str) -> None:
    assert service.get(code, "en") is None


@pytest.mark.parametrize("value", [None, 42, b"GVA", ["GVA"]])
def test_malformed_input_never_raises(service: PlacesService, value: Any) -> None:
    assert service.find(value, "en") == []
    assert service.get(value, "en") is None
    assert service.city_airports(value, "en") == []


def test_unsupported_language_falls_back_to_english(service: PlacesService) -> None:
    place = service.get("GVA", "es")
    assert place is not None
    assert place.display_lang == "en"
    assert place.display_name == "Geneva International Airport (GVA)"


def test_results_are_bounded_and_deterministic(service: PlacesService) -> None:
    first = service.find("Airport", "en")
    assert 0 < len(first) <= 20
    assert _codes(service.find("Airport", "en")) == _codes(first)
    assert _codes(service.find("Airport", "en", limit=3)) == _codes(first)[:3]
    assert service.find("Airport", "en", limit=0) == []


# --- normalization ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Genève", "geneve"),
        ("  GENÈVE   Aéroport ", "geneve aeroport"),
        ("Zürich", "zurich"),
        ("Bâle-Mulhouse", "bale mulhouse"),
        ("aéroport d'Orly", "aeroport d orly"),
        ("Ёлки", "елки"),
        ("ЁЛКИ", "елки"),
        ("Straße", "strasse"),
        ("São Paulo", "sao paulo"),
        ("", ""),
    ],
)
def test_normalize(text: str, expected: str) -> None:
    assert normalize(text) == expected


@pytest.mark.parametrize(
    "query", ["geneva", "GENEVA", "  Geneva  ", "geneve", "GENÈVE", "Genève", "gva", " GVA "]
)
def test_case_diacritics_spaces_and_codes(service: PlacesService, query: str) -> None:
    assert _codes(service.find(query, "en")) == ["GVA"]


def test_yo_and_ye_are_the_same_letter() -> None:
    service = PlacesService(
        parse_catalog(_catalog(_airport("AAA", names={"ru": "Ёлкино", "en": "Yolkino"})))
    )
    assert _codes(service.find("Елкино", "ru")) == ["AAA"]
    assert _codes(service.find("ёлкино", "ru")) == ["AAA"]


@pytest.mark.parametrize("query", ["LSGG", "Cointrin International Airport", "Genève Aéroport"])
def test_catalog_aliases_are_searched(service: PlacesService, query: str) -> None:
    assert _codes(service.find(query, "de")) == ["GVA"]


def test_words_must_match_in_order_and_only_the_last_may_be_incomplete(
    service: PlacesService,
) -> None:
    assert service.find("Char de Gaulle", "en") == []
    assert service.find("Genfer", "en") == []  # no fuzzy matching
    assert _codes(service.find("Charles de Gaulle", "en")) == ["CDG"]
    assert "CDG" not in _codes(service.find("Gaulle de Charles", "en"))


# --- localization -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("language", "name"),
    [
        ("fr", "aéroport international de Genève"),
        ("de", "Flughafen Genf"),
        ("it", "Aeroporto Internazionale di Ginevra"),
        ("en", "Geneva International Airport"),
        ("ru", "Женевский международный аэропорт"),
    ],
)
def test_display_name_in_each_language(service: PlacesService, language: str, name: str) -> None:
    place = service.get("GVA", language)
    assert place is not None
    assert place.name == name
    assert place.display_name == f"{name} (GVA)"
    assert place.display_lang == language


def test_every_place_of_the_real_catalog_has_all_five_names(service: PlacesService) -> None:
    # Since the project-approved manual names no language is missing; the
    # fallback chain itself is tested on synthetic catalogs below.
    assert len(service.catalog.places) == 320
    for place in service.catalog.places:
        assert set(place.names) == set(LANGUAGES), place.code


# --- manual names and search aliases (project-approved, manual_names.json) ----

APPROVED_MANUAL_NAMES = [
    ("GPS", "de", "Flughafen Seymour (Baltra)"),
    ("GPS", "ru", "Аэропорт Балтра (Сеймур)"),
    ("CUZ", "it", "Aeroporto di Cusco-Alejandro Velasco Astete"),
    ("GEO", "it", "Aeroporto Internazionale Cheddi Jagan"),
    ("ISB", "it", "Aeroporto Internazionale di Islamabad"),
    ("TBU", "it", "Aeroporto Internazionale di Fuaʻamotu"),
    ("USM", "it", "Aeroporto di Ko Samui"),
    ("ZNZ", "it", "Aeroporto Internazionale Abeid Amani Karume"),
    ("ZQN", "it", "Aeroporto di Queenstown"),
    ("CAG", "ru", "Аэропорт Кальяри-Эльмас"),
    ("CEB", "ru", "Международный аэропорт Мактан-Себу"),
    ("CLJ", "ru", "Международный аэропорт Клуж-Напока"),
    ("COR", "ru", "Международный аэропорт Кордова (Аргентина)"),
    ("CTG", "ru", "Международный аэропорт Картахены имени Рафаэля Нуньеса"),
    ("DJE", "ru", "Международный аэропорт Джерба-Зарзис"),
    ("IGR", "ru", "Международный аэропорт Пуэрто-Игуасу"),
    ("JMK", "ru", "Аэропорт Миконос"),
    ("NBE", "ru", "Международный аэропорт Энфида-Хаммамет"),
    ("PBM", "ru", "Международный аэропорт Парамарибо имени Йохана Адольфа Пенгела"),
    ("VFA", "ru", "Аэропорт Виктория-Фолс"),
    ("YTZ", "ru", "Аэропорт Торонто-Сити имени Билли Бишопа"),
    ("ZNZ", "ru", "Международный аэропорт Занзибара имени Абейда Амани Каруме"),
]
MANUAL_SEARCH_ALIASES = [
    ("Картахена", "CTG"),
    ("Занзибар", "ZNZ"),
    # project-approved: French search aliases
    ("Le Caire", "CAI"),
    ("Le Cap", "CPT"),
    ("Saint-Pétersbourg", "LED"),
]


def test_the_approved_list_has_22_names_for_20_places() -> None:
    assert len(APPROVED_MANUAL_NAMES) == 22
    assert len({(code, lang) for code, lang, _ in APPROVED_MANUAL_NAMES}) == 22
    assert len({code for code, _, _ in APPROVED_MANUAL_NAMES}) == 20


@pytest.mark.parametrize(("code", "language", "name"), APPROVED_MANUAL_NAMES)
def test_approved_manual_name_is_shown_exactly(
    service: PlacesService, code: str, language: str, name: str
) -> None:
    shown = service.get(code, language)
    assert shown is not None
    assert shown.name == name
    assert shown.display_lang == language
    assert shown.display_name == f"{name} ({code})"


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(("alias", "code"), MANUAL_SEARCH_ALIASES)
def test_manual_search_alias_finds_the_place_in_every_language(
    service: PlacesService, alias: str, code: str, language: str
) -> None:
    for query in (alias, alias.lower(), f"  {alias.upper()} "):
        assert _codes(service.find(query, language)) == [code]


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(("alias", "code"), MANUAL_SEARCH_ALIASES)
def test_manual_search_alias_is_never_displayed(
    service: PlacesService, alias: str, code: str, language: str
) -> None:
    [found] = service.find(alias, language)
    place = service.catalog.by_code[code]
    assert found.display_name == f"{place.names[language]} ({code})"
    assert normalize(alias) not in normalize(found.display_name).split()
    assert service.get(code, language) == found


def test_manual_aliases_are_catalog_aliases_and_the_project_alias_is_unchanged() -> None:
    catalog = load_catalog()
    assert catalog.by_code["CTG"].aliases["ru"] == ("Картахена",)
    assert catalog.by_code["ZNZ"].aliases["ru"] == ("Занзибар",)
    assert catalog.by_code["CAI"].aliases["fr"][-1] == "Le Caire"
    assert catalog.by_code["CPT"].aliases["fr"][-1] == "Le Cap"
    assert catalog.by_code["LED"].aliases["fr"][-1] == "Saint-Pétersbourg"
    assert dict(PROJECT_SEARCH_ALIASES) == {"GVA": ("Женева",)}


# French city names approved as search aliases.
FRENCH_ALIAS_QUERIES = [
    ("Le Caire", "CAI"),
    ("le caire", "CAI"),
    ("LE CAIRE", "CAI"),
    ("Le Cap", "CPT"),
    ("le cap", "CPT"),
    ("Saint-Pétersbourg", "LED"),
    ("saint-pétersbourg", "LED"),
    ("saint petersbourg", "LED"),  # the existing normalization drops accents and hyphens
    ("Saint Pétersbourg", "LED"),
]


@pytest.mark.parametrize(("query", "code"), FRENCH_ALIAS_QUERIES)
def test_french_search_alias_finds_exactly_its_airport(
    service: PlacesService, query: str, code: str
) -> None:
    assert _codes(service.find(query, "fr")) == [code]


@pytest.mark.parametrize(("query", "code"), [("Caire", "CAI"), ("Cap", "CPT")])
def test_french_single_word_queries_still_find_their_airport(
    service: PlacesService, query: str, code: str
) -> None:
    assert _codes(service.find(query, "fr")) == [code]


@pytest.mark.parametrize(("query", "code"), [("Картахена", "CTG"), ("Занзибар", "ZNZ")])
def test_earlier_manual_aliases_still_work(service: PlacesService, query: str, code: str) -> None:
    for language in ("fr", "ru", "en"):
        assert _codes(service.find(query, language)) == [code]


def test_french_aliases_do_not_reveal_additional_swiss_airports(service: PlacesService) -> None:
    for query, _ in FRENCH_ALIAS_QUERIES:
        assert not {"BRN", "LUG", "SIR"} & set(_codes(service.find(query, "fr"))), query


@pytest.mark.parametrize(
    ("names", "language", "expected_lang"),
    [
        ({"fr": "F", "de": "D", "it": "I", "en": "E", "ru": "R"}, "ru", "ru"),
        ({"fr": "F", "de": "D", "it": "I", "en": "E"}, "ru", "en"),
        ({"fr": "F", "de": "D", "it": "I"}, "ru", "fr"),
        ({"de": "D", "it": "I", "ru": "R"}, "fr", "de"),
        ({"it": "I", "ru": "R"}, "de", "it"),
        ({"fr": "F", "it": "I"}, "it", "it"),
        ({"en": "E", "de": "D"}, "fr", "en"),
        ({"fr": "F"}, "en", "fr"),
        ({"it": "I"}, "xx", "it"),
    ],
)
def test_fallback_chain_user_en_fr_de_it(
    names: dict[str, str], language: str, expected_lang: str
) -> None:
    service = PlacesService(parse_catalog(_catalog(_airport("AAA", names=names))))
    place = service.get("AAA", language)
    assert place is not None
    assert place.display_lang == expected_lang
    assert place.name == names[expected_lang]  # exactly the catalog's text
    assert place.display_name == f"{names[expected_lang]} (AAA)"


def test_fallback_order_is_the_approved_one() -> None:
    assert DISPLAY_FALLBACK == ("en", "fr", "de", "it")


def test_no_name_is_invented_or_transliterated(service: PlacesService) -> None:
    for place in service.catalog.places:
        if not place.is_available:
            continue
        for language in LANGUAGES:
            shown = service.get(place.code, language)
            assert shown is not None
            assert shown.name == place.names[shown.display_lang]
            assert shown.display_name == f"{shown.name} ({place.code})"


# --- inactive places ----------------------------------------------------------------------


def test_inactive_places_are_never_returned() -> None:
    service = PlacesService(parse_catalog(_valid()))
    assert service.get("BRN", "en") is None
    assert service.find("BRN", "en") == []
    assert service.find("BRN en", "en") == []  # its name
    assert _codes(service.swiss_airports("en")) == ["ZRH"]
    # The catalog keeps it (validated), the service does not offer it.
    assert "BRN" in service.catalog.by_code


# --- loading errors -----------------------------------------------------------------------


def test_valid_synthetic_catalog_loads(tmp_path: Path) -> None:
    catalog = load_catalog(_write(tmp_path, _valid()))
    assert [p.code for p in catalog.places] == ["PAR", "CDG", "ORY", "ZRH", "BRN"]


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(CatalogError, match="not found"):
        load_catalog(tmp_path / "missing.json")


@pytest.mark.parametrize("content", [b"{not json", b"", b"\xff\xfe\x00"])
def test_invalid_json(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "places.json"
    path.write_bytes(content)
    with pytest.raises(CatalogError, match="JSON|UTF-8"):
        load_catalog(path)


@pytest.fixture
def broken() -> Iterator[dict[str, Any]]:
    yield copy.deepcopy(_valid())


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d.update(schema_version=3), "schema_version"),
        (lambda d: d.update(languages=["fr", "de"]), "languages"),
        (lambda d: d.update(places=[]), "places must be a non-empty list"),
        (lambda d: d["places"][1].pop("code"), "code must be"),
        (lambda d: d["places"][1].update(code="cd1"), "code must be"),
        (lambda d: d["places"][1].pop("kind"), "kind must be"),
        (lambda d: d["places"][1].pop("names"), "names must be an object"),
        (lambda d: d["places"][1].update(names={}), "at least one of"),
        (lambda d: d["places"][1].update(names={"ru": "Только"}), "at least one of"),
        (lambda d: d["places"][1].update(names={"en": ""}), "names.en"),
        (lambda d: d["places"][1].update(names={"es": "X", "en": "Y"}), "unsupported language"),
        (lambda d: d["places"][1].pop("country"), "country"),
        (lambda d: d["places"][1].pop("swiss_offered"), "swiss_offered"),
        (lambda d: d["places"][1].update(aliases={"en": "not a list"}), "aliases.en"),
        (lambda d: d["places"][1].update(category="destination_city"), "category"),
        (lambda d: d["places"].append(_airport("CDG", city_code="PAR")), "duplicate code CDG"),
        (lambda d: d["places"][1].update(city_code="XYZ"), "is not a city"),
        (lambda d: d["places"][1].update(city_code="ORY"), "is not a city"),
        (lambda d: d["places"][0].update(airports=["CDG"]), "ORY: city PAR does not list"),
        (lambda d: d["places"][2].update(city_code=None), "airport ORY belongs to None"),
        (lambda d: d["places"][0].update(airports=["CDG", "ORY", "LHR"]), "LHR is not"),
        (lambda d: d["places"][0].update(airports=[]), "non-empty list"),
        (lambda d: d["places"][3].update(swiss_departure=None), "swiss_departure"),
        (lambda d: d["places"][4].update(swiss_offered=True), "only a 'main'"),
        (lambda d: d["places"].append("not an object"), "must be an object"),
    ],
)
def test_invalid_catalog_is_rejected_with_a_clear_message(
    tmp_path: Path, broken: dict[str, Any], mutate: Any, message: str
) -> None:
    mutate(broken)
    path = _write(tmp_path, broken)
    with pytest.raises(CatalogError) as caught:
        load_catalog(path)
    assert message in str(caught.value)
    assert str(path) in str(caught.value)


def test_top_level_must_be_an_object() -> None:
    with pytest.raises(CatalogError, match="JSON object"):
        parse_catalog([1, 2, 3])


def test_all_problems_are_reported_together(broken: dict[str, Any]) -> None:
    broken["places"][1].pop("country")
    broken["places"][2].update(city_code="XYZ")
    with pytest.raises(CatalogError) as caught:
        parse_catalog(broken)
    text = str(caught.value)
    assert "country" in text and "XYZ" in text


@pytest.mark.skipif(os.name == "nt", reason="file permissions work differently on Windows")
def test_unreadable_file(tmp_path: Path) -> None:  # pragma: no cover - POSIX only
    path = _write(tmp_path, _valid())
    path.chmod(0)
    try:
        with pytest.raises(CatalogError, match="cannot be read"):
            load_catalog(path)
    finally:
        path.chmod(0o600)
