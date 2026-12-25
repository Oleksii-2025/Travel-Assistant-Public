"""Scripts/places/extract.py, tested offline only.

Wikidata answers come from synthetic fixtures (tests/fixtures/wikidata: fictional items
in Wikidata's formats) through ``httpx.MockTransport``: a small fake of the Wikidata API
serves search, ``prop=info``, ``wbgetentities`` and ``wbgetclaims`` answers from them.
Any real HTTP connection fails the test. The real ``data/places/selection.json`` is
checked as data.
"""

from __future__ import annotations

import email.utils
import functools
import importlib.util
import json
import re
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import httpx
import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "places" / "extract.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "wikidata"
PHASE1 = datetime(2026, 11, 30, 12, 0, 5, 123, tzinfo=UTC)
PHASE2 = datetime(2026, 11, 30, 12, 30, 0, tzinfo=UTC)
AS_OF = date(2026, 11, 30)  # the date closures are judged on in build tests


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("places_extract", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses need the module registered
    spec.loader.exec_module(module)
    return module


ex = _load_script()

TEST_MAIN = ("SSA", "BSL")  # the synthetic stand-ins for ZRH, GVA, BSL
# A placeholder project URL for the tests only (example.org-style; never contacted).
TEST_CONTACT = "https://github.com/example-owner"
TEST_AGENT = ex.build_user_agent(TEST_CONTACT)
TEST_SELECTION: dict[str, Any] = {
    "schema_version": 2,
    "languages": ["fr", "de", "it", "en", "ru"],
    "regions": ["europe", "north_america", "south_america", "asia", "africa", "oceania"],
    "airport_classes": {"Q1248784": "airport", "Q644371": "intl", "Q62447": "aerodrome"},
    "countries": {"CH": "europe", "FR": "europe", "JP": "asia", "AU": "oceania"},
    "country_notes": {"AU": "synthetic note"},
    "swiss_departure": [
        {"code": "SSA", "country": "CH", "tier": "main"},
        {"code": "BSL", "country": "FR", "tier": "main"},
    ],
    "destinations": [
        {"code": "TTA", "country": "FR"},
        {"code": "TTB", "country": "FR", "region": "oceania"},  # e.g. Tahiti: French, Oceania
        {"code": "CLO", "country": "FR"},
        {"code": "AMB", "country": "FR"},
        {"code": "WCT", "country": "FR"},
        {"code": "NOP", "country": "JP"},
        {"code": "CLS", "country": "FR"},
    ],
    "cities": [{"code": "TTC", "country": "FR", "airports": ["TTA", "TTB"]}],
}


def _parse(data: dict[str, Any]) -> Any:
    return ex.parse_selection(data, swiss_main=TEST_MAIN)


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _item(qid: str) -> dict[str, Any] | None:
    path = FIXTURES / f"entity_{qid}.json"
    return json.loads(path.read_text(encoding="utf-8"))["entities"][qid] if path.exists() else None


class FakeWikidata:
    """Answers like the Wikidata API, from the fixtures. Records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.search_override: dict[str, list[str]] = {}
        self.search_pages: dict[str, list[list[str]]] = {}  # paged search results
        # Answers (or raised network errors) before the real one, per searched code.
        self.before: dict[str, list[httpx.Response | Exception]] = {}
        # Errors raised for phase 2 requests, keyed "aliases:<first id>" (labels batch),
        # "claims:<first id>" (claims batch) or "wbgetclaims:<entity>:<property>".
        self.fail: dict[str, list[Exception]] = {}
        self.redirects: dict[str, str] = {}
        self.lengths: dict[str, int] = {}
        # wbgetclaims answers replacing the fixtures, keyed "<entity>:<property>".
        self.claims_override: dict[str, dict[str, Any]] = {}

    def _paged(self, code: str, offset: int) -> dict[str, Any]:
        """Like the API: pages of hits; "continue" with the next sroffset until the end."""
        pages = self.search_pages[code]
        starts = [sum(len(p) for p in pages[:i]) for i in range(len(pages))]
        index = starts.index(offset)
        payload: dict[str, Any] = {
            "query": {
                "searchinfo": {"totalhits": sum(len(p) for p in pages)},
                "search": [{"ns": 0, "title": q} for q in pages[index]],
            }
        }
        if index + 1 < len(pages):
            payload["continue"] = {"sroffset": starts[index + 1], "continue": "-||"}
        return payload

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == "www.wikidata.org" and request.url.path == "/w/api.php"
        params = request.url.params
        action = params["action"]
        if action == "query" and params.get("list") == "search":
            code = params["srsearch"].rsplit("=", 1)[1]
            if self.before.get(code):
                item = self.before[code].pop(0)  # e.g. a 429 or a time-out before the answer
                if isinstance(item, Exception):
                    raise item
                return item
            if code in self.search_pages:
                return httpx.Response(200, json=self._paged(code, int(params.get("sroffset", 0))))
            if code in self.search_override:
                hits = [{"ns": 0, "title": q} for q in self.search_override[code]]
                return httpx.Response(200, json={"query": {"search": hits}})
            path = FIXTURES / f"search_{code}.json"
            return httpx.Response(200, json=_fixture(path.name)) if path.exists() else _empty()
        if action == "query" and params.get("prop") == "info":
            return httpx.Response(200, json=self._info(params["titles"].split("|")))
        if action in ("wbgetentities", "wbgetclaims"):
            key = (
                f"{params['props'].split('|')[-1]}:{params['ids'].split('|')[0]}"
                if action == "wbgetentities"
                else f"wbgetclaims:{params['entity']}:{params['property']}"
            )
            if self.fail.get(key):
                raise self.fail[key].pop(0)  # e.g. a time-out on one phase 2 request
        if action == "wbgetentities":
            assert "languagefallback" not in params  # a missing label must stay missing
            return httpx.Response(200, json=self._entities(params))
        if action == "wbgetclaims":
            return httpx.Response(200, json=self._claims(params["entity"], params["property"]))
        return httpx.Response(400)

    def _info(self, titles: list[str]) -> dict[str, Any]:
        pages, redirects = [], []
        for title in titles:
            target = self.redirects.get(title, title)
            if target != title:
                redirects.append({"from": title, "to": target})
            item = _item(target)
            if item is None:
                pages.append({"ns": 0, "title": target, "missing": True})
                continue
            length = self.lengths.get(target, len(json.dumps(item)))
            pages.append(
                {"ns": 0, "title": target, "lastrevid": item["lastrevid"], "length": length}
            )
        query: dict[str, Any] = {"pages": pages}
        if redirects:
            query["redirects"] = redirects
        return {"batchcomplete": True, "query": query}

    def _entities(self, params: httpx.QueryParams) -> dict[str, Any]:
        props = set(params["props"].split("|"))
        languages = set(params["languages"].split("|")) if "languages" in params else None
        entities: dict[str, Any] = {}
        for qid in params["ids"].split("|"):
            item = _item(qid)
            if item is None:
                entities[qid] = {"id": qid, "missing": ""}
                continue
            entity: dict[str, Any] = {"type": "item", "id": qid}
            if "info" in props:
                entity.update(lastrevid=item["lastrevid"], modified=item["modified"])
            for part in ("labels", "aliases"):
                if part in props:
                    entity[part] = {
                        lang: value
                        for lang, value in item[part].items()
                        if languages is None or lang in languages
                    }
            if "claims" in props:
                entity["claims"] = item["claims"]
            entities[qid] = entity
        return {"success": 1, "entities": entities}

    def _claims(self, qid: str, prop: str) -> dict[str, Any]:
        if f"{qid}:{prop}" in self.claims_override:
            return self.claims_override[f"{qid}:{prop}"]
        path = FIXTURES / f"claims_{qid}_{prop}.json"
        if path.exists():
            return _fixture(path.name)
        item = _item(qid) or {"claims": {}}
        return {"claims": {prop: item["claims"][prop]} if prop in item["claims"] else {}}

    def of(self, **match: str) -> list[httpx.Request]:
        return [r for r in self.requests if all(r.url.params.get(k) == v for k, v in match.items())]


def _empty() -> httpx.Response:
    return httpx.Response(200, json={"query": {"search": []}})


@pytest.fixture(autouse=True)
def _no_real_network() -> Iterator[None]:
    """Safety net: no test may open a real HTTP connection (MockTransport is allowed)."""

    def refuse(*args: object, **kwargs: object) -> httpx.Response:
        raise AssertionError("real network access in tests")

    with patch.object(httpx.HTTPTransport, "handle_request", refuse):
        yield


@pytest.fixture
def api() -> FakeWikidata:
    return FakeWikidata()


def _client(api: FakeWikidata, **limits: int) -> tuple[Any, list[float], httpx.Client]:
    pauses: list[float] = []
    http = httpx.Client(transport=httpx.MockTransport(api), headers={"User-Agent": TEST_AGENT})
    return ex.WikidataClient(http, sleep=pauses.append, **limits), pauses, http


@pytest.fixture
def selection() -> Any:
    return _parse(TEST_SELECTION)


@pytest.fixture
def candidates(api: FakeWikidata, selection: Any) -> dict[str, Any]:
    client, _, http = _client(api)
    with http:
        return ex.fetch_candidates(selection, client, PHASE1)


@pytest.fixture
def snapshot(api: FakeWikidata, candidates: dict[str, Any]) -> dict[str, Any]:
    client, _, http = _client(api)
    with http:
        return ex.fetch_details(candidates, client, PHASE2)


def _build(selection: Any, snapshot: dict[str, Any]) -> tuple[dict[str, Any], Any]:
    return ex.build(selection, snapshot, AS_OF)


# A synthetic manual names file for the synthetic catalog: TTA has no Russian label.
TEST_MANUAL: dict[str, Any] = {
    "schema_version": 1,
    "kind": "manual_place_texts",
    "approved_by": "project",
    "approved_at": "2026-12-05",
    "note": "synthetic manual names for tests",
    "names": {"TTA": {"ru": "Тестовый аэропорт А"}},
    "search_aliases": {"TTB": {"ru": ["Бэ-город"]}},
}


@pytest.fixture(autouse=True)
def _synthetic_manual_file(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """The build command reads MANUAL_NAMES: in tests, the synthetic file above (the
    real data/places/manual_names.json names places the synthetic catalog has not)."""
    path = tmp_path_factory.mktemp("manual") / "manual_names.json"
    path.write_text(ex.dump_json(TEST_MANUAL), encoding="utf-8")
    with patch.object(ex, "MANUAL_NAMES", path):
        yield path


# --- the real selection.json -----------------------------------------------------------------


def test_real_selection_is_valid_and_has_the_agreed_shape() -> None:
    selection = ex.load_selection()
    by_code = {a.code: a for a in selection.airports}

    assert [a.code for a in selection.airports if a.swiss_offered] == ["ZRH", "GVA", "BSL"]
    assert [a.code for a in selection.airports if a.swiss_tier == "additional"] == [
        "BRN",
        "LUG",
        "SIR",
    ]
    assert not {"MLH", "EAP"} & set(selection.codes)  # project decision: Basel = BSL only
    assert by_code["BSL"].country == "FR" and by_code["BSL"].swiss_offered  # French soil
    assert all(a.category == "destination" for a in selection.airports if not a.swiss_tier)
    cities = {c.code: c.airports for c in selection.cities}
    assert cities["LON"] == ("LHR", "LGW", "LCY", "STN", "LTN", "SEN")
    assert cities["PAR"][:2] == ("CDG", "ORY")
    assert cities["MIL"] == ("MXP", "LIN", "BGY")
    assert not set(cities) & set(by_code)  # city codes never equal an airport code
    assert all(re.fullmatch(r"[A-Z]{3}", code) for code in selection.codes)
    assert len(selection.codes) == len(set(selection.codes))


def test_real_selection_covers_every_continent() -> None:
    selection = ex.load_selection()
    cov = ex.coverage(selection)

    for region in ex.REGIONS:
        assert cov.places[region]["airports"] >= 5, region
    countries = {a.country for a in selection.airports}
    assert {"US", "CA", "MX", "BR", "AR", "CL", "PE", "CO"} <= countries
    assert {"JP", "CN", "IN", "TH", "KR", "AE", "EG", "MA", "TN", "ZA", "AU", "NZ"} <= countries
    assert {"RU", "GB", "ES", "IT", "DE", "FR"} <= countries
    assert all(a.country in selection.countries for a in selection.airports)
    # Every listed country is covered or explicitly reported as not covered.
    listed = {c for cs in cov.covered.values() for c in cs} | {
        c for cs in cov.uncovered.values() for c in cs
    }
    assert listed == set(selection.countries)


APPROVED_ADDITIONS = {
    "europe": "SKG JTR JMK KGS CHQ TIV PUY ZAD OHD GDN CLJ RVN TOS",
    "asia": "ADB DLM BJV ESB MAA HYD COK CNX USM DAD CEB ISB LHE KHI DAC EBL",
    "africa": "LXR RMF MIR AGA TNG MBA DAR KGL EBB BJL BVC RUN LAD MPM VFA",
    "north_america": "PHX SAN FLL MSP DTW CLT SLC YOW GDL NAS BGI POS GUA SAL",
    "south_america": "CTG MDE CUZ GPS COR MDZ IGR GEO PBM",
    "oceania": "ADL CNS CHC ZQN NOU APW TBU",
}


def test_real_selection_has_the_approved_additions_in_their_regions() -> None:
    selection = ex.load_selection()
    by_code = {a.code: a for a in selection.airports}

    for region, codes in APPROVED_ADDITIONS.items():
        for code in codes.split():
            assert by_code[code].region == region, code
            assert by_code[code].category == "destination", code
    assert by_code["RUN"].country == "FR" and by_code["NOU"].country == "FR"  # territories
    assert "ULN" not in by_code  # held back for the project decision
    raw = json.loads(ex.SELECTION.read_text(encoding="utf-8"))
    assert [p["code"] for p in raw["pending_codes"]] == ["ULN"]
    assert not {"HOU", "BUH", "YMQ"} & {c.code for c in selection.cities}
    assert len(selection.cities) == 18


def test_real_selection_counts_per_region() -> None:
    selection = ex.load_selection()
    cov = ex.coverage(selection)

    assert len(selection.airports) == 310 and len(selection.cities) == 18
    assert {r: cov.places[r]["airports"] for r in ex.REGIONS} == {
        "europe": 117,
        "north_america": 47,
        "south_america": 24,
        "asia": 69,
        "africa": 39,
        "oceania": 14,
    }
    assert {r: cov.places[r]["cities"] for r in ex.REGIONS} == {
        "europe": 6,
        "north_america": 4,
        "south_america": 3,
        "asia": 5,
        "africa": 0,
        "oceania": 0,
    }
    assert sum(len(c) for c in cov.covered.values()) + sum(
        len(c) for c in cov.uncovered.values()
    ) == len(selection.countries)


def test_real_selection_integrity() -> None:
    selection = ex.load_selection()
    airport_codes = [a.code for a in selection.airports]
    city_codes = [c.code for c in selection.cities]

    assert len(airport_codes) == len(set(airport_codes))  # every airport once
    assert not set(airport_codes) & set(city_codes)  # no airport/city code overlap
    assert all(a.region in ex.REGIONS for a in selection.airports)  # every airport has a region
    assert all(a.country in selection.countries for a in selection.airports)  # valid country
    assert [a.code for a in selection.airports if a.swiss_tier == "main"] == ["ZRH", "GVA", "BSL"]
    linked = [code for c in selection.cities for code in c.airports]
    assert set(linked) <= set(airport_codes) and len(linked) == len(set(linked))


def test_coverage_counts_places_in_their_own_region() -> None:
    cov = ex.coverage(_parse(TEST_SELECTION))

    assert cov.places["europe"] == {"airports": 7, "cities": 1}
    assert cov.places["oceania"] == {"airports": 1, "cities": 0}  # TTB's region override
    assert cov.places["asia"] == {"airports": 1, "cities": 0}
    assert cov.covered["europe"] == ["CH", "FR"]  # the country still counts in its region
    assert cov.uncovered["oceania"] == ["AU"]
    only = ex.coverage(_parse(TEST_SELECTION), ["SSA"])
    assert only.covered["europe"] == ["CH"] and only.uncovered["asia"] == ["JP"]


def test_coverage_command_is_offline(capsys: pytest.CaptureFixture[str]) -> None:
    assert ex.main(["coverage"]) == 0
    out = capsys.readouterr().out
    assert "| oceania |" in out and "not covered" in out


def test_real_selection_file_is_canonical_json() -> None:
    text = ex.SELECTION.read_text(encoding="utf-8")
    assert "\r" not in text and text.endswith("\n")
    json.loads(text)


def test_fixture_files_are_valid_json() -> None:
    for path in FIXTURES.glob("*.json"):
        json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"schema_version": 1}, "schema_version"),
        ({"languages": ["fr", "de", "it", "en"]}, "languages"),
        ({"regions": ["europe"]}, "regions"),
        ({"airport_classes": {}}, "airport_classes"),
        ({"countries": {"CH": "atlantis"}}, "invalid country entry"),
        ({"destinations": [{"code": "zrh", "country": "CH"}]}, "invalid airport code"),
        ({"destinations": [{"code": "ZRH", "country": "CHE"}]}, "invalid country"),
        ({"destinations": [{"code": "ZZZ", "country": "US"}]}, "no region"),
        ({"destinations": [{"code": "ZZZ", "country": "US", "region": "oceania"}]}, "not listed"),
        (
            {"destinations": [{"code": "TTA", "country": "FR"}, {"code": "TTA", "country": "FR"}]},
            "duplicate codes",
        ),
        (
            {"swiss_departure": [{"code": "SSA", "country": "CH", "tier": "first"}]},
            "invalid Swiss tier",
        ),
        (
            {"swiss_departure": [{"code": "SSA", "country": "CH", "tier": "main"}]},
            "main Swiss departure airports must be",
        ),
        ({"cities": [{"code": "TTC", "country": "FR", "airports": []}]}, "lists no airports"),
        (
            {"cities": [{"code": "TTC", "country": "FR", "airports": ["XYZ"]}]},
            "unknown airports",
        ),
    ],
)
def test_malformed_selection_is_rejected(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ex.SelectionError, match=message):
        _parse({**TEST_SELECTION, **change})


# --- reading answers ------------------------------------------------------------------------


def test_iata_codes_keep_every_non_deprecated_value() -> None:
    statements = _item("Q9020")["claims"]["P238"]  # BSL normal, MLH normal, EAP preferred

    assert ex.statement_values(statements, truthy=False) == ["BSL", "EAP", "MLH"]
    assert ex.statement_values(statements, truthy=True) == ["EAP"]  # why P238 must not be truthy
    old = _item("Q9001")["claims"]["P238"]  # SSA normal, OLD deprecated
    assert ex.statement_values(old, truthy=False) == ["SSA"]
    assert ex.deprecated_values(old) == ["OLD"]


def test_country_is_the_current_value_only() -> None:
    city = _item("Q9010")["claims"]["P17"]  # one value plus a "no value" snak
    assert ex.statement_values(city, truthy=True) == ["Q9101"]


def test_page_info_gives_sizes_missing_items_and_redirects() -> None:
    info = ex.parse_page_info(_fixture("sample_query_info.json"))

    assert info.pages == {"Q9001": {"length": 4321, "lastrevid": 1001}}
    assert info.missing == ["Q9031"]
    assert info.redirects == {"Q9030": "Q9001"}


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"query": {"pages": {}}},
        {"query": {"pages": [{"title": "Q1"}]}},  # no length
        {"query": {"pages": [{"title": "Main Page", "length": 1}]}},
    ],
)
def test_unexpected_page_info_is_refused(payload: dict[str, Any]) -> None:
    with pytest.raises(ex.FetchError):
        ex.parse_page_info(payload)


def test_entities_answer_is_checked() -> None:
    labels = ex.parse_entities(_fixture("sample_wbgetentities_labels.json"), ["Q9002"])
    assert labels["Q9002"]["labels"]["mul"]["value"] == "Test A"

    with pytest.raises(ex.FetchError, match="missing"):
        ex.parse_entities(_fixture("sample_wbgetentities_missing.json"), ["Q9032"])
    with pytest.raises(ex.FetchError, match="answered as"):
        ex.parse_entities({"entities": {"Q1": {"id": "Q2"}}}, ["Q1"])
    with pytest.raises(ex.FetchError):
        ex.parse_entities({"no": "entities"}, ["Q1"])


def test_trim_keeps_five_languages_and_never_fills_gaps() -> None:
    entity = _fixture("sample_wbgetentities_labels.json")["entities"]["Q9002"]
    trimmed = ex.trim("Q9002", entity, _item("Q9002")["claims"], {"length": 10})

    assert trimmed["labels"] == {"fr": "Aéroport A", "en": "Airport A"}
    assert trimmed["mul_label"] == "Test A"  # kept apart, only a hint for the report
    assert trimmed["aliases"] == {"de": ["Flughafen A-Stadt"]}
    assert trimmed["page_length"] == 10
    assert trimmed["claims"]["P931"] == ["Q9010"]


def test_trim_cleans_text_and_records_deprecated_codes() -> None:
    item = _item("Q9001")
    trimmed = ex.trim("Q9001", item, item["claims"], {"length": 1}, redirected_from="Q9030")

    assert trimmed["labels"]["de"] == "Flughafen Teststadt"  # double space collapsed
    assert "es" not in trimmed["labels"]
    assert trimmed["aliases"] == {"de": ["Testflughafen", "Teststadt"]}  # dedup, clean, sorted
    assert trimmed["claims"]["P238"] == ["SSA"]
    assert trimmed["deprecated_iata"] == ["OLD"]
    assert trimmed["redirected_from"] == "Q9030"


def test_iso_code_needs_exactly_one_current_value() -> None:
    assert ex.iso_from_claims(_fixture("claims_Q9101_P297.json")) == "FR"  # deprecated FX ignored
    assert ex.iso_from_claims({"claims": {}}) is None
    ch = _fixture("claims_Q9100_P297.json")["claims"]["P297"]
    fr = _fixture("claims_Q9101_P297.json")["claims"]["P297"][0]
    assert ex.iso_from_claims({"claims": {"P297": ch * 2}}) == "CH"
    assert ex.iso_from_claims({"claims": {"P297": [*ch, fr]}}) is None


# --- phase 1 --------------------------------------------------------------------------------


def test_plan_lists_one_search_per_code_offline() -> None:
    selection = ex.load_selection()
    lines = [ex.render(params) for params in ex.plan_candidates(selection)]

    assert len(lines) == len(set(lines)) == len(selection.codes) == 328
    assert all(line.startswith(ex.API_URL + "?action=query&list=search") for line in lines)
    assert any("haswbstatement%3AP238%3DBSL" in line for line in lines)


def test_phase1_searches_and_page_sizes(
    api: FakeWikidata, candidates: dict[str, Any], selection: Any
) -> None:
    assert len(api.of(list="search")) == len(selection.codes) == 10
    [info] = api.of(prop="info")  # 10 candidates fit in one batch
    assert info.url.params["redirects"] == "1"
    assert candidates["requests"]["count"] == 11
    assert candidates["retrieved_at"] == "2026-11-30T12:00:05+00:00"
    assert candidates["searches"]["AMB"] == ["Q9005", "Q9006"]
    assert candidates["searches"]["NOP"] == []
    assert candidates["searches"]["BSL"] == ["Q9020"]
    assert set(candidates["pages"]) == {
        "Q9001", "Q9002", "Q9003", "Q9004", "Q9005", "Q9006", "Q9007", "Q9008", "Q9010", "Q9020",
    }  # fmt: skip
    assert all(page["length"] > 0 for page in candidates["pages"].values())
    for request in api.requests:
        agent = request.headers["User-Agent"]
        assert agent == TEST_AGENT  # the agreed User-Agent on every request
        assert request.method == "GET"
        assert not any(p in request.url.params for p in ("ids", "entity"))  # no item data yet


def test_phase1_is_sequential_and_polite(api: FakeWikidata, selection: Any) -> None:
    client, pauses, http = _client(api)
    with http:
        ex.fetch_candidates(selection, client, PHASE1)
    assert pauses == [ex.REQUEST_DELAY_SECONDS] * (len(api.requests) - 1)


def test_phase1_follows_redirects_and_drops_missing_items(
    api: FakeWikidata, selection: Any
) -> None:
    api.search_override["SSA"] = ["Q9030", "Q9031"]  # Q9030 -> Q9001; Q9031 deleted
    api.redirects["Q9030"] = "Q9001"
    client, _, http = _client(api)
    with http:
        found = ex.fetch_candidates(selection, client, PHASE1)

    assert found["searches"]["SSA"] == ["Q9001"]
    assert found["redirects"] == {"Q9030": "Q9001"}
    assert found["missing"] == ["Q9031"]


def test_phase1_summary_shows_qids_sizes_and_the_phase2_plan(candidates: dict[str, Any]) -> None:
    text = "\n".join(ex.describe_candidates(candidates))
    size = candidates["pages"]["Q9020"]["length"]

    assert f"  BSL: Q9020: {size}" in text
    assert "  NOP: none" in text
    assert "Phase 2 plan: 2 requests known now (1 label batches, 1 claim batches" in text
    assert "action=wbgetentities" in text and "languages=fr%7Cde%7Cit%7Cen%7Cru%7Cmul" in text


# --- phase 1: search pagination ------------------------------------------------------


def _page(titles: list[str], *, cont: object = None, total: int | None = None) -> dict[str, Any]:
    query: dict[str, Any] = {"search": [{"ns": 0, "title": t} for t in titles]}
    if total is not None:
        query["searchinfo"] = {"totalhits": total}
    payload: dict[str, Any] = {"query": query}
    if cont is not None:
        payload["continue"] = cont
    return payload


def _search_with(pages: list[dict[str, Any]]) -> tuple[Any, list[httpx.Request]]:
    """A client whose successive search answers are ``pages`` (then a test failure)."""
    answers = iter(pages)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=next(answers))

    http = httpx.Client(transport=httpx.MockTransport(handler))
    return ex.WikidataClient(http, sleep=lambda s: None), seen


def test_search_follows_every_page_and_counts_duplicates_once() -> None:
    client, seen = _search_with(
        [
            _page(["Q1", "Q2"], cont={"sroffset": 2, "continue": "-||"}, total=5),
            _page(["Q2", "Q3"], cont={"sroffset": 4, "continue": "-||"}, total=5),
            _page(["Q4"], total=5),
        ]
    )
    assert ex.search_all(client, "AAA") == ["Q1", "Q2", "Q3", "Q4"]
    assert [r.url.params.get("sroffset") for r in seen] == [None, "2", "4"]
    assert all(r.url.params["continue"] == "-||" for r in seen[1:])  # continuation passed back


def test_search_without_totalhits_ends_with_the_last_page() -> None:
    client, _ = _search_with([_page(["Q1"], cont={"sroffset": 1}), _page(["Q2"])])
    assert ex.search_all(client, "AAA") == ["Q1", "Q2"]


def test_paged_results_keep_ambiguity_visible(api: FakeWikidata, selection: Any) -> None:
    api.search_pages["AMB"] = [["Q9005"], ["Q9006"]]  # the two airports on separate pages
    client, _, http = _client(api)
    with http:
        found = ex.fetch_candidates(selection, client, PHASE1)
        snapshot = ex.fetch_details(found, client, PHASE2)

    assert found["searches"]["AMB"] == ["Q9005", "Q9006"]
    assert len(api.of(list="search", srsearch="haswbstatement:P238=AMB")) == 2
    _, report = _build(selection, snapshot)
    assert report.excluded["AMB"] == "ambiguous: several airport items carry AMB (Q9005, Q9006)"


@pytest.mark.parametrize(
    ("pages", "message"),
    [
        (  # totalhits says more than was received, without a continuation
            [_page(["Q1"], total=3)],
            "totalhits 3 but only 1 hits received",
        ),
        (  # the same continuation twice
            [
                _page(["Q1"], cont={"sroffset": 1, "continue": "-||"}),
                _page(["Q2"], cont={"sroffset": 1, "continue": "-||"}),
            ],
            "repeated continuation",
        ),
        (  # an empty page that still continues
            [_page([], cont={"sroffset": 5, "continue": "-||"})],
            "empty page but the result continues",
        ),
        (  # a continuation that goes backwards
            [
                _page(["Q1", "Q2"], cont={"sroffset": 2}),
                _page(["Q3"], cont={"sroffset": 1}),
            ],
            "does not advance",
        ),
        ([_page(["Q1"], cont="next")], "invalid search continuation"),
        ([_page(["Q1"], cont={})], "invalid search continuation"),
        ([_page(["Q1"], cont={"sroffset": [1]})], "invalid search continuation"),
        ([{"query": {"search": "Q1"}}], "unexpected search response"),
        ([{"query": {"search": [], "searchinfo": {"totalhits": -1}}}], "invalid searchinfo"),
    ],
)
def test_search_refuses_incomplete_or_broken_results(
    pages: list[dict[str, Any]], message: str
) -> None:
    client, _ = _search_with(pages)
    with pytest.raises(ex.FetchError, match=message):
        ex.search_all(client, "AAA")


def test_search_stops_at_the_result_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ex, "MAX_SEARCH_RESULTS", 3)
    client, seen = _search_with(
        [
            _page(["Q1", "Q2"], cont={"sroffset": 2}),
            _page(["Q3", "Q4"], cont={"sroffset": 4}),
            _page(["Q5"]),
        ]
    )
    with pytest.raises(ex.FetchError, match="more than 3 results; incomplete"):
        ex.search_all(client, "AAA")
    assert len(seen) == 2  # stopped instead of returning a partial list


def test_search_exactly_at_the_guard_is_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ex, "MAX_SEARCH_RESULTS", 3)
    client, _ = _search_with([_page(["Q1", "Q2"], cont={"sroffset": 2}), _page(["Q3"], total=3)])
    assert ex.search_all(client, "AAA") == ["Q1", "Q2", "Q3"]


def test_search_stops_at_the_page_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ex, "MAX_SEARCH_PAGES", 2)
    client, _ = _search_with(
        [
            _page(["Q1"], cont={"sroffset": 1}),
            _page(["Q2"], cont={"sroffset": 2}),
            _page(["Q3"]),
        ]
    )
    with pytest.raises(ex.FetchError, match="more than 2 pages; incomplete"):
        ex.search_all(client, "AAA")


def _offline_cli(api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run the CLI against the fake API: no pauses, files in ``tmp_path``."""
    original = ex.WikidataClient
    monkeypatch.setattr(ex, "WikidataClient", functools.partial(original, sleep=lambda s: None))
    monkeypatch.setattr(
        ex,
        "_http_client",
        lambda agent: httpx.Client(
            transport=httpx.MockTransport(api), headers={"User-Agent": agent}
        ),
    )
    monkeypatch.setattr(ex, "load_selection", lambda: _parse(TEST_SELECTION))
    path = tmp_path / "wikidata_candidates.json"
    monkeypatch.setattr(ex, "CANDIDATES", path)
    monkeypatch.setattr(ex, "DIAGNOSTICS", tmp_path / "fetch_diagnostics.json")
    monkeypatch.setattr(ex, "CHECKPOINT", tmp_path / "wikidata_candidates.checkpoint.json")
    return path


BUILD = ["build", "--as-of", "2026-11-30"]
FETCH_CANDIDATES = ["fetch-candidates", "--confirm-network", "--contact-url", TEST_CONTACT]


def test_incomplete_search_writes_no_candidates_file(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _offline_cli(api, tmp_path, monkeypatch)
    monkeypatch.setattr(ex, "MAX_SEARCH_RESULTS", 1)
    api.search_pages["AMB"] = [["Q9005"], ["Q9006"]]

    with pytest.raises(ex.FetchError, match="incomplete"):
        ex.main(FETCH_CANDIDATES)
    assert not path.exists()
    [run] = json.loads((tmp_path / "fetch_diagnostics.json").read_text(encoding="utf-8"))["runs"]
    assert run["result"] == "failed" and "incomplete" in run["failure"]


def test_complete_search_writes_the_candidates_file(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _offline_cli(api, tmp_path, monkeypatch)
    api.search_pages["AMB"] = [["Q9005"], ["Q9006"]]

    assert ex.main(FETCH_CANDIDATES) == 0
    candidates = json.loads(path.read_text(encoding="utf-8"))
    assert candidates["searches"]["AMB"] == ["Q9005", "Q9006"]
    assert candidates["user_agent"] == TEST_AGENT
    assert not (tmp_path / "fetch_diagnostics.json").exists()  # no limits hit, no failure


# --- phase 2 --------------------------------------------------------------------------------


def test_phase2_batches_labels_and_claims(
    api: FakeWikidata, candidates: dict[str, Any], snapshot: dict[str, Any]
) -> None:
    place_labels, country_labels = api.of(action="wbgetentities", props="info|labels|aliases")
    [claims] = api.of(action="wbgetentities", props="claims")
    countries = api.of(action="wbgetclaims", property="P297")
    for labels in (place_labels, country_labels):
        assert labels.url.params["languages"] == "fr|de|it|en|ru|mul"
    assert len(place_labels.url.params["ids"].split("|")) == 10
    assert country_labels.url.params["ids"] == "Q9100|Q9101"
    assert len(claims.url.params["ids"].split("|")) == 10
    assert sorted(r.url.params["entity"] for r in countries) == ["Q9100", "Q9101"]
    assert snapshot["requests"]["count"] == 11 + 5  # phase 1 + phase 2
    assert snapshot["candidates_retrieved_at"] == "2026-11-30T12:00:05+00:00"
    assert snapshot["retrieved_at"] == "2026-11-30T12:30:00+00:00"
    assert snapshot["countries"]["Q9100"]["iso2"] == "CH"
    assert snapshot["countries"]["Q9101"] == {
        "iso2": "FR",
        "iso2_source": "P297",
        "iso2_deprecated": [{"value": "FX", "intended_subject": [], "reason": []}],
        "iso2_via": None,
        "iso2_note": None,
        "labels": {"fr": "Autreterre", "de": "Andersland", "it": "Altraterra", "en": "Otherland"},
        "mul_label": "Otherland",
    }
    assert "descriptions" not in json.dumps(snapshot) and "sitelinks" not in json.dumps(snapshot)


def test_phase2_refuses_to_start_above_the_download_limit(
    api: FakeWikidata, candidates: dict[str, Any]
) -> None:
    estimate = ex.estimate_details_bytes(candidates, ex.plan_details(candidates))
    before = len(api.requests)  # phase 1 requests of the fixture
    client, _, http = _client(api, max_total_bytes=estimate - 1)
    with http, pytest.raises(ex.FetchError, match="--max-total-mb"):
        ex.fetch_details(candidates, client, PHASE2)
    assert len(api.requests) == before  # nothing of phase 2 was requested


def test_phase2_estimate_bounds_the_real_download(
    api: FakeWikidata, candidates: dict[str, Any]
) -> None:
    estimate = ex.estimate_details_bytes(candidates, ex.plan_details(candidates))
    client, _, http = _client(api)
    with http:
        ex.fetch_details(candidates, client, PHASE2)
    assert client.log.bytes <= estimate


def test_large_items_get_their_claims_per_property_with_the_same_result(
    api: FakeWikidata, candidates: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, http = _client(api)
    with http:
        batched = ex.fetch_details(candidates, client, PHASE2)

    big = dict(candidates)
    big["pages"] = {**candidates["pages"], "Q9010": {"length": 10**7, "lastrevid": 1010}}
    plan = ex.plan_details(big)
    assert plan.large == ["Q9010"]
    assert all("Q9010" not in batch for batch in plan.claim_batches)

    api.requests.clear()
    client, _, http = _client(api)
    with http:
        per_property = ex.fetch_details(big, client, PHASE2)

    per_prop_requests = api.of(action="wbgetclaims", entity="Q9010")
    assert sorted(r.url.params["property"] for r in per_prop_requests) == sorted(ex.KEPT_CLAIMS)
    # Same checks possible: the trimmed claims are identical either way.
    assert per_property["entities"]["Q9010"]["claims"] == batched["entities"]["Q9010"]["claims"]


def test_claim_batches_respect_count_and_size_limits(
    candidates: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ex, "BATCH_SIZE", 4)
    sizes = {q: {"length": 300, "lastrevid": 1} for q in candidates["pages"]}
    monkeypatch.setattr(ex, "CLAIMS_BATCH_BYTES", 1000)
    plan = ex.plan_details({**candidates, "pages": sizes})

    assert [len(b) for b in plan.label_batches] == [4, 4, 2]
    assert [len(b) for b in plan.claim_batches] == [3, 3, 3, 1]  # 3 x 300 <= 1000
    every = [q for b in plan.claim_batches for q in b]
    assert every == sorted(every, key=lambda q: int(q[1:])) and len(every) == 10


def test_phase2_reads_only_the_candidates_file_qids(
    api: FakeWikidata, candidates: dict[str, Any], snapshot: dict[str, Any]
) -> None:
    asked = {q for r in api.of(action="wbgetentities") for q in r.url.params["ids"].split("|")}
    countries = set(snapshot["countries"])  # learnt from the claims, labels only
    assert asked == set(candidates["pages"]) | countries
    assert set(snapshot["entities"]) == set(candidates["pages"])


# --- limits and errors ------------------------------------------------------------------------


NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)
OK = {"ok": 1}


def _limited(*responses: httpx.Response) -> tuple[Any, list[float], list[httpx.Request]]:
    """A client answering ``responses`` in order (then OK), with a fixed clock."""
    answers = iter(responses)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return next(answers, httpx.Response(200, json=OK))

    pauses: list[float] = []
    http = httpx.Client(transport=httpx.MockTransport(handler), headers={"User-Agent": TEST_AGENT})
    client = ex.WikidataClient(http, sleep=pauses.append, now=lambda: NOW)
    return client, pauses, seen


def test_user_agent_follows_the_wikimedia_format() -> None:
    assert re.fullmatch(
        r"TravelAssistantPlacesExtractor/0\.4 "
        r"\(https://github\.com/example-owner; contact@example\.org; "
        r"places reference-data build from Wikidata, manual runs\) "
        r"httpx/[0-9.]+",
        TEST_AGENT,
    )
    assert ex.build_user_agent(TEST_CONTACT + "/") == TEST_AGENT  # trailing slash ignored


def test_user_agent_with_both_contacts() -> None:
    """The given profile URL and the e-mail constant, nothing else."""
    agent = ex.build_user_agent("https://github.com/example-user")

    assert agent == (
        "TravelAssistantPlacesExtractor/0.4 "
        "(https://github.com/example-user; contact@example.org; "
        "places reference-data build from Wikidata, manual runs) "
        f"httpx/{httpx.__version__}"
    )
    assert ex.PROJECT_CONTACT_EMAIL == "contact@example.org"
    assert "Travel-Assistant" not in agent  # no repository link unless given
    assert agent.count("@") == 1  # the project address only, no other e-mail
    assert agent.isascii()


@pytest.mark.parametrize(
    "email",
    [
        "",
        "not-an-address",
        "a@b",
        "a@@example.org",
        "a..b@example.org",
        "name@example.org; other@example.org",
        "Name <name@example.org>",
        "name@exämple.org",
        "name@example.org\r\nX-Injected: 1",
    ],
)
def test_contact_email_must_be_a_plain_address(email: str) -> None:
    with pytest.raises(ex.SelectionError, match="contact e-mail"):
        ex.build_user_agent(TEST_CONTACT, email)


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/example-user",
        "https://github.com/a",
        "https://github.com/" + "a" * 39,
        "https://github.com/example-owner/example-project",  # a public repository
        "  https://github.com/example-owner/  ",
    ],
)
def test_contact_accepts_public_github_profiles_and_repositories(url: str) -> None:
    assert url.strip().rstrip("/") in ex.build_user_agent(url)


def test_429_with_retry_after_in_seconds() -> None:
    client, pauses, seen = _limited(httpx.Response(429, headers={"Retry-After": "3"}))
    assert client.get({"a": "b"}, context="search ALG") == OK
    assert pauses == [3.0] and len(seen) == 2
    [event] = client.diagnostics
    assert event["context"] == "search ALG" and event["status"] == 429
    assert event["kind"] == "rate_limited" and event["attempt"] == 1
    assert event["retry_after"] == "3" and event["wait_seconds"] == 3.0
    assert event["outcome"] == "retry" and event["user_agent"] == TEST_AGENT
    assert event["request_number"] == 1 and event["http_request_number"] == 1


def test_429_with_retry_after_as_http_date() -> None:
    later = email.utils.format_datetime(NOW + timedelta(seconds=12), usegmt=True)
    client, pauses, _ = _limited(httpx.Response(429, headers={"Retry-After": later}))
    assert client.get({"a": "b"}) == OK
    assert pauses == [12.0]


def test_retry_after_is_never_shortened_and_never_zero() -> None:
    client, pauses, _ = _limited(
        httpx.Response(429, headers={"Retry-After": "120"}),
        httpx.Response(429, headers={"Retry-After": "0"}),
    )
    assert client.get({"a": "b"}) == OK
    assert pauses == [120.0, ex.MIN_WAIT_SECONDS]  # no busy loop


def test_429_without_retry_after_backs_off_exponentially() -> None:
    client, pauses, _ = _limited(httpx.Response(429), httpx.Response(429), httpx.Response(429))
    assert client.get({"a": "b"}) == OK
    assert pauses == [5.0, 10.0, 20.0]
    assert [e["attempt"] for e in client.diagnostics] == [1, 2, 3]


def test_repeated_429_stops_after_the_retry_limit() -> None:
    client, pauses, seen = _limited(*[httpx.Response(429)] * 10)
    with pytest.raises(ex.FetchError, match="after 4 retries; stopped"):
        client.get({"a": "b"}, context="search ALG")
    assert pauses == [5.0, 10.0, 20.0, 40.0]  # then the 5th attempt fails: no 5th wait
    assert len(seen) == 5
    assert client.diagnostics[-1]["outcome"] == "still limited after 4 retries; stopped"


def test_too_long_retry_after_stops_without_waiting() -> None:
    client, pauses, _ = _limited(httpx.Response(429, headers={"Retry-After": "900"}))
    with pytest.raises(ex.FetchError, match="asks to wait 900 s"):
        client.get({"a": "b"})
    assert pauses == []  # not shortened to a smaller wait either


def test_total_wait_per_request_is_bounded() -> None:
    client, pauses, _ = _limited(*[httpx.Response(429, headers={"Retry-After": "250"})] * 5)
    with pytest.raises(ex.FetchError, match="total wait would exceed 600 s"):
        client.get({"a": "b"})
    assert pauses == [250.0, 250.0]


def test_503_maxlag_with_database_lag_header() -> None:
    lagged = httpx.Response(
        503,
        headers={"Retry-After": "5", "X-Database-Lag": "7"},
        json={"error": {"code": "maxlag", "info": "Waiting for a database server", "lag": 7}},
    )
    client, pauses, _ = _limited(lagged)
    assert client.get({"a": "b"}) == OK
    assert pauses == [5.0]
    [event] = client.diagnostics
    assert event["kind"] == "maxlag" and event["status"] == 503 and event["database_lag"] == 7.0
    assert event["limit_headers"] == {"retry-after": "5", "x-database-lag": "7"}


def test_503_with_a_large_database_lag_stops_at_once() -> None:
    client, pauses, _ = _limited(
        httpx.Response(503, headers={"Retry-After": "5", "X-Database-Lag": "120"})
    )
    with pytest.raises(ex.FetchError, match="database lag 120 s above 60 s"):
        client.get({"a": "b"})
    assert pauses == []


def test_503_without_retry_after_is_overload_with_backoff() -> None:
    client, pauses, _ = _limited(
        httpx.Response(503, content=b"<html>busy</html>"), httpx.Response(503)
    )
    assert client.get({"a": "b"}) == OK
    assert pauses == [5.0, 10.0]
    assert {e["kind"] for e in client.diagnostics} == {"overloaded"}


def test_maxlag_with_http_200_is_retried() -> None:
    lagged = httpx.Response(
        200, headers={"Retry-After": "5"}, json={"error": {"code": "maxlag", "lag": 2}}
    )
    client, pauses, _ = _limited(lagged)
    assert client.get({"a": "b"}) == OK
    assert pauses == [5.0]
    assert client.diagnostics[0]["database_lag"] == 2.0


def test_diagnostics_keep_no_body_cookies_or_other_headers() -> None:
    response = httpx.Response(
        429,
        headers={
            "Retry-After": "2",
            "Set-Cookie": "session=secret-cookie",
            "X-Client-IP": "192.0.2.1",
            "RateLimit-Remaining": "0",
            "X-RateLimit-Limit": "100",
        },
        content=b"secret body text",
    )
    client, _, _ = _limited(response)
    client.get({"a": "b"})
    text = json.dumps(client.diagnostics)

    assert "secret" not in text and "192.0.2.1" not in text
    assert client.diagnostics[0]["limit_headers"] == {
        "ratelimit-remaining": "0",
        "retry-after": "2",
        "x-ratelimit-limit": "100",
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("7", 7.0),
        ("1.5", 1.5),
        ("Tue, 01 Dec 2026 09:00:30 GMT", 30.0),
        ("Tue, 01 Dec 2026 08:59:00 GMT", 0.0),  # in the past: no negative wait
        ("soon", None),
        ("-3", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_retry_after(value: str | None, expected: float | None) -> None:
    assert ex.parse_retry_after(value, NOW) == expected


def test_retries_do_not_duplicate_search_results() -> None:
    client, pauses, seen = _limited(
        httpx.Response(429, headers={"Retry-After": "2"}),
        httpx.Response(
            200, json=_page(["Q1", "Q2"], cont={"sroffset": 2, "continue": "-||"}, total=3)
        ),
        httpx.Response(503),
        httpx.Response(200, json=_page(["Q2", "Q3"], total=3)),
    )
    assert ex.search_all(client, "ALG") == ["Q1", "Q2", "Q3"]
    assert pauses == [2.0, ex.REQUEST_DELAY_SECONDS, 5.0]
    assert [r.url.params.get("sroffset") for r in seen] == [None, None, "2", "2"]


def test_fetch_candidates_records_limits_in_the_diagnostics_file(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _offline_cli(api, tmp_path, monkeypatch)
    api.before["ALG"] = [httpx.Response(429, headers={"Retry-After": "4"})]
    monkeypatch.setattr(
        ex,
        "load_selection",
        lambda: _parse(
            {
                **TEST_SELECTION,
                "destinations": [*TEST_SELECTION["destinations"], {"code": "ALG", "country": "FR"}],
            }
        ),
    )

    assert ex.main(FETCH_CANDIDATES) == 0
    assert path.exists()
    [report] = json.loads((tmp_path / "fetch_diagnostics.json").read_text(encoding="utf-8"))["runs"]
    assert report["result"] == "completed" and report["failure"] is None
    assert report["user_agent"] == TEST_AGENT
    [event] = report["events"]
    assert event["context"] == "search ALG" and event["status"] == 429
    assert event["retry_after"] == "4" and event["wait_seconds"] == 4.0


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(429, headers={"Retry-After": "600"}),  # too long: stop, do not hammer
        httpx.Response(200, json={"error": {"code": "badvalue", "info": "x"}}),
        httpx.Response(200, json=["not", "an", "object"]),
        httpx.Response(200, content=b"not json"),
    ],
)
def test_errors_stop_the_run(response: httpx.Response) -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda request: response)) as http:
        with pytest.raises(ex.FetchError):
            ex.WikidataClient(http, sleep=lambda seconds: None).get({"a": "b"})


def test_response_and_total_size_limits() -> None:
    big = httpx.Response(200, content=b'{"x": "' + b"a" * 200 + b'"}')
    with httpx.Client(transport=httpx.MockTransport(lambda request: big)) as http:
        client = ex.WikidataClient(http, sleep=lambda s: None, max_response_bytes=100)
        with pytest.raises(ex.FetchError, match="larger than|too large"):
            client.get({"a": "b"})

    ok = httpx.Response(200, json={"x": "a" * 50})
    with httpx.Client(transport=httpx.MockTransport(lambda request: ok)) as http:
        client = ex.WikidataClient(http, sleep=lambda s: None, max_total_bytes=150)
        client.get({"a": "1"})
        client.get({"a": "2"})
        with pytest.raises(ex.FetchError, match="download limit"):
            client.get({"a": "3"})


# --- build: BSL --------------------------------------------------------------------------------


def _with_iata(snapshot: dict[str, Any], ranks: list[tuple[str, str]]) -> dict[str, Any]:
    """The snapshot with the EuroAirport-like item's P238 statements replaced."""
    statements = [
        {
            "mainsnak": {"snaktype": "value", "datavalue": {"type": "string", "value": code}},
            "rank": rank,
        }
        for code, rank in ranks
    ]
    item = _item("Q9020")
    claims = {**item["claims"], "P238": statements}
    changed = json.loads(json.dumps(snapshot))
    changed["entities"]["Q9020"] = ex.trim("Q9020", item, claims, {"length": 1})
    return changed


@pytest.mark.parametrize(
    ("ranks", "others"),
    [
        ([("BSL", "normal"), ("MLH", "normal"), ("EAP", "preferred")], ["EAP", "MLH"]),
        ([("BSL", "normal"), ("MLH", "normal"), ("EAP", "normal")], ["EAP", "MLH"]),
        ([("BSL", "preferred"), ("MLH", "normal"), ("EAP", "normal")], ["EAP", "MLH"]),
        ([("BSL", "normal"), ("MLH", "preferred")], ["MLH"]),
        ([("BSL", "normal"), ("MLH", "deprecated"), ("EAP", "preferred")], ["EAP"]),
        ([("BSL", "normal")], None),
    ],
)
def test_bsl_is_confirmed_whatever_the_other_codes_ranks(
    snapshot: dict[str, Any], selection: Any, ranks: list[tuple[str, str]], others: Any
) -> None:
    catalog, report = _build(selection, _with_iata(snapshot, ranks))
    places = {p["code"]: p for p in catalog["places"]}

    assert "BSL" in report.confirmed
    assert places["BSL"]["swiss_offered"] is True
    assert places["BSL"]["country"] == "FR"  # on French soil, still offered as Swiss
    assert report.other_codes.get("BSL") == others
    assert not {"MLH", "EAP"} & set(places)  # never separate choices
    assert "BSL (country FR)" in report.swiss_offered


def test_deprecated_bsl_is_excluded_with_the_real_reason(
    snapshot: dict[str, Any], selection: Any
) -> None:
    changed = _with_iata(snapshot, [("BSL", "deprecated"), ("MLH", "normal"), ("EAP", "normal")])
    _, report = _build(selection, changed)

    assert "BSL" not in report.confirmed
    assert report.excluded["BSL"] == "BSL only on deprecated P238 statements (Q9020)"
    assert "BSL" not in report.unknown_classes


def test_swiss_list_keeps_the_selection_order(snapshot: dict[str, Any], selection: Any) -> None:
    _, report = _build(selection, snapshot)
    assert report.swiss_offered == ["SSA (country CH)", "BSL (country FR)"]


# --- build: general -------------------------------------------------------------------------------


def test_build_confirms_only_checked_places(snapshot: dict[str, Any], selection: Any) -> None:
    catalog, report = _build(selection, snapshot)

    assert report.confirmed == ["BSL", "SSA", "TTA", "TTB", "TTC"]
    assert [p["code"] for p in catalog["places"]] == report.confirmed
    assert report.excluded == {
        "AMB": "ambiguous: several airport items carry AMB (Q9005, Q9006)",
        "CLO": "every airport item carrying CLO is closed (Q9004)",
        "CLS": "no item carrying CLS has an accepted airport class (P31; Q9008)",
        "NOP": "no Wikidata item found by search for P238=NOP",
        "WCT": "country FR not confirmed (Wikidata: CH)",
    }
    assert report.unknown_classes == {"CLS": ["Q99999"]}


def test_search_hit_without_the_code_gets_its_own_reason(
    snapshot: dict[str, Any], selection: Any
) -> None:
    snapshot["searches"]["TTA"] = ["Q9003"]  # e.g. a stale search index
    _, report = _build(selection, snapshot)
    assert report.excluded["TTA"] == "search results do not carry TTA in P238 (Q9003)"


def test_city_code_only_on_airports_gets_its_own_reason(
    snapshot: dict[str, Any], selection: Any
) -> None:
    snapshot["searches"]["TTC"] = ["Q9002"]
    snapshot["entities"]["Q9002"]["claims"]["P238"] = ["TTA", "TTC"]
    _, report = _build(selection, snapshot)
    assert report.excluded["TTC"] == "only airport items carry TTC (Q9002)"


def test_build_links_cities_only_through_wikidata(snapshot: dict[str, Any], selection: Any) -> None:
    catalog, report = _build(selection, snapshot)
    places = {p["code"]: p for p in catalog["places"]}

    assert places["TTC"]["kind"] == "city"
    assert places["TTC"]["airports"] == ["TTA"]  # TTB's P931 does not name the city
    assert places["TTC"]["flight_search_compatibility"] == "unverified"
    assert places["TTA"]["city_code"] == "TTC"
    assert places["TTB"]["city_code"] is None
    assert report.link_issues == ["TTC → TTB: P931 of Q9003 does not name Q9010 (Q9999)"]


def test_build_reports_missing_translations_without_filling_them(
    snapshot: dict[str, Any], selection: Any
) -> None:
    catalog, report = _build(selection, snapshot)
    tta = next(p for p in catalog["places"] if p["code"] == "TTA")

    assert set(tta["names"]) == {"fr", "de", "it", "en"}
    assert "Test A" not in json.dumps(catalog, ensure_ascii=False)
    assert report.missing_labels == {"TTA": ["ru"], "country FR": ["ru"]}
    assert report.mul_only == {"TTA": "Test A", "country FR": "Otherland"}
    france = next(c for c in catalog["countries"] if c["iso2"] == "FR")
    assert "ru" not in france["names"]  # country names: no fallback either


def test_build_separates_categories_and_regions(snapshot: dict[str, Any], selection: Any) -> None:
    catalog, _ = _build(selection, snapshot)
    places = {p["code"]: p for p in catalog["places"]}

    assert places["SSA"]["category"] == "swiss_departure"
    assert places["SSA"]["swiss_departure"] == "main"
    assert places["TTA"]["category"] == "destination"
    assert places["TTA"]["swiss_departure"] is None and places["TTA"]["swiss_offered"] is False
    assert places["TTC"]["category"] == "destination_city"
    assert places["TTB"]["region"] == "oceania"  # region override (e.g. Tahiti)
    assert places["TTA"]["region"] == "europe"
    assert catalog["regions"] == list(ex.REGIONS)


def test_build_lists_the_countries_of_confirmed_places(
    snapshot: dict[str, Any], selection: Any
) -> None:
    catalog, report = _build(selection, snapshot)

    assert catalog["countries"] == [
        {
            "iso2": "CH",
            "qid": "Q9100",
            "region": "europe",
            "names": {
                "fr": "Testlande",
                "de": "Testland",
                "it": "Testlandia",
                "en": "Testland",
                "ru": "Тестландия",
            },
        },
        {
            "iso2": "FR",
            "qid": "Q9101",
            "region": "europe",
            "names": {
                "fr": "Autreterre",
                "de": "Andersland",
                "it": "Altraterra",
                "en": "Otherland",
            },
        },
    ]
    assert report.coverage is not None
    assert report.coverage.covered["europe"] == ["CH", "FR"]
    assert report.coverage.uncovered["asia"] == ["JP"]  # NOP was not confirmed


def test_build_keeps_provenance(snapshot: dict[str, Any], selection: Any) -> None:
    catalog, _ = _build(selection, snapshot)
    ssa = next(p for p in catalog["places"] if p["code"] == "SSA")

    assert catalog["source"]["candidates_retrieved_at"] == "2026-11-30T12:00:05+00:00"
    assert catalog["source"]["retrieved_at"] == "2026-11-30T12:30:00+00:00"
    assert catalog["source"]["license"] == "CC0 1.0"
    assert ssa["qid"] == "Q9001" and ssa["revision"] == 1001
    assert catalog["languages"] == ["fr", "de", "it", "en", "ru"]


def test_duplicate_qids_in_output_are_refused(snapshot: dict[str, Any], selection: Any) -> None:
    snapshot["searches"]["TTB"] = ["Q9002"]  # two codes resolving to one item
    snapshot["entities"]["Q9002"]["claims"]["P238"] = ["TTA", "TTB"]
    with pytest.raises(ex.SelectionError, match="duplicate"):
        _build(selection, snapshot)


def test_old_snapshot_versions_are_refused(snapshot: dict[str, Any], selection: Any) -> None:
    with pytest.raises(ex.SelectionError, match="schema_version"):
        _build(selection, {**snapshot, "schema_version": 1})


def test_build_is_deterministic(snapshot: dict[str, Any], selection: Any) -> None:
    first, report_a = _build(selection, snapshot)
    reordered = json.loads(json.dumps(snapshot))
    reordered["entities"] = dict(reversed(list(reordered["entities"].items())))
    second, report_b = _build(selection, reordered)

    assert ex.dump_json(first) == ex.dump_json(second)
    assert ex.render_report(report_a, snapshot) == ex.render_report(report_b, snapshot)


def test_output_json_is_utf8_sorted_and_lf() -> None:
    assert ex.dump_json({"b": "Цюрих", "a": [1]}) == '{\n  "a": [\n    1\n  ],\n  "b": "Цюрих"\n}\n'


def test_report_lists_every_section(snapshot: dict[str, Any], selection: Any) -> None:
    _, report = _build(selection, snapshot)
    text = ex.render_report(report, snapshot)

    assert "## Confirmed (5)" in text
    assert "## Swiss airports offered for departure (in this order)" in text
    assert "- BSL (country FR)" in text
    assert "- BSL: EAP, MLH" in text
    assert "- TTA: ru (Wikidata 'mul' label: Test A)" in text
    assert "TTC → TTB" in text
    assert "- CLS: Q99999" in text
    assert "## Coverage of the confirmed places" in text
    assert "- asia not covered: JP" in text
    assert "- note AU: synthetic note" in text
    assert "16 requests" in text


# --- CLI ---------------------------------------------------------------------------------------


def test_build_command_writes_catalog_and_report(
    candidates: dict[str, Any],
    snapshot: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidates_path = tmp_path / "wikidata_candidates.json"
    candidates_path.write_text(ex.dump_json(candidates), encoding="utf-8")
    monkeypatch.setattr(ex, "CANDIDATES", candidates_path)
    snapshot = {**snapshot, "candidates_sha256": ex.file_sha256(candidates_path)}
    snapshot_path = tmp_path / "wikidata_snapshot.json"
    snapshot_path.write_text(ex.dump_json(snapshot), encoding="utf-8")
    monkeypatch.setattr(ex, "SNAPSHOT", snapshot_path)
    monkeypatch.setattr(ex, "PLACES", tmp_path / "places.json")
    monkeypatch.setattr(ex, "REPORT", tmp_path / "extract_report.md")
    monkeypatch.setattr(ex, "load_selection", lambda: _parse(TEST_SELECTION))

    assert ex.main(BUILD) == 0

    catalog = json.loads((tmp_path / "places.json").read_text(encoding="utf-8"))
    assert [p["code"] for p in catalog["places"]] == ["BSL", "SSA", "TTA", "TTB", "TTC"]
    assert (tmp_path / "extract_report.md").read_bytes().count(b"\r") == 0


def test_plan_details_command_is_offline(
    candidates: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "wikidata_candidates.json"
    path.write_text(ex.dump_json(candidates), encoding="utf-8")
    monkeypatch.setattr(ex, "CANDIDATES", path)

    assert ex.main(["plan-details"]) == 0
    assert "Phase 2 plan" in capsys.readouterr().out


@pytest.mark.parametrize("command", ["fetch-candidates", "fetch-details"])
@pytest.mark.parametrize(
    "extra",
    [[], ["--confirm-network"], ["--contact-url", TEST_CONTACT]],
)
def test_network_commands_require_confirmation_and_contact(command: str, extra: list[str]) -> None:
    with pytest.raises(SystemExit):
        ex.main([command, *extra])  # both flags are required; argparse refuses


@pytest.mark.parametrize(
    "url",
    [
        "",
        "github.com/example-user",  # no scheme
        "http://github.com/example-user",  # not https
        "https://gitlab.com/example-user",  # other host
        "https://www.github.com/example-user",  # other host
        "https://github.com.evil.example/example-user",  # look-alike host
        "https://github.com:8443/example-user",  # port
        "https://user:pass@github.com/example-user",  # credentials
        "https://example-user@github.com/example-user",  # user info
        "https://github.com/example-user?tab=repositories",  # query
        "https://github.com/example-user#readme",  # fragment
        "https://github.com/",  # no username
        "https://github.com//example-user",  # empty path segment
        "https://github.com/-leading",  # invalid username
        "https://github.com/trailing-",
        "https://github.com/double--hyphen",
        "https://github.com/" + "a" * 40,  # username too long
        "https://github.com/under_score",
        "https://github.com/settings",  # site pages, not profiles
        "https://github.com/login",
        "https://github.com/orgs/example",
        "https://github.com/example-user/repo/tree/main",  # deeper path
        "mailto:someone@example.org",
    ],
)
def test_contact_must_be_a_public_github_url(url: str) -> None:
    with pytest.raises(ex.SelectionError, match="public GitHub URL"):
        ex.build_user_agent(url)


def test_cli_rejects_a_bad_contact_before_any_request(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offline_cli(api, tmp_path, monkeypatch)
    with pytest.raises(ex.SelectionError, match="public GitHub URL"):
        ex.main(["fetch-candidates", "--confirm-network", "--contact-url", "http://github.com/x"])
    assert api.requests == []


# --- busy search backend (cirrussearch-too-busy-error) --------------------------------------

BUSY = {
    "error": {
        "code": "cirrussearch-too-busy-error",
        "info": "Search is currently too busy. Please try again later.",
    }
}


def _busy(**headers: str) -> httpx.Response:
    return httpx.Response(200, headers=headers, json=BUSY)


def test_busy_search_backs_off_5_10_then_succeeds() -> None:
    client, pauses, seen = _limited(_busy(), _busy())
    assert client.get({"a": "b"}, context="search ACE") == OK
    assert pauses == [5.0, 10.0] and len(seen) == 3
    assert [e["kind"] for e in client.diagnostics] == ["search_busy", "search_busy"]
    assert [e["outcome"] for e in client.diagnostics] == ["retry", "retry"]
    assert client.diagnostics[0]["context"] == "search ACE"
    assert client.diagnostics[0]["status"] == 200


def test_busy_search_honours_retry_after() -> None:
    client, pauses, _ = _limited(_busy(**{"Retry-After": "17"}))
    assert client.get({"a": "b"}) == OK
    assert pauses == [17.0]


def test_busy_search_stops_after_four_retries() -> None:
    client, pauses, seen = _limited(*[_busy()] * 6)
    with pytest.raises(ex.FetchError, match="search_busy .*after 4 retries; stopped"):
        client.get({"a": "b"}, context="search ACE")
    assert pauses == [5.0, 10.0, 20.0, 40.0]  # then the 5th attempt fails: no 5th wait
    assert len(seen) == 5
    assert client.diagnostics[-1]["outcome"] == "still limited after 4 retries; stopped"


def test_other_api_errors_are_not_retried() -> None:
    client, pauses, seen = _limited(
        httpx.Response(200, json={"error": {"code": "cirrussearch-backend-error"}})
    )
    with pytest.raises(ex.FetchError, match="cirrussearch-backend-error"):
        client.get({"a": "b"})
    assert pauses == [] and len(seen) == 1


def test_requests_are_three_seconds_apart() -> None:
    assert ex.REQUEST_DELAY_SECONDS == 3.0
    client, pauses, _ = _limited()
    client.get({"a": "1"})
    client.get({"a": "2"})
    client.get({"a": "3"})
    assert pauses == [3.0, 3.0]


# --- phase 1 checkpoint ----------------------------------------------------------------------

# Codes of TEST_SELECTION in search order: AMB BSL CLO CLS NOP SSA TTA TTB TTC WCT.
DONE_BEFORE_TTA = ["AMB", "BSL", "CLO", "CLS", "NOP", "SSA"]


def _searched(api: FakeWikidata) -> list[str]:
    return [r.url.params["srsearch"].rsplit("=", 1)[1] for r in api.of(list="search")]


def _interrupted_at_tta(api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """First run: TTA stays busy beyond the retry limit, so the run stops there."""
    _offline_cli(api, tmp_path, monkeypatch)
    api.before["TTA"] = [_busy() for _ in range(ex.MAX_RETRIES + 1)]
    with pytest.raises(ex.FetchError, match="search_busy"):
        ex.main(FETCH_CANDIDATES)
    return tmp_path / "wikidata_candidates.checkpoint.json"


def test_interrupted_run_keeps_an_incomplete_checkpoint_only(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint_path = _interrupted_at_tta(api, tmp_path, monkeypatch)

    assert not (tmp_path / "wikidata_candidates.json").exists()  # never a partial result
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert checkpoint["kind"] == "phase1-checkpoint" and checkpoint["complete"] is False
    assert checkpoint["schema_version"] == ex.CANDIDATES_SCHEMA
    assert checkpoint["selection_sha256"] == ex.selection_sha256(ex.SELECTION)
    assert checkpoint["codes_total"] == 10
    assert list(checkpoint["searches"]) == DONE_BEFORE_TTA  # TTA itself is not recorded
    assert checkpoint["ambiguous"] == {"AMB": ["Q9005", "Q9006"]}
    assert checkpoint["requests"]["count"] == len(DONE_BEFORE_TTA)  # one page each
    [run] = json.loads((tmp_path / "fetch_diagnostics.json").read_text(encoding="utf-8"))["runs"]
    assert run["result"] == "failed" and "search TTA" in run["failure"]
    assert [e["kind"] for e in run["events"]] == ["search_busy"] * (ex.MAX_RETRIES + 1)
    assert not list(tmp_path.glob(".*.tmp"))  # no temporary files left


def test_resume_searches_only_the_remaining_codes(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint_path = _interrupted_at_tta(api, tmp_path, monkeypatch)
    first_run_requests = json.loads(checkpoint_path.read_text(encoding="utf-8"))["requests"]
    api.requests.clear()

    assert ex.main(FETCH_CANDIDATES) == 0  # the search backend has recovered

    assert _searched(api) == ["TTA", "TTB", "TTC", "WCT"]  # nothing searched twice
    candidates = json.loads((tmp_path / "wikidata_candidates.json").read_text(encoding="utf-8"))
    assert sorted(candidates["searches"]) == sorted(_parse(TEST_SELECTION).codes)
    assert candidates["searches"]["AMB"] == ["Q9005", "Q9006"]  # from the checkpoint
    assert candidates["selection_sha256"] == ex.selection_sha256(ex.SELECTION)
    this_run = len(api.requests)
    assert candidates["requests"]["count"] == first_run_requests["count"] + this_run
    assert not checkpoint_path.exists()  # superseded by the complete candidates file


def test_resumed_result_equals_an_uninterrupted_run(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _interrupted_at_tta(api, tmp_path, monkeypatch)
    assert ex.main(FETCH_CANDIDATES) == 0
    resumed = json.loads((tmp_path / "wikidata_candidates.json").read_text(encoding="utf-8"))

    fresh_client, _, http = _client(FakeWikidata())
    with http:
        fresh = ex.fetch_candidates(_parse(TEST_SELECTION), fresh_client, PHASE1)
    for key in ("searches", "pages", "missing", "redirects"):
        assert resumed[key] == fresh[key], key


def test_checkpoint_of_another_selection_is_refused_and_kept(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint_path = _interrupted_at_tta(api, tmp_path, monkeypatch)
    data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    data["selection_sha256"] = "0" * 64  # e.g. selection.json was edited in between
    checkpoint_path.write_text(json.dumps(data), encoding="utf-8")
    before = checkpoint_path.read_bytes()
    api.requests.clear()

    with pytest.raises(ex.FetchError, match="another selection.json"):
        ex.main(FETCH_CANDIDATES)
    assert api.requests == []  # refused before any request
    assert checkpoint_path.read_bytes() == before  # not touched
    assert not (tmp_path / "wikidata_candidates.json").exists()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "unreadable"),
        ('{"kind": "something-else"}', "not a phase 1 checkpoint"),
        (None, "codes outside the selection"),
    ],
)
def test_broken_checkpoints_are_refused_and_kept(
    api: FakeWikidata,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: str | None,
    message: str,
) -> None:
    _offline_cli(api, tmp_path, monkeypatch)
    path = tmp_path / "wikidata_candidates.checkpoint.json"
    if content is None:
        selection = _parse(TEST_SELECTION)
        bad = ex.new_checkpoint(selection, ex.selection_sha256(ex.SELECTION), PHASE1)
        bad["searches"] = {"ZZZ": ["Q1"]}
        content = json.dumps(bad)
    path.write_text(content, encoding="utf-8")

    with pytest.raises(ex.FetchError, match=message):
        ex.main(FETCH_CANDIDATES)
    assert path.read_text(encoding="utf-8") == content
    assert api.requests == []


def test_a_checkpoint_is_never_taken_for_a_candidates_file(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint_path = _interrupted_at_tta(api, tmp_path, monkeypatch)
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))

    with pytest.raises(ex.SelectionError, match="incomplete phase 1 checkpoint"):
        ex.plan_details(checkpoint)
    monkeypatch.setattr(ex, "CANDIDATES", checkpoint_path)  # even if renamed by mistake
    with pytest.raises(ex.SelectionError, match="incomplete phase 1 checkpoint"):
        ex.main(["plan-details"])


def test_atomic_write_keeps_the_previous_file_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "wikidata_candidates.checkpoint.json"
    ex.write_text(path, '{"old": true}\n')

    def broken_replace(source: object, target: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ex.os, "replace", broken_replace)
    with pytest.raises(OSError, match="disk full"):
        ex.write_text(path, '{"new": true}\n')
    assert path.read_text(encoding="utf-8") == '{"old": true}\n'
    assert list(tmp_path.iterdir()) == [path]  # the temporary file is gone


def test_diagnostics_keep_earlier_runs(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offline_cli(api, tmp_path, monkeypatch)
    diagnostics = tmp_path / "fetch_diagnostics.json"
    old_run = {"phase": "fetch-candidates", "result": "failed", "failure": "earlier run"}
    diagnostics.write_text(json.dumps(old_run), encoding="utf-8")  # the former single-run format
    api.before["SSA"] = [_busy()]

    assert ex.main(FETCH_CANDIDATES) == 0

    runs = json.loads(diagnostics.read_text(encoding="utf-8"))["runs"]
    assert runs[0] == old_run  # kept
    assert runs[1]["result"] == "completed"
    assert [e["context"] for e in runs[1]["events"]] == ["search SSA"]


def test_unreadable_diagnostics_are_left_alone(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offline_cli(api, tmp_path, monkeypatch)
    diagnostics = tmp_path / "fetch_diagnostics.json"
    diagnostics.write_text("not json", encoding="utf-8")
    api.before["SSA"] = [_busy()]

    assert ex.main(FETCH_CANDIDATES) == 0

    assert diagnostics.read_text(encoding="utf-8") == "not json"
    [dated] = tmp_path.glob("fetch_diagnostics.*Z.json")
    assert json.loads(dated.read_text(encoding="utf-8"))["runs"][0]["result"] == "completed"


# --- transient network errors ------------------------------------------------------------


def _flaky(*answers: httpx.Response | Exception) -> tuple[Any, list[float], list[httpx.Request]]:
    """A client whose transport raises/answers ``answers`` in order, then OK (no network)."""
    queue = list(answers)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return httpx.Response(200, json=OK)

    http = httpx.Client(transport=httpx.MockTransport(handler), headers={"User-Agent": TEST_AGENT})
    client = ex.WikidataClient(http, sleep=(pauses := []).append, now=lambda: NOW)
    return client, pauses, seen


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout("The read operation timed out"),
        httpx.ConnectTimeout("timed out"),
        httpx.ConnectError("[Errno 11001] getaddrinfo failed"),
        httpx.ReadError("connection reset"),
        httpx.RemoteProtocolError("Server disconnected without sending a response."),
        httpx.WriteTimeout("timed out"),
        httpx.PoolTimeout("timed out"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_transient_network_error_is_retried_then_succeeds(error: Exception) -> None:
    client, pauses, seen = _flaky(error)

    assert client.get({"a": "b"}, context="search DBV") == OK
    assert pauses == [5.0] and len(seen) == 2
    assert client.log.count == 1  # only the answered request counts as made
    assert client.log.network_failures == 1
    [event] = client.diagnostics
    assert event["kind"] == "network_error" and event["error"] == type(error).__name__
    assert event["status"] is None and event["context"] == "search DBV"
    assert event["wait_seconds"] == 5.0 and event["outcome"] == "retry"
    assert event["retry_after"] is None and event["limit_headers"] == {}
    assert "getaddrinfo" not in json.dumps(client.diagnostics)  # class only, no message


def test_network_errors_exhaust_the_retries() -> None:
    client, pauses, seen = _flaky(*[httpx.ReadTimeout("timed out") for _ in range(6)])

    with pytest.raises(ex.FetchError, match=r"network_error \(ReadTimeout\) for search DBV: "
                       r"still failing after 4 retries; stopped"):  # fmt: skip
        client.get({"a": "b"}, context="search DBV")
    assert pauses == [5.0, 10.0, 20.0, 40.0] and len(seen) == 5
    assert client.log.count == 0 and client.log.network_failures == 5
    assert [e["outcome"] for e in client.diagnostics][-1] == (
        "still failing after 4 retries; stopped"
    )


def test_network_errors_and_limits_share_one_retry_budget() -> None:
    client, pauses, _ = _flaky(
        httpx.ConnectTimeout("timed out"),
        httpx.Response(429, headers={"Retry-After": "7"}),
        httpx.ReadTimeout("timed out"),
    )
    assert client.get({"a": "b"}) == OK
    assert pauses == [5.0, 7.0, 20.0]  # attempt 1, 2 (Retry-After), 3
    assert [e["kind"] for e in client.diagnostics] == [
        "network_error",
        "rate_limited",
        "network_error",
    ]


def test_network_failure_still_pauses_before_the_next_request() -> None:
    client, pauses, _ = _flaky(*[httpx.ReadTimeout("timed out") for _ in range(5)])
    with pytest.raises(ex.FetchError):
        client.get({"a": "1"})
    pauses.clear()
    assert client.get({"a": "2"}) == OK
    assert pauses == [ex.REQUEST_DELAY_SECONDS]  # the 3 s pace holds after a failure too


@pytest.mark.parametrize(
    "error",
    [httpx.UnsupportedProtocol("bad scheme"), httpx.LocalProtocolError("bad request")],
    ids=lambda e: type(e).__name__,
)
def test_non_transient_httpx_errors_are_not_retried(error: Exception) -> None:
    client, pauses, seen = _flaky(error)
    with pytest.raises(type(error)):
        client.get({"a": "b"})
    assert pauses == [] and len(seen) == 1


def test_final_network_error_keeps_a_resumable_checkpoint(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offline_cli(api, tmp_path, monkeypatch)
    checkpoint_path = tmp_path / "wikidata_candidates.checkpoint.json"
    api.before["TTA"] = [httpx.ReadTimeout("timed out") for _ in range(ex.MAX_RETRIES + 1)]

    with pytest.raises(ex.FetchError, match="network_error"):
        ex.main(FETCH_CANDIDATES)

    assert not (tmp_path / "wikidata_candidates.json").exists()
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert list(checkpoint["searches"]) == DONE_BEFORE_TTA  # TTA not recorded as done
    assert checkpoint["requests"]["count"] == len(DONE_BEFORE_TTA)  # failures not counted
    [run] = json.loads((tmp_path / "fetch_diagnostics.json").read_text(encoding="utf-8"))["runs"]
    assert run["result"] == "failed" and "search TTA" in run["failure"]
    assert run["requests"]["network_failures"] == ex.MAX_RETRIES + 1
    assert {e["error"] for e in run["events"]} == {"ReadTimeout"}
    assert {e["kind"] for e in run["events"]} == {"network_error"}

    api.requests.clear()
    assert ex.main(FETCH_CANDIDATES) == 0  # the network is back: resume at TTA
    assert _searched(api) == ["TTA", "TTB", "TTC", "WCT"]
    assert not checkpoint_path.exists()
    candidates = json.loads((tmp_path / "wikidata_candidates.json").read_text(encoding="utf-8"))
    assert sorted(candidates["searches"]) == sorted(_parse(TEST_SELECTION).codes)


# --- phase 2 checkpoint --------------------------------------------------------------------

# With batches of 3, the 10 candidate items give 4 labels batches and 4 claims batches:
#   [Q9001 Q9002 Q9003] [Q9004 Q9005 Q9006] [Q9007 Q9008 Q9010] [Q9020]
# then 2 country ISO requests (Q9100, Q9101) and 1 country labels batch.
FETCH_DETAILS = [
    "fetch-details",
    "--confirm-network",
    "--contact-url",
    TEST_CONTACT,
    "--max-total-mb",
    "100",
]
STUCK = ex.MAX_RETRIES + 1  # this many failures in a row exhaust the retries


def _timeouts(n: int = STUCK) -> list[Exception]:
    return [httpx.ReadTimeout("timed out") for _ in range(n)]


def _details_cli(api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Phase 1 done (offline, fake API), small batches; returns the phase 2 checkpoint path."""
    _offline_cli(api, tmp_path, monkeypatch)
    monkeypatch.setattr(ex, "BATCH_SIZE", 3)
    monkeypatch.setattr(ex, "SNAPSHOT", tmp_path / "wikidata_snapshot.json")
    checkpoint = tmp_path / "wikidata_snapshot.checkpoint.json"
    monkeypatch.setattr(ex, "DETAILS_CHECKPOINT", checkpoint)
    assert ex.main(FETCH_CANDIDATES) == 0
    api.requests.clear()
    return checkpoint


def _phase2_requests(api: FakeWikidata) -> list[str]:
    """Phase 2 requests in order: "aliases:<first id>", "claims:<first id>", "P297:<id>"."""
    result = []
    for r in api.requests:
        p = r.url.params
        if p["action"] == "wbgetentities":
            result.append(f"{p['props'].split('|')[-1]}:{p['ids'].split('|')[0]}")
        elif p["action"] == "wbgetclaims":
            result.append(f"{p['property']}:{p['entity']}")
    return result


ALL_PHASE2 = [
    "aliases:Q9001", "aliases:Q9004", "aliases:Q9007", "aliases:Q9020",
    "claims:Q9001", "claims:Q9004", "claims:Q9007", "claims:Q9020",
    "P297:Q9100", "P297:Q9101",
    "aliases:Q9100",
]  # fmt: skip


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_phase2_with_several_batches_completes_and_removes_its_checkpoint(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)

    assert ex.main(FETCH_DETAILS) == 0

    assert _phase2_requests(api) == ALL_PHASE2
    snapshot = _read(tmp_path / "wikidata_snapshot.json")
    candidates = _read(tmp_path / "wikidata_candidates.json")
    ex.check_snapshot(snapshot, candidates)  # complete
    assert snapshot["candidates_sha256"] == ex.file_sha256(tmp_path / "wikidata_candidates.json")
    assert not checkpoint.exists()
    # The same content as a run without any checkpoint.
    client, _, http = _client(FakeWikidata())
    with http:
        plain = ex.fetch_details(candidates, client, PHASE2)
    assert snapshot["entities"] == plain["entities"]
    assert snapshot["countries"] == plain["countries"]


def test_phase2_stops_and_keeps_finished_batches(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    api.fail["claims:Q9007"] = _timeouts()  # the third claims batch stays unreachable

    with pytest.raises(ex.FetchError, match="network_error"):
        ex.main(FETCH_DETAILS)

    assert not (tmp_path / "wikidata_snapshot.json").exists()  # no partial snapshot
    state = _read(checkpoint)
    assert state["kind"] == "phase2-checkpoint" and state["complete"] is False
    assert state["candidates_sha256"] == ex.file_sha256(tmp_path / "wikidata_candidates.json")
    assert state["done"] == {
        "labels": [0, 1, 2, 3],
        "claims": [0, 1],  # the failed batch is not marked done
        "large": [],
        "country_iso": [],
        "country_targets": [],
        "country_labels": [],
    }
    assert sorted(state["data"]["labels"]) == sorted(
        _read(tmp_path / "wikidata_candidates.json")["pages"]
    )
    assert sorted(state["data"]["claims"]) == ["Q9001", "Q9002", "Q9003", "Q9004", "Q9005", "Q9006"]
    assert state["data"]["claims"]["Q9001"]["claims"]["P238"] == ["SSA"]  # trimmed, not raw
    assert "references" not in checkpoint.read_text(encoding="utf-8")
    runs = _read(tmp_path / "fetch_diagnostics.json")["runs"]
    assert runs[-1]["phase"] == "fetch-details" and runs[-1]["result"] == "failed"


def test_phase2_resumes_at_the_unfinished_batch_without_refetching(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    api.fail["claims:Q9007"] = _timeouts()
    with pytest.raises(ex.FetchError):
        ex.main(FETCH_DETAILS)
    first_run = _read(checkpoint)["requests"]
    api.requests.clear()

    assert ex.main(FETCH_DETAILS) == 0  # the network is back

    # No labels batch and no finished claims batch is requested again.
    assert _phase2_requests(api) == [
        "claims:Q9007",
        "claims:Q9020",
        "P297:Q9100",
        "P297:Q9101",
        "aliases:Q9100",
    ]
    snapshot = _read(tmp_path / "wikidata_snapshot.json")
    ex.check_snapshot(snapshot, _read(tmp_path / "wikidata_candidates.json"))
    assert not checkpoint.exists()
    phase1 = _read(tmp_path / "wikidata_candidates.json")["requests"]["count"]
    assert snapshot["requests"]["count"] == phase1 + first_run["count"] + 5


def test_phase2_resumes_inside_the_country_step(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    api.fail["wbgetclaims:Q9101:P297"] = _timeouts()
    with pytest.raises(ex.FetchError):
        ex.main(FETCH_DETAILS)
    assert _read(checkpoint)["done"]["country_iso"] == ["Q9100"]
    api.requests.clear()

    assert ex.main(FETCH_DETAILS) == 0
    assert _phase2_requests(api) == ["P297:Q9101", "aliases:Q9100"]
    assert _read(tmp_path / "wikidata_snapshot.json")["countries"]["Q9101"]["iso2"] == "FR"


def test_phase2_checkpoint_of_other_candidates_is_refused(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    api.fail["claims:Q9007"] = _timeouts()
    with pytest.raises(ex.FetchError):
        ex.main(FETCH_DETAILS)
    state = _read(checkpoint)
    state["candidates_sha256"] = "0" * 64  # e.g. phase 1 was run again in between
    checkpoint.write_text(json.dumps(state), encoding="utf-8")
    before = checkpoint.read_bytes()
    api.requests.clear()

    with pytest.raises(ex.FetchError, match="another wikidata_candidates.json"):
        ex.main(FETCH_DETAILS)
    assert api.requests == [] and checkpoint.read_bytes() == before
    assert not (tmp_path / "wikidata_snapshot.json").exists()


def test_phase2_checkpoint_of_another_plan_is_refused(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    api.fail["claims:Q9007"] = _timeouts()
    with pytest.raises(ex.FetchError):
        ex.main(FETCH_DETAILS)
    before = checkpoint.read_bytes()
    monkeypatch.setattr(ex, "BATCH_SIZE", 4)  # other batches than when it was saved
    api.requests.clear()

    with pytest.raises(ex.FetchError, match="another phase 2 plan"):
        ex.main(FETCH_DETAILS)
    assert api.requests == []
    assert checkpoint.read_bytes() == before


def _corrupt(state: dict[str, Any], how: str) -> str:
    if how == "json":
        return "{not json"
    if how == "kind":
        state["kind"] = "phase1-checkpoint"
    elif how == "schema":
        state["schema_version"] = 1
    elif how == "done-without-data":
        state["done"]["claims"].append(2)  # marked done, but its data is missing
    elif how == "data-without-done":
        state["data"]["labels"].pop("Q9020")  # done batch 3 without its data
    elif how == "unknown-batch":
        state["done"]["labels"].append(99)
    elif how == "duplicate-batch":
        state["done"]["claims"].append(0)
    elif how == "country-too-early":
        state["done"]["country_iso"] = ["Q9100"]
        state["data"]["country_iso"] = {"Q9100": {"current": ["CH"], "deprecated": []}}
    elif how == "bad-fields":
        state["data"]["claims"]["Q9001"] = {"claims": {}}
    return json.dumps(state)


@pytest.mark.parametrize(
    ("how", "message"),
    [
        ("json", "unreadable"),
        ("kind", "not a phase 2 checkpoint"),
        ("schema", "another schema version"),
        ("done-without-data", "inconsistent"),
        ("data-without-done", "inconsistent"),
        ("unknown-batch", "inconsistent"),
        ("duplicate-batch", "inconsistent"),
        ("country-too-early", "inconsistent"),
        ("bad-fields", "inconsistent"),
    ],
)
def test_damaged_phase2_checkpoints_are_refused_without_requests(
    api: FakeWikidata,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    message: str,
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    api.fail["claims:Q9007"] = _timeouts()
    with pytest.raises(ex.FetchError):
        ex.main(FETCH_DETAILS)
    damaged = _corrupt(_read(checkpoint), how)
    checkpoint.write_text(damaged, encoding="utf-8")
    api.requests.clear()

    with pytest.raises(ex.FetchError, match=message):
        ex.main(FETCH_DETAILS)
    assert api.requests == []
    assert checkpoint.read_text(encoding="utf-8") == damaged  # never touched


def test_failed_checkpoint_write_keeps_the_previous_checkpoint(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    original = ex.write_text
    saves = {"n": 0}

    def flaky_write(path: Path, text: str) -> None:
        if path == checkpoint:
            saves["n"] += 1
            if saves["n"] == 6:  # the save after the 2nd claims batch fails
                raise OSError("disk full")
        original(path, text)

    monkeypatch.setattr(ex, "write_text", flaky_write)
    with pytest.raises(OSError, match="disk full"):
        ex.main(FETCH_DETAILS)

    state = _read(checkpoint)  # the last good save: 4 labels + 1 claims batch
    assert state["done"]["labels"] == [0, 1, 2, 3] and state["done"]["claims"] == [0]
    assert not list(tmp_path.glob(".*.tmp"))
    monkeypatch.setattr(ex, "write_text", original)
    api.requests.clear()

    assert ex.main(FETCH_DETAILS) == 0
    # The batch whose save failed is requested again: its data was never saved.
    assert _phase2_requests(api)[0] == "claims:Q9004"
    assert not checkpoint.exists()


def test_failed_snapshot_write_keeps_the_complete_checkpoint(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    snapshot_path = tmp_path / "wikidata_snapshot.json"
    original_replace = ex.os.replace

    def failing_snapshot(source: Path, target: Path) -> None:
        if Path(target) == snapshot_path:
            raise OSError("disk full")
        original_replace(source, target)

    monkeypatch.setattr(ex.os, "replace", failing_snapshot)
    with pytest.raises(OSError, match="disk full"):
        ex.main(FETCH_DETAILS)

    assert not snapshot_path.exists()
    assert not list(tmp_path.glob(".wikidata_snapshot.json.*.tmp"))  # temporary file removed
    state = _read(checkpoint)  # everything downloaded is still there
    assert len(state["done"]["claims"]) == 4 and state["done"]["country_labels"] == [0]
    monkeypatch.setattr(ex.os, "replace", original_replace)
    api.requests.clear()

    assert ex.main(FETCH_DETAILS) == 0
    assert _phase2_requests(api) == []  # nothing left to download
    ex.check_snapshot(_read(snapshot_path), _read(tmp_path / "wikidata_candidates.json"))
    assert not checkpoint.exists()


def test_snapshot_that_does_not_read_back_keeps_the_checkpoint(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    snapshot_path = tmp_path / "wikidata_snapshot.json"

    def truncated(path: Path) -> bytes:
        data = json.loads(path.read_bytes())
        data["entities"].pop("Q9020")  # e.g. a damaged file on disk
        return ex.dump_json(data).encode("utf-8")

    monkeypatch.setattr(ex, "_read_back", truncated)
    with pytest.raises(ex.FetchError, match="not written .*items differ"):
        ex.main(FETCH_DETAILS)
    assert checkpoint.exists()  # not deleted: the snapshot did not check out
    assert not snapshot_path.exists()  # and no unchecked snapshot was put in place


@pytest.mark.parametrize("damage", ["entity", "country", "claims", "searches", "kind"])
def test_incomplete_snapshots_are_refused(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    _details_cli(api, tmp_path, monkeypatch)
    assert ex.main(FETCH_DETAILS) == 0
    snapshot = _read(tmp_path / "wikidata_snapshot.json")
    candidates = _read(tmp_path / "wikidata_candidates.json")
    if damage == "entity":
        snapshot["entities"].pop("Q9001")
    elif damage == "country":
        snapshot["countries"].pop("Q9101")
    elif damage == "claims":
        snapshot["entities"]["Q9001"]["claims"].pop("P31")
    elif damage == "searches":
        snapshot["searches"]["AMB"] = ["Q9005"]
    else:
        snapshot["kind"] = "phase2-checkpoint"
    with pytest.raises(ex.FetchError):
        ex.check_snapshot(snapshot, candidates)


def test_a_phase2_checkpoint_is_never_built_into_places(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    api.fail["claims:Q9007"] = _timeouts()
    with pytest.raises(ex.FetchError):
        ex.main(FETCH_DETAILS)
    with pytest.raises(ex.SelectionError, match="incomplete phase 2 checkpoint"):
        ex.build(_parse(TEST_SELECTION), _read(checkpoint))
    monkeypatch.setattr(ex, "SNAPSHOT", checkpoint)  # even if renamed by mistake
    monkeypatch.setattr(ex, "PLACES", tmp_path / "places.json")
    monkeypatch.setattr(ex, "REPORT", tmp_path / "extract_report.md")
    with pytest.raises(ex.SelectionError, match="incomplete phase 2 checkpoint"):
        ex.main(BUILD)
    assert not (tmp_path / "places.json").exists()


def test_remaining_estimate_counts_only_unfinished_work(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    api.fail["claims:Q9007"] = _timeouts()
    with pytest.raises(ex.FetchError):
        ex.main(FETCH_DETAILS)
    candidates = _read(tmp_path / "wikidata_candidates.json")
    plan = ex.plan_details(candidates)
    state = _read(checkpoint)

    full = ex.estimate_details_bytes(candidates, plan)
    remaining = ex.estimate_remaining_bytes(candidates, plan, state["done"])
    assert remaining < full
    assert remaining == ex.estimate_remaining_bytes(
        candidates, plan, {"labels": [0, 1, 2, 3], "claims": [0, 1], "large": [],
                           "country_iso": [], "country_labels": []}
    )  # fmt: skip
    nothing_done = {unit: [] for unit in ex.PHASE2_UNITS}
    assert ex.estimate_remaining_bytes(candidates, plan, nothing_done) == full


# --- verified snapshot write --------------------------------------------

OLD_SNAPSHOT = '{"old": "an earlier snapshot that must survive a failed write"}\n'


def _damage_reformatted(raw: bytes) -> bytes:
    return json.dumps(json.loads(raw), ensure_ascii=False).encode("utf-8")  # same data


def _damage_incomplete(raw: bytes) -> bytes:
    data = json.loads(raw)
    data["entities"].pop("Q9020")
    return ex.dump_json(data).encode("utf-8")


def _damage_sha(raw: bytes) -> bytes:
    data = json.loads(raw)
    data["candidates_sha256"] = "0" * 64
    return ex.dump_json(data).encode("utf-8")


def _damage_kind(raw: bytes) -> bytes:
    data = json.loads(raw)
    data["kind"] = "phase2-checkpoint"
    return ex.dump_json(data).encode("utf-8")


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (lambda raw: raw[: len(raw) // 2], "not valid JSON|Expecting|Unterminated"),
        (lambda raw: b"\xff\xfe" + raw, "codec|decode"),
        (_damage_incomplete, "items differ"),
        (_damage_sha, "another wikidata_candidates.json"),
        (_damage_kind, "incomplete phase 2 checkpoint"),
        (_damage_reformatted, "differs from what was prepared"),
    ],
    ids=["truncated", "not-utf8", "incomplete", "other-sha", "checkpoint-kind", "other-bytes"],
)
def test_damaged_temporary_snapshot_never_replaces_the_existing_one(
    api: FakeWikidata,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: Any,
    message: str,
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    snapshot_path = tmp_path / "wikidata_snapshot.json"
    snapshot_path.write_text(OLD_SNAPSHOT, encoding="utf-8")
    monkeypatch.setattr(ex, "_read_back", lambda path: damage(path.read_bytes()))

    with pytest.raises(ex.FetchError, match=f"not written \\(checkpoint kept\\): .*({message})"):
        ex.main(FETCH_DETAILS)

    assert snapshot_path.read_text(encoding="utf-8") == OLD_SNAPSHOT  # not replaced
    assert checkpoint.exists()  # kept
    assert not list(tmp_path.glob(".wikidata_snapshot.json.*.tmp"))  # temporary file removed
    state = _read(checkpoint)
    assert len(state["done"]["claims"]) == 4  # all downloads are kept for the next try


def test_checked_snapshot_replaces_an_earlier_one_and_removes_the_checkpoint(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    snapshot_path = tmp_path / "wikidata_snapshot.json"
    snapshot_path.write_text(OLD_SNAPSHOT, encoding="utf-8")

    assert ex.main(FETCH_DETAILS) == 0

    snapshot = _read(snapshot_path)
    candidates_path = tmp_path / "wikidata_candidates.json"
    ex.verify_snapshot(snapshot, _read(candidates_path), ex.file_sha256(candidates_path))
    assert not checkpoint.exists()
    assert not list(tmp_path.glob(".*.tmp"))


def test_after_a_rejected_write_the_retry_needs_no_requests(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    monkeypatch.setattr(ex, "_read_back", lambda path: _damage_incomplete(path.read_bytes()))
    with pytest.raises(ex.FetchError):
        ex.main(FETCH_DETAILS)
    monkeypatch.setattr(ex, "_read_back", lambda path: path.read_bytes())
    api.requests.clear()

    assert ex.main(FETCH_DETAILS) == 0
    assert _phase2_requests(api) == []  # everything came from the checkpoint
    assert not checkpoint.exists()


# --- build only from a verified snapshot ----------------------------------

OLD_PLACES = '{"old": "places.json from an earlier build"}\n'


def _build_ready(api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Phases 1 and 2 done offline; an earlier places.json exists. Returns its path."""
    _details_cli(api, tmp_path, monkeypatch)
    assert ex.main(FETCH_DETAILS) == 0
    places = tmp_path / "places.json"
    places.write_text(OLD_PLACES, encoding="utf-8")
    monkeypatch.setattr(ex, "PLACES", places)
    monkeypatch.setattr(ex, "REPORT", tmp_path / "extract_report.md")
    return places


def test_build_from_a_verified_snapshot_gives_the_same_result(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    snapshot = _read(tmp_path / "wikidata_snapshot.json")
    manual = ex.parse_manual(TEST_MANUAL)  # the build command always applies the manual file
    expected_catalog, expected_report = ex.build(_parse(TEST_SELECTION), snapshot, AS_OF, manual)

    assert ex.main(BUILD) == 0

    assert places.read_text(encoding="utf-8") == ex.dump_json(expected_catalog)
    report = (tmp_path / "extract_report.md").read_text(encoding="utf-8")
    assert report == ex.render_report(expected_report, snapshot)


def test_build_refuses_a_snapshot_of_other_candidates(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    candidates_path = tmp_path / "wikidata_candidates.json"
    candidates_path.write_text(candidates_path.read_text(encoding="utf-8") + "\n", "utf-8")

    with pytest.raises(ex.FetchError, match="another wikidata_candidates.json"):
        ex.main(BUILD)
    assert places.read_text(encoding="utf-8") == OLD_PLACES  # not overwritten
    assert not (tmp_path / "extract_report.md").exists()


@pytest.mark.parametrize("damage", ["entity", "country", "searches"])
def test_build_refuses_an_incomplete_snapshot(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    snapshot_path = tmp_path / "wikidata_snapshot.json"
    snapshot = _read(snapshot_path)
    if damage == "entity":
        snapshot["entities"].pop("Q9001")
    elif damage == "country":
        snapshot["countries"].pop("Q9100")
    else:
        snapshot["searches"].pop("AMB")
    snapshot_path.write_text(ex.dump_json(snapshot), encoding="utf-8")

    with pytest.raises(ex.FetchError, match="snapshot"):
        ex.main(BUILD)
    assert places.read_text(encoding="utf-8") == OLD_PLACES


@pytest.mark.parametrize(
    ("replace", "message"),
    [
        ("snapshot-is-candidates", "expected a phase 2 snapshot .*got a phase 1 candidates file"),
        ("snapshot-missing", "wikidata_snapshot.json not found"),
        ("candidates-is-snapshot", "expected a phase 1 candidates file .*got a phase 2 snapshot"),
        ("candidates-is-list", "got not a JSON object"),
    ],
)
def test_build_refuses_wrong_input_files(
    api: FakeWikidata,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replace: str,
    message: str,
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    snapshot_path = tmp_path / "wikidata_snapshot.json"
    candidates_path = tmp_path / "wikidata_candidates.json"
    if replace == "snapshot-is-candidates":
        monkeypatch.setattr(ex, "SNAPSHOT", candidates_path)
    elif replace == "snapshot-missing":
        snapshot_path.unlink()
    elif replace == "candidates-is-snapshot":
        monkeypatch.setattr(ex, "CANDIDATES", snapshot_path)
    else:
        candidates_path.write_text("[1, 2, 3]", encoding="utf-8")

    with pytest.raises(ex.SelectionError, match=message):
        ex.main(BUILD)
    assert places.read_text(encoding="utf-8") == OLD_PLACES


# --- clear errors for the wrong input file --------------------------------


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("phase2", "expected a phase 1 candidates file \\(wikidata_candidates.json\\), "
                   "got an incomplete phase 2 checkpoint"),
        ("phase1", "got an incomplete phase 1 checkpoint"),
        ("snapshot", "got a phase 2 snapshot"),
        ("selection", "got a selection file"),
        ("list", "got not a JSON object"),
        ("not-json", "is not valid JSON"),
        ("missing", "not found"),
    ],
)  # fmt: skip
@pytest.mark.parametrize("command", ["plan-details", "fetch-details"])
def test_candidate_commands_name_the_wrong_file_instead_of_crashing(
    api: FakeWikidata,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: str,
    message: str,
    command: str,
) -> None:
    _details_cli(api, tmp_path, monkeypatch)
    assert ex.main(FETCH_DETAILS) == 0
    wrong = tmp_path / "wrong.json"
    sources = {
        "snapshot": (tmp_path / "wikidata_snapshot.json").read_text(encoding="utf-8"),
        "selection": json.dumps(TEST_SELECTION),
        "list": "[]",
        "not-json": "{oops",
        "phase1": json.dumps(ex.new_checkpoint(_parse(TEST_SELECTION), "0" * 64, PHASE1)),
        "phase2": json.dumps(
            ex.new_details_checkpoint(
                ex.plan_details(_read(tmp_path / "wikidata_candidates.json")), "0" * 64, PHASE2
            )
        ),
    }
    if content != "missing":
        wrong.write_text(sources[content], encoding="utf-8")
    monkeypatch.setattr(ex, "CANDIDATES", wrong)
    api.requests.clear()
    args = ["plan-details"] if command == "plan-details" else FETCH_DETAILS

    with pytest.raises(ex.SelectionError, match=message):
        ex.main(args)
    assert api.requests == []  # refused before any request


def test_plan_details_function_refuses_a_phase2_checkpoint(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _details_cli(api, tmp_path, monkeypatch)
    state = ex.new_details_checkpoint(
        ex.plan_details(_read(tmp_path / "wikidata_candidates.json")), "0" * 64, PHASE2
    )
    with pytest.raises(ex.SelectionError, match="incomplete phase 2 checkpoint"):
        ex.plan_details(state)
    with pytest.raises(ex.SelectionError, match="expected a phase 1 candidates file"):
        ex.plan_details({"schema_version": ex.CANDIDATES_SCHEMA, "something": 1})


def test_build_function_refuses_a_phase1_checkpoint() -> None:
    checkpoint = ex.new_checkpoint(_parse(TEST_SELECTION), "0" * 64, PHASE1)
    with pytest.raises(ex.SelectionError, match="expected a phase 2 snapshot"):
        ex.build(_parse(TEST_SELECTION), checkpoint)


# --- estimate wording and per-run limit -----------------------------------


def test_estimate_is_not_presented_as_a_guaranteed_maximum(
    candidates: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    text = "\n".join(ex.describe_candidates(candidates))
    assert "upper bound" not in text
    assert "not a guaranteed maximum" in text and "per run" in text
    assert "never larger" not in (ex.estimate_details_bytes.__doc__ or "")
    with pytest.raises(SystemExit):
        ex.main(["fetch-details", "--help"])
    assert "not cumulative" in " ".join(capsys.readouterr().out.split())


# --- schema 4: country codes through explicit P8327 -----------------------------------------

GREGORIAN_URL = "http://www.wikidata.org/entity/Q1985727"
JULIAN_URL = "http://www.wikidata.org/entity/Q1985786"


def _item_value(qid: str) -> dict[str, Any]:
    return {
        "snaktype": "value",
        "datavalue": {"type": "wikibase-entityid", "value": {"entity-type": "item", "id": qid}},
    }


def _p297(
    value: str,
    rank: str = "normal",
    intended: list[str] | None = None,
    reason: list[str] | None = None,
) -> dict[str, Any]:
    qualifiers: dict[str, Any] = {}
    if intended:
        qualifiers["P8327"] = [_item_value(q) for q in intended]
    if reason:
        qualifiers["P2241"] = [_item_value(q) for q in reason]
    statement: dict[str, Any] = {
        "mainsnak": {"snaktype": "value", "datavalue": {"type": "string", "value": value}},
        "rank": rank,
        "type": "statement",
    }
    if qualifiers:
        statement["qualifiers"] = qualifiers
    return statement


def _iso_answer(*statements: dict[str, Any]) -> dict[str, Any]:
    return {"claims": {"P297": list(statements)} if statements else {}}


def _info(*statements: dict[str, Any]) -> dict[str, Any]:
    return ex.country_iso_info(_iso_answer(*statements))


NL_TARGET = _info(_p297("NL"))  # e.g. Q29999, Kingdom of the Netherlands
NL_CONSTITUENT = _info(_p297("NL", "deprecated", ["Q29999"], ["Q28091153"]))  # e.g. Q55


def test_p8327_normalises_a_deprecated_code_to_its_explicit_target() -> None:
    assert ex.p8327_target(NL_CONSTITUENT) == "Q29999"
    assert NL_CONSTITUENT["deprecated"] == [
        {"value": "NL", "intended_subject": ["Q29999"], "reason": ["Q28091153"]}
    ]
    assert ex.resolve_country_iso(NL_CONSTITUENT, NL_TARGET) == {
        "iso2": "NL",
        "iso2_source": "P8327",
        "iso2_via": {"qid": "Q29999", "iso2": "NL"},
        "iso2_note": None,
    }


@pytest.mark.parametrize(
    ("info", "target", "note"),
    [
        (_info(_p297("NL", "deprecated", ["Q29999", "Q31"])), NL_TARGET, "several items"),
        (
            _info(_p297("NL", "deprecated", ["Q29999"]), _p297("NL", "deprecated", ["Q31"])),
            NL_TARGET,
            "several items",
        ),
        (NL_CONSTITUENT, _info(), "has 0 current P297"),
        (NL_CONSTITUENT, _info(_p297("NL"), _p297("BQ")), "has 2 current P297"),
        (NL_CONSTITUENT, None, "not retrieved"),
        (_info(_p297("AN", "deprecated", ["Q29999"])), NL_TARGET, "differs"),
        (_info(_p297("NL", "deprecated")), NL_TARGET, "no P8327"),
        (_info(), None, "no P8327"),
        (_info(_p297("FR"), _p297("FX")), None, "several current"),
    ],
    ids=[
        "two-targets-one-statement",
        "two-targets-two-statements",
        "target-without-code",
        "target-with-two-codes",
        "target-not-retrieved",
        "code-mismatch",
        "deprecated-without-p8327",
        "nothing",
        "several-current",
    ],
)
def test_p8327_is_not_applied_when_anything_is_unclear(
    info: dict[str, Any], target: dict[str, Any] | None, note: str
) -> None:
    resolved = ex.resolve_country_iso(info, target)
    assert resolved["iso2"] is None and resolved["iso2_source"] is None
    assert resolved["iso2_via"] is None and note in resolved["iso2_note"]


def test_a_current_code_wins_and_p8327_is_never_followed_then() -> None:
    info = _info(_p297("FR"), _p297("FX", "deprecated", ["Q31"]))
    assert ex.p8327_target(info) is None
    assert ex.resolve_country_iso(info, None)["iso2"] == "FR"
    preferred = _info(_p297("XA"), _p297("XB", "preferred"))
    assert ex.resolve_country_iso(preferred, None)["iso2"] == "XB"  # preferred over normal


def _with_p8327_country(api: FakeWikidata, target_code: str = "FR") -> None:
    """Q9101 has only a deprecated P297 FR pointing (P8327) to Q9200, whose P297 is given."""
    api.claims_override["Q9101:P297"] = _iso_answer(
        _p297("FR", "deprecated", ["Q9200"], ["Q28091153"])
    )
    api.claims_override["Q9200:P297"] = _iso_answer(_p297(target_code))


def test_phase2_follows_p8327_and_build_reports_it(api: FakeWikidata, selection: Any) -> None:
    _with_p8327_country(api)
    client, _, http = _client(api)
    with http:
        candidates = ex.fetch_candidates(selection, client, PHASE1)
        snapshot = ex.fetch_details(candidates, client, PHASE2)

    assert [r.url.params["entity"] for r in api.of(action="wbgetclaims", property="P297")] == [
        "Q9100",
        "Q9101",
        "Q9200",  # the target: requested once, after every country
    ]
    country = snapshot["countries"]["Q9101"]
    assert country["iso2"] == "FR" and country["iso2_source"] == "P8327"
    assert country["iso2_via"] == {"qid": "Q9200", "iso2": "FR"}
    assert country["iso2_deprecated"][0]["intended_subject"] == ["Q9200"]
    assert "Q9200" not in snapshot["countries"]  # P17 is never replaced
    catalog, report = ex.build(selection, snapshot, AS_OF)
    assert "TTA" in report.confirmed
    [line] = report.countries_via
    assert line.startswith("FR: Q9101 (Otherland)") and "through P8327 from Q9200 (FR)" in line
    assert "## Country codes through P8327 (deprecated P297)" in ex.render_report(report, snapshot)


def test_a_p8327_code_must_still_match_the_selection(api: FakeWikidata, selection: Any) -> None:
    api.claims_override["Q9101:P297"] = _iso_answer(_p297("DE", "deprecated", ["Q9200"]))
    api.claims_override["Q9200:P297"] = _iso_answer(_p297("DE"))
    client, _, http = _client(api)
    with http:
        snapshot = ex.fetch_details(ex.fetch_candidates(selection, client, PHASE1), client, PHASE2)
    assert snapshot["countries"]["Q9101"]["iso2"] == "DE"
    _, report = ex.build(selection, snapshot, AS_OF)
    assert report.excluded["TTA"] == "country FR not confirmed (Wikidata: DE)"


def test_phase2_resumes_inside_the_p8327_target_step(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    _with_p8327_country(api)
    api.fail["wbgetclaims:Q9200:P297"] = _timeouts()
    with pytest.raises(ex.FetchError):
        ex.main(FETCH_DETAILS)
    state = _read(checkpoint)
    assert state["done"]["country_iso"] == ["Q9100", "Q9101"]
    assert state["done"]["country_targets"] == [] and state["data"]["country_targets"] == {}
    api.requests.clear()

    assert ex.main(FETCH_DETAILS) == 0
    assert _phase2_requests(api) == ["P297:Q9200", "aliases:Q9100"]
    assert (
        _read(tmp_path / "wikidata_snapshot.json")["countries"]["Q9101"]["iso2_source"] == "P8327"
    )


def test_a_target_marked_done_without_all_countries_is_refused(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    api.fail["wbgetclaims:Q9101:P297"] = _timeouts()
    with pytest.raises(ex.FetchError):
        ex.main(FETCH_DETAILS)
    state = _read(checkpoint)
    state["done"]["country_targets"] = ["Q9200"]
    state["data"]["country_targets"] = {"Q9200": {"current": ["FR"], "deprecated": []}}
    checkpoint.write_text(json.dumps(state), encoding="utf-8")
    api.requests.clear()

    with pytest.raises(ex.FetchError, match="inconsistent"):
        ex.main(FETCH_DETAILS)
    assert api.requests == []


# --- schema 4: closure dates ------------------------------------------------------------------


def _time(
    value: str,
    precision: int = 11,
    calendar: str = GREGORIAN_URL,
    rank: str = "normal",
    snaktype: str = "value",
) -> dict[str, Any]:
    if snaktype != "value":
        return {"mainsnak": {"snaktype": snaktype}, "rank": rank}
    datavalue = {
        "type": "time",
        "value": {"time": value, "precision": precision, "calendarmodel": calendar},
    }
    return {"mainsnak": {"snaktype": "value", "datavalue": datavalue}, "rank": rank}


def test_closure_statements_keep_precision_calendar_and_rank() -> None:
    dates, unknown = ex.closure_statements("P3999", [_time("+2019-04-06T00:00:00Z")])
    assert dates == [
        {
            "property": "P3999",
            "time": "+2019-04-06T00:00:00Z",
            "precision": 11,
            "calendarmodel": "Q1985727",
            "rank": "normal",
        }
    ]
    assert unknown is False


def test_closure_ranks_deprecated_ignored_preferred_wins() -> None:
    deprecated_only = [_time("+2010-01-01T00:00:00Z", rank="deprecated")]
    assert ex.closure_statements("P576", deprecated_only) == ([], False)
    mixed = [
        _time("+2010-01-01T00:00:00Z", rank="normal"),
        _time("+2030-01-01T00:00:00Z", rank="preferred"),
        _time("+2000-01-01T00:00:00Z", rank="deprecated"),
    ]
    dates, _ = ex.closure_statements("P576", mixed)
    assert [(d["time"], d["rank"]) for d in dates] == [("+2030-01-01T00:00:00Z", "preferred")]
    two_normal = [_time("+2010-01-01T00:00:00Z"), _time("+2011-01-01T00:00:00Z")]
    assert len(ex.closure_statements("P576", two_normal)[0]) == 2


def test_somevalue_is_unknown_and_novalue_is_no_closure() -> None:
    assert ex.closure_statements("P576", [_time("", snaktype="somevalue")]) == ([], True)
    assert ex.closure_statements("P576", [_time("", snaktype="novalue")]) == ([], False)


@pytest.mark.parametrize(
    ("time_value", "precision", "calendar", "end"),
    [
        ("+2019-04-06T00:00:00Z", 11, GREGORIAN_URL, date(2019, 4, 6)),
        ("+2019-04-06T00:00:00Z", 14, GREGORIAN_URL, date(2019, 4, 6)),  # finer than a day
        ("+2024-02-00T00:00:00Z", 10, GREGORIAN_URL, date(2024, 2, 29)),  # leap February
        ("+2023-02-00T00:00:00Z", 10, GREGORIAN_URL, date(2023, 2, 28)),
        ("+2019-00-00T00:00:00Z", 9, GREGORIAN_URL, date(2019, 12, 31)),
        ("+2010-00-00T00:00:00Z", 8, GREGORIAN_URL, None),  # a decade: too coarse
        ("+2000-00-00T00:00:00Z", 7, GREGORIAN_URL, None),
        ("+2019-04-06T00:00:00Z", 11, JULIAN_URL, None),  # Julian calendar: not used
        ("-0500-00-00T00:00:00Z", 9, GREGORIAN_URL, None),  # before the common era
        ("+2019-13-00T00:00:00Z", 10, GREGORIAN_URL, None),  # malformed month
        ("2019-04-06", 11, GREGORIAN_URL, None),  # not Wikidata's time format
    ],
)
def test_closure_end_date_is_the_last_day_of_the_period(
    time_value: str, precision: int, calendar: str, end: date | None
) -> None:
    [entry], _ = ex.closure_statements("P576", [_time(time_value, precision, calendar)])
    assert ex.closure_end_date(entry) == end


def _entity_with(*statements: dict[str, Any], prop: str = "P3999") -> dict[str, Any]:
    return ex.trim_claims_part({prop: list(statements)})


@pytest.mark.parametrize(
    ("statements", "as_of", "state"),
    [
        ([], date(2026, 11, 30), "open"),
        ([_time("+2019-04-06T00:00:00Z")], date(2026, 11, 30), "closed"),
        ([_time("+2026-11-30T00:00:00Z")], date(2026, 11, 30), "closed"),  # boundary: same day
        ([_time("+2026-12-01T00:00:00Z")], date(2026, 11, 30), "future"),
        ([_time("+2026-11-00T00:00:00Z", 10)], date(2026, 11, 30), "closed"),
        ([_time("+2026-11-00T00:00:00Z", 10)], date(2026, 11, 29), "future"),  # month not over
        ([_time("+2026-00-00T00:00:00Z", 9)], date(2026, 11, 30), "future"),  # year not over
        ([_time("+2026-00-00T00:00:00Z", 9)], date(2026, 12, 31), "closed"),
        ([_time("+2010-00-00T00:00:00Z", 8)], date(2026, 11, 30), "doubtful"),
        ([_time("+2019-04-06T00:00:00Z", 11, JULIAN_URL)], date(2026, 11, 30), "doubtful"),
        ([_time("", snaktype="somevalue")], date(2026, 11, 30), "doubtful"),
        (
            [_time("+2019-04-06T00:00:00Z"), _time("+2030-01-01T00:00:00Z")],
            date(2026, 11, 30),
            "doubtful",  # contradictory: one past, one future
        ),
        ([_time("+2019-04-06T00:00:00Z", rank="deprecated")], date(2026, 11, 30), "open"),
    ],
)
def test_closure_status_against_as_of(
    statements: list[dict[str, Any]], as_of: date, state: str
) -> None:
    assert ex.closure_status(_entity_with(*statements), as_of).state == state


def test_closure_detail_names_property_date_precision_and_period_end() -> None:
    status = ex.closure_status(_entity_with(_time("+2019-04-00T00:00:00Z", 10)), AS_OF)
    assert status.detail == (
        "P3999 +2019-04-00T00:00:00Z (precision 10, calendar Q1985727, rank normal), "
        "period ends 2019-04-30"
    )


# --- build: closed airports leave before the ambiguity check ---------------------------------


def _close(snapshot: dict[str, Any], qid: str, *statements: dict[str, Any]) -> None:
    part = ex.trim_claims_part({"P3999": list(statements)})
    snapshot["entities"][qid]["closures"] = part["closures"]
    snapshot["entities"][qid]["closure_unknown"] = part["closure_unknown"]


def test_a_closed_old_airport_leaves_the_open_new_one(
    snapshot: dict[str, Any], selection: Any
) -> None:
    _close(snapshot, "Q9005", _time("+2019-04-06T00:00:00Z"))  # e.g. the old IST
    catalog, report = ex.build(selection, snapshot, AS_OF)

    amb = next(p for p in catalog["places"] if p["code"] == "AMB")
    assert amb["qid"] == "Q9006" and "AMB" not in report.excluded
    [line] = [c for c in report.closed if c.startswith("AMB")]
    assert line.startswith("AMB: Q9005 (")
    assert "P3999 +2019-04-06T00:00:00Z (precision 11, calendar Q1985727" in line
    assert "period ends 2019-04-06 — closed on or before 2026-11-30" in line
    text = ex.render_report(report, snapshot)
    assert "## Closed airport items left out (before the ambiguity check)" in text
    assert f"- {line}" in text


def test_two_open_airports_stay_ambiguous(snapshot: dict[str, Any], selection: Any) -> None:
    _close(snapshot, "Q9005", _time("+2030-01-01T00:00:00Z"))  # a future date excludes nothing
    _, report = ex.build(selection, snapshot, AS_OF)
    assert report.excluded["AMB"] == "ambiguous: several airport items carry AMB (Q9005, Q9006)"
    assert any(
        n.startswith("AMB: Q9005") and "after the as-of date" in n for n in report.closure_notes
    )


@pytest.mark.parametrize(
    "statement",
    [
        _time("+2010-00-00T00:00:00Z", 8),
        _time("+2019-04-06T00:00:00Z", 11, JULIAN_URL),
        _time("", snaktype="somevalue"),
    ],
    ids=["coarse", "julian", "somevalue"],
)
def test_doubtful_closure_data_never_excludes(
    snapshot: dict[str, Any], selection: Any, statement: dict[str, Any]
) -> None:
    _close(snapshot, "Q9005", statement)
    _, report = ex.build(selection, snapshot, AS_OF)
    assert report.excluded["AMB"].startswith("ambiguous")
    assert any(n.startswith("AMB: Q9005") for n in report.closure_notes)
    assert not [c for c in report.closed if c.startswith("AMB")]


def test_closure_depends_only_on_the_as_of_date(snapshot: dict[str, Any], selection: Any) -> None:
    # CLO (Q9004) has P3999 2020-01-01 in the fixtures.
    _, before = ex.build(selection, snapshot, date(2019, 12, 31))
    _, on_the_day = ex.build(selection, snapshot, date(2020, 1, 1))
    assert "CLO" in before.confirmed and before.closure_notes
    assert on_the_day.excluded["CLO"] == "every airport item carrying CLO is closed (Q9004)"


def test_build_is_reproducible_for_the_same_as_of(snapshot: dict[str, Any], selection: Any) -> None:
    first, report_a = ex.build(selection, json.loads(json.dumps(snapshot)), AS_OF)
    second, report_b = ex.build(selection, json.loads(json.dumps(snapshot)), AS_OF)
    assert first["as_of"] == "2026-11-30" and first["schema_version"] == ex.PLACES_SCHEMA
    assert ex.dump_json(first) == ex.dump_json(second)
    assert ex.render_report(report_a, snapshot) == ex.render_report(report_b, snapshot)
    assert "Closures judged as of 2026-11-30" in ex.render_report(report_a, snapshot)


def test_build_without_as_of_uses_the_utc_date(snapshot: dict[str, Any], selection: Any) -> None:
    catalog, _ = ex.build(selection, snapshot)
    assert catalog["as_of"] == datetime.now(UTC).date().isoformat()


@pytest.mark.parametrize("value", ["2026-13-01", "2026-02-30", "2026-1-1", "today", "20261130"])
def test_as_of_must_be_an_iso_date(value: str) -> None:
    with pytest.raises(ex.SelectionError, match="--as-of"):
        ex.parse_as_of(value)


def test_build_command_records_as_of_and_rejects_a_bad_one(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    with pytest.raises(ex.SelectionError, match="--as-of"):
        ex.main(["build", "--as-of", "30.11.2026"])
    assert places.read_text(encoding="utf-8") == OLD_PLACES

    assert ex.main(["build", "--as-of", "2019-12-31"]) == 0
    first = places.read_bytes()
    assert _read(places)["as_of"] == "2019-12-31"
    assert ex.main(["build", "--as-of", "2019-12-31"]) == 0
    assert places.read_bytes() == first  # same inputs, same output


# --- schema 4: snapshot validation before build ---------------------------------------------


@pytest.mark.parametrize(
    "damage",
    [
        "no-closures",
        "closure-fields",
        "closure-property",
        "closure-unknown",
        "country-source",
        "p8327-without-via",
        "via-without-p8327",
        "iso-invalid",
        "labels-invalid",
        "requests",
        "retrieved-at",
        "alias-not-list",
    ],
)
def test_check_snapshot_refuses_malformed_schema4_fields(
    candidates: dict[str, Any], snapshot: dict[str, Any], damage: str
) -> None:
    entity = snapshot["entities"]["Q9001"]
    country = snapshot["countries"]["Q9101"]
    if damage == "no-closures":
        entity.pop("closures")
    elif damage == "closure-fields":
        entity["closures"] = [{"property": "P576", "time": "+2019-01-01T00:00:00Z"}]
    elif damage == "closure-property":
        entity["closures"] = [{f: None for f in ex.CLOSURE_FIELDS} | {"property": "P31"}]
    elif damage == "closure-unknown":
        entity["closure_unknown"] = ["P31"]
    elif damage == "country-source":
        country.pop("iso2_source")
    elif damage == "p8327-without-via":
        country["iso2_source"] = "P8327"
    elif damage == "via-without-p8327":
        country["iso2_via"] = {"qid": "Q1", "iso2": "FR"}
    elif damage == "iso-invalid":
        country["iso2"] = "fr"
    elif damage == "labels-invalid":
        country["labels"] = ["Otherland"]
    elif damage == "requests":
        snapshot["requests"] = {"count": 1}
    elif damage == "retrieved-at":
        snapshot.pop("retrieved_at")
    else:
        entity["aliases"] = {"en": "not a list"}
    with pytest.raises(ex.FetchError, match="snapshot"):
        ex.check_snapshot(snapshot, candidates)


def _legacy(snapshot: dict[str, Any], *, iso_none: tuple[str, ...] = ()) -> dict[str, Any]:
    """The same data in the schema 3 format (what the real snapshot has today)."""
    old = json.loads(json.dumps(snapshot))
    old["schema_version"] = 3
    for entity in old["entities"].values():
        entity.pop("closures")
        entity.pop("closure_unknown")
    old["countries"] = {
        qid: {
            "iso2": None if qid in iso_none else c["iso2"],
            "labels": c["labels"],
            "mul_label": c["mul_label"],
        }
        for qid, c in old["countries"].items()
    }
    return old


def test_a_schema3_snapshot_asks_for_upgrade_snapshot(
    candidates: dict[str, Any], snapshot: dict[str, Any], selection: Any
) -> None:
    old = _legacy(snapshot)
    with pytest.raises(ex.FetchError, match="run upgrade-snapshot"):
        ex.check_snapshot(old, candidates)
    with pytest.raises(ex.SelectionError, match="run upgrade-snapshot"):
        ex.build(selection, old, AS_OF)
    with pytest.raises(ex.SelectionError, match="run upgrade-snapshot"):
        ex.require_file(old, "snapshot", Path("wikidata_snapshot.json"))
    ex.check_snapshot(old, candidates, schema=3)  # complete as a schema 3 snapshot


def test_the_candidates_file_keeps_schema_3(candidates: dict[str, Any]) -> None:
    assert candidates["schema_version"] == ex.CANDIDATES_SCHEMA == 3
    ex.plan_details(candidates)  # an existing schema 3 candidates file still works


# --- build: places.json and the report as a verified pair -----------------------------------


def test_report_replace_failure_restores_the_previous_places(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    report = tmp_path / "extract_report.md"
    report.write_text("old report\n", encoding="utf-8")
    real_replace = ex.os.replace

    def replace(src: Any, dst: Any) -> None:
        if Path(dst) == report:
            raise PermissionError("report locked")  # e.g. open in an editor on Windows
        real_replace(src, dst)

    monkeypatch.setattr(ex.os, "replace", replace)
    with pytest.raises(ex.FetchError, match="build outputs not written.*report locked"):
        ex.main(BUILD)
    assert places.read_text(encoding="utf-8") == OLD_PLACES
    assert report.read_text(encoding="utf-8") == "old report\n"
    assert not list(tmp_path.glob(".*.tmp"))


def test_report_replace_failure_without_earlier_places_leaves_none(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    places.unlink()
    real_replace = ex.os.replace

    def replace(src: Any, dst: Any) -> None:
        if Path(dst).name == "extract_report.md":
            raise OSError("disk full")
        real_replace(src, dst)

    monkeypatch.setattr(ex.os, "replace", replace)
    with pytest.raises(ex.FetchError, match="disk full"):
        ex.main(BUILD)
    assert not places.exists() and not (tmp_path / "extract_report.md").exists()


@pytest.mark.parametrize("target", ["places.json", "extract_report.md"])
def test_a_damaged_temporary_output_replaces_nothing(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    real = ex._read_back
    monkeypatch.setattr(
        ex, "_read_back", lambda path: real(path)[:-10] if target in path.name else real(path)
    )
    with pytest.raises(ex.FetchError, match="build outputs not written"):
        ex.main(BUILD)
    assert places.read_text(encoding="utf-8") == OLD_PLACES
    assert not (tmp_path / "extract_report.md").exists()
    assert not list(tmp_path.glob(".*.tmp"))


@pytest.mark.parametrize(
    ("places_text", "report_text"),
    [
        ('{"places": []}\n', "# Places extraction report\n2026-11-30\n"),  # no schema / as-of
        (None, "an incomplete report"),
    ],
)
def test_outputs_are_checked_before_writing(
    tmp_path: Path, places_text: str | None, report_text: str
) -> None:
    good = ex.dump_json({"schema_version": ex.PLACES_SCHEMA, "as_of": "2026-11-30", "places": []})
    places, report = tmp_path / "places.json", tmp_path / "extract_report.md"
    with pytest.raises(ex.FetchError, match="not written"):
        ex.write_build_outputs(places, places_text or good, report, report_text, "2026-11-30")
    assert not places.exists() and not report.exists()


# --- upgrade-snapshot (schema 3 -> 4), offline against the fake API -------------------------

UPGRADE = ["upgrade-snapshot", "--confirm-network", "--contact-url", TEST_CONTACT]


def _upgrade_ready(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, bytes]:
    """A schema 3 snapshot (Q9101 without a current code) on disk; returns it and its bytes."""
    _details_cli(api, tmp_path, monkeypatch)
    assert ex.main(FETCH_DETAILS) == 0
    snapshot_path = tmp_path / "wikidata_snapshot.json"
    snapshot_path.write_text(
        ex.dump_json(_legacy(_read(snapshot_path), iso_none=("Q9101",))), encoding="utf-8"
    )
    monkeypatch.setattr(ex, "UPGRADE_CHECKPOINT", tmp_path / "wikidata_snapshot.upgrade.json")
    _with_p8327_country(api)
    api.requests.clear()
    return snapshot_path, snapshot_path.read_bytes()


def test_upgrade_snapshot_requests_only_what_schema_3_lacks(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path, source = _upgrade_ready(api, tmp_path, monkeypatch)
    source_sha = ex.hashlib.sha256(source).hexdigest()

    assert ex.main(UPGRADE) == 0

    assert _phase2_requests(api) == ["P297:Q9101", "P297:Q9200", "P3999:Q9004"]
    upgraded = _read(snapshot_path)
    candidates_path = tmp_path / "wikidata_candidates.json"
    ex.verify_snapshot(upgraded, _read(candidates_path), ex.file_sha256(candidates_path))
    assert upgraded["schema_version"] == 4
    assert upgraded["countries"]["Q9101"]["iso2_source"] == "P8327"
    assert upgraded["countries"]["Q9100"] == {
        **upgraded["countries"]["Q9100"],
        "iso2": "CH",
        "iso2_source": "P297",
        "iso2_deprecated": None,  # not requested again
    }
    assert upgraded["entities"]["Q9004"]["closures"][0]["time"] == "+2020-01-01T00:00:00Z"
    assert upgraded["entities"]["Q9004"]["claims"]["P3999"] == ["time"]  # claims kept as they were
    assert upgraded["entities"]["Q9001"]["closures"] == []
    assert upgraded["upgrade"]["source_sha256"] == source_sha
    assert upgraded["upgrade"]["requests"]["count"] == 3
    backup = tmp_path / f"wikidata_snapshot.v3-{source_sha[:12]}.json"
    assert backup.read_bytes() == source  # the schema 3 source, byte for byte
    assert not (tmp_path / "wikidata_snapshot.upgrade.json").exists()
    assert not list(tmp_path.glob(".*.tmp"))
    _, report = ex.build(_parse(TEST_SELECTION), upgraded, AS_OF)
    assert report.excluded["CLO"] == "every airport item carrying CLO is closed (Q9004)"


def test_plan_upgrade_is_offline(
    api: FakeWikidata,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot_path, source = _upgrade_ready(api, tmp_path, monkeypatch)
    assert ex.main(["plan-upgrade"]) == 0
    out = capsys.readouterr().out
    assert "1 country P297 requests, 1 closure requests" in out
    assert "Closure pairs: Q9004 P3999" in out
    assert api.requests == [] and snapshot_path.read_bytes() == source


def test_upgrade_stops_safely_and_resumes_from_its_checkpoint(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path, source = _upgrade_ready(api, tmp_path, monkeypatch)
    api.fail["wbgetclaims:Q9004:P3999"] = _timeouts()
    with pytest.raises(ex.FetchError, match="network_error"):
        ex.main(UPGRADE)
    assert snapshot_path.read_bytes() == source  # the source is never touched
    state = _read(tmp_path / "wikidata_snapshot.upgrade.json")
    assert state["kind"] == "upgrade-checkpoint" and state["complete"] is False
    assert state["done"] == {"country_iso": ["Q9101"], "country_targets": ["Q9200"], "closures": []}
    runs = _read(tmp_path / "fetch_diagnostics.json")["runs"]
    assert runs[-1]["phase"] == "upgrade-snapshot" and runs[-1]["result"] == "failed"
    api.requests.clear()

    assert ex.main(UPGRADE) == 0
    assert _phase2_requests(api) == ["P3999:Q9004"]  # finished requests are not repeated
    upgraded = _read(snapshot_path)
    assert upgraded["schema_version"] == 4
    assert upgraded["upgrade"]["requests"]["count"] >= 3  # both runs are counted


def test_a_rejected_upgrade_write_keeps_the_source(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path, source = _upgrade_ready(api, tmp_path, monkeypatch)
    monkeypatch.setattr(ex, "_read_back", lambda path: _damage_incomplete(path.read_bytes()))
    with pytest.raises(ex.FetchError, match="not written"):
        ex.main(UPGRADE)
    assert snapshot_path.read_bytes() == source
    assert (tmp_path / "wikidata_snapshot.upgrade.json").exists()  # kept for the retry
    monkeypatch.setattr(ex, "_read_back", lambda path: path.read_bytes())
    api.requests.clear()
    assert ex.main(UPGRADE) == 0
    assert api.requests == []  # everything came from the upgrade checkpoint


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("schema4", "already has schema 4"),
        ("schema2", "only a schema 3 snapshot"),
        ("entity", "items differ"),
        ("country", "countries differ"),
        ("sha", "another wikidata_candidates.json"),
        ("checkpoint-kind", "not a phase 2 snapshot|expected a phase 2 snapshot"),
        ("not-json", "not valid JSON"),
    ],
)
def test_upgrade_refuses_anything_but_a_verified_schema3_snapshot(
    api: FakeWikidata,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
    message: str,
) -> None:
    snapshot_path, _ = _upgrade_ready(api, tmp_path, monkeypatch)
    data = _read(snapshot_path)
    if damage == "schema4":
        data["schema_version"] = 4
    elif damage == "schema2":
        data["schema_version"] = 2
    elif damage == "entity":
        data["entities"].pop("Q9001")
    elif damage == "country":
        data["countries"].pop("Q9100")
    elif damage == "sha":
        data["candidates_sha256"] = "0" * 64
    elif damage == "checkpoint-kind":
        data["kind"] = "phase2-checkpoint"
    text = "{oops" if damage == "not-json" else ex.dump_json(data)
    snapshot_path.write_text(text, encoding="utf-8")
    before = snapshot_path.read_bytes()

    with pytest.raises((ex.FetchError, ex.SelectionError), match=message):
        ex.main(UPGRADE)
    assert api.requests == [] and snapshot_path.read_bytes() == before
    assert not list(tmp_path.glob("wikidata_snapshot.v3-*.json"))


@pytest.mark.parametrize(
    "how", ["kind", "source-sha", "plan", "unknown-country", "target-too-early", "bad-closure"]
)
def test_damaged_upgrade_checkpoints_are_refused_without_requests(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    snapshot_path, source = _upgrade_ready(api, tmp_path, monkeypatch)
    api.fail["wbgetclaims:Q9004:P3999"] = _timeouts()
    with pytest.raises(ex.FetchError):
        ex.main(UPGRADE)
    checkpoint = tmp_path / "wikidata_snapshot.upgrade.json"
    state = _read(checkpoint)
    if how == "kind":
        state["kind"] = "phase2-checkpoint"
    elif how == "source-sha":
        state["source_sha256"] = "0" * 64
    elif how == "plan":
        state["plan"]["countries"] = []
    elif how == "unknown-country":
        state["done"]["country_iso"].append("Q1")
        state["data"]["country_iso"]["Q1"] = {"current": [], "deprecated": []}
    elif how == "target-too-early":
        state["done"]["country_iso"] = []
        state["data"]["country_iso"] = {}
    else:
        state["done"]["closures"] = ["Q9004|P3999"]
        state["data"]["closures"] = {"Q9004|P3999": {"dates": [{"time": "x"}], "unknown": False}}
    checkpoint.write_text(json.dumps(state), encoding="utf-8")
    api.requests.clear()

    with pytest.raises(ex.FetchError):
        ex.main(UPGRADE)
    assert api.requests == [] and snapshot_path.read_bytes() == source


@pytest.mark.parametrize("extra", [[], ["--confirm-network"], ["--contact-url", TEST_CONTACT]])
def test_upgrade_requires_confirmation_and_contact(extra: list[str]) -> None:
    with pytest.raises(SystemExit):
        ex.main(["upgrade-snapshot", *extra])


# --- places.json and the report as a pair, restored from the exact bytes --------


def _outputs(tmp_path: Path) -> tuple[bytes | None, bytes | None]:
    places, report = tmp_path / "places.json", tmp_path / "extract_report.md"
    return (
        places.read_bytes() if places.exists() else None,
        report.read_bytes() if report.exists() else None,
    )


def _no_build_temporaries(tmp_path: Path) -> bool:
    return not [p for p in tmp_path.iterdir() if p.name.startswith((".places.json", ".extract_"))]


def _fail_replace(monkeypatch: pytest.MonkeyPatch, *, dst: str = "", src_suffix: str = "") -> None:
    real = ex.os.replace

    def replace(src: Any, dst_path: Any) -> None:
        if (dst and Path(dst_path).name == dst) or (src_suffix and str(src).endswith(src_suffix)):
            raise PermissionError(f"cannot replace {Path(dst_path).name}")
        real(src, dst_path)

    monkeypatch.setattr(ex.os, "replace", replace)


OLD_NOT_UTF8 = b"\xff\xfe{old places.json in another encoding}\x00\x81"


def test_previous_places_with_non_utf8_bytes_is_restored_exactly(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    places.write_bytes(OLD_NOT_UTF8)
    (tmp_path / "extract_report.md").write_bytes(b"old report\n")
    _fail_replace(monkeypatch, dst="extract_report.md")

    with pytest.raises(ex.BuildOutputError, match="places.json restored byte for byte"):
        ex.main(BUILD)
    assert _outputs(tmp_path) == (OLD_NOT_UTF8, b"old report\n")  # entirely old
    assert _no_build_temporaries(tmp_path)


def test_failed_report_replace_without_previous_places_leaves_neither(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    places.unlink()
    _fail_replace(monkeypatch, dst="extract_report.md")

    with pytest.raises(ex.BuildOutputError, match="removed \\(there was none before\\)"):
        ex.main(BUILD)
    assert _outputs(tmp_path) == (None, None)
    assert _no_build_temporaries(tmp_path)


def test_failed_restore_is_reported_as_inconsistent_with_the_exact_state(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    places.write_bytes(OLD_NOT_UTF8)
    (tmp_path / "extract_report.md").write_bytes(b"old report\n")
    _fail_replace(monkeypatch, dst="extract_report.md", src_suffix=".previous")

    with pytest.raises(ex.BuildOutputError) as caught:
        ex.main(BUILD)
    message = str(caught.value)
    assert message.startswith("INCONSISTENT build outputs")
    assert "places.json is the NEW version (as of 2026-11-30)" in message
    assert "extract_report.md is the PREVIOUS version" in message
    assert "built" not in message and "kept as they were" not in message
    [saved] = [p for p in tmp_path.iterdir() if p.name.endswith(".previous")]
    assert str(saved) in message and saved.read_bytes() == OLD_NOT_UTF8  # kept, not deleted
    assert _read(places)["as_of"] == "2026-11-30"  # really the new one, as stated
    assert (tmp_path / "extract_report.md").read_bytes() == b"old report\n"


def test_failed_removal_of_new_places_is_reported_as_inconsistent(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    places.unlink()
    _fail_replace(monkeypatch, dst="extract_report.md")
    real_unlink = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "places.json":
            raise PermissionError("locked")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(
        ex.BuildOutputError, match="INCONSISTENT.*there was no previous places.json"
    ):
        ex.main(BUILD)
    assert places.exists() and not (tmp_path / "extract_report.md").exists()


@pytest.mark.parametrize("step", ["fsync", "places-replace", "read-back"])
def test_failures_before_the_report_replace_change_nothing(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    places.write_bytes(OLD_PLACES.encode())
    (tmp_path / "extract_report.md").write_bytes(b"old report\n")
    if step == "fsync":
        monkeypatch.setattr(ex.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk full")))
    elif step == "places-replace":
        _fail_replace(monkeypatch, dst="places.json")
    else:
        real = ex._read_back
        monkeypatch.setattr(
            ex, "_read_back", lambda p: b"x" if p.name.endswith(".previous") else real(p)
        )

    with pytest.raises(ex.BuildOutputError, match="nothing was replaced"):
        ex.main(BUILD)
    assert _outputs(tmp_path) == (OLD_PLACES.encode(), b"old report\n")
    assert _no_build_temporaries(tmp_path)


def test_a_foreign_file_with_a_temporary_name_is_never_overwritten_or_removed(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    foreign = tmp_path / f".places.json.{ex.os.getpid()}.tmp"
    foreign.write_bytes(b"not ours")

    with pytest.raises(ex.BuildOutputError, match="nothing was replaced"):
        ex.main(BUILD)
    assert foreign.read_bytes() == b"not ours"
    assert places.read_text(encoding="utf-8") == OLD_PLACES


def test_successful_build_replaces_both_and_leaves_no_temporaries(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    assert ex.main(BUILD) == 0
    assert _read(places)["as_of"] == "2026-11-30"
    assert "2026-11-30" in (tmp_path / "extract_report.md").read_text(encoding="utf-8")
    assert _no_build_temporaries(tmp_path)


# --- strict types in the schema 4 snapshot and the checkpoints ------------------


def _p8327_country(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Q9101 as a valid country whose FR comes through P8327 from Q9200."""
    country = snapshot["countries"]["Q9101"]
    country.update(
        iso2="FR",
        iso2_source="P8327",
        iso2_deprecated=[{"value": "FR", "intended_subject": ["Q9200"], "reason": ["Q28091153"]}],
        iso2_via={"qid": "Q9200", "iso2": "FR"},
        iso2_note=None,
    )
    return country


def _closure(snapshot: dict[str, Any]) -> dict[str, Any]:
    return snapshot["entities"]["Q9004"]["closures"][0]


SNAPSHOT_DAMAGE = {
    "time-int": lambda s: _closure(s).update(time=20200101),
    "precision-bool": lambda s: _closure(s).update(precision=True),
    "precision-str": lambda s: _closure(s).update(precision="11"),
    "calendar-int": lambda s: _closure(s).update(calendarmodel=1985727),
    "rank-deprecated": lambda s: _closure(s).update(rank="deprecated"),
    "rank-int": lambda s: _closure(s).update(rank=1),
    "closure-extra-field": lambda s: _closure(s).update(source="x"),
    "closure-missing-field": lambda s: _closure(s).pop("rank"),
    "closure-property": lambda s: _closure(s).update(property="P31"),
    "closure-unknown-duplicate": lambda s: s["entities"]["Q9004"].update(
        closure_unknown=["P576", "P576"]
    ),
    "closure-unknown-other": lambda s: s["entities"]["Q9004"].update(closure_unknown=["P17"]),
    "deprecated-not-list": lambda s: _p8327_country(s).update(iso2_deprecated={"value": "FR"}),
    "deprecated-missing-field": lambda s: _p8327_country(s)["iso2_deprecated"][0].pop("reason"),
    "deprecated-value-int": lambda s: _p8327_country(s)["iso2_deprecated"][0].update(value=1),
    "deprecated-subject-not-qid": lambda s: _p8327_country(s)["iso2_deprecated"][0].update(
        intended_subject=["29999"]
    ),
    "deprecated-reason-not-list": lambda s: _p8327_country(s)["iso2_deprecated"][0].update(
        reason="Q28091153"
    ),
    "source-unknown": lambda s: s["countries"]["Q9101"].update(iso2_source="P17"),
    "iso-three-letters": lambda s: s["countries"]["Q9101"].update(iso2="FRA"),
    "via-extra-rank": lambda s: _p8327_country(s)["iso2_via"].update(rank="normal"),
    "via-bad-qid": lambda s: _p8327_country(s)["iso2_via"].update(qid="29999"),
    "via-bad-iso": lambda s: _p8327_country(s)["iso2_via"].update(iso2="fr"),
    "via-not-the-target": lambda s: _p8327_country(s)["iso2_via"].update(qid="Q9300"),
    "via-one-of-two-targets": lambda s: _p8327_country(s)["iso2_deprecated"].append(
        {"value": "FR", "intended_subject": ["Q9300"], "reason": []}
    ),
    "deprecated-value-differs": lambda s: _p8327_country(s)["iso2_deprecated"][0].update(
        value="FX"
    ),
    "via-with-p297": lambda s: s["countries"]["Q9101"].update(
        iso2_via={"qid": "Q9200", "iso2": "FR"}
    ),
    "no-code-no-note": lambda s: s["countries"]["Q9101"].update(
        iso2=None, iso2_source=None, iso2_note=None
    ),
    "country-label-language": lambda s: s["countries"]["Q9101"]["labels"].update(es="Otra"),
}


def test_a_valid_p8327_country_passes_the_strict_check(
    candidates: dict[str, Any], snapshot: dict[str, Any]
) -> None:
    _p8327_country(snapshot)
    ex.check_snapshot(snapshot, candidates)


@pytest.mark.parametrize("damage", list(SNAPSHOT_DAMAGE))
def test_strict_snapshot_check_refuses_wrong_types_and_links(
    candidates: dict[str, Any], snapshot: dict[str, Any], damage: str
) -> None:
    SNAPSHOT_DAMAGE[damage](snapshot)
    with pytest.raises(ex.FetchError, match="^snapshot: "):
        ex.check_snapshot(snapshot, candidates)


def test_build_command_refuses_a_wrongly_typed_snapshot_before_writing(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    snapshot_path = tmp_path / "wikidata_snapshot.json"
    snapshot = _read(snapshot_path)
    _closure(snapshot)["time"] = 20200101  # would crash closure_end_date with a TypeError
    snapshot_path.write_text(ex.dump_json(snapshot), encoding="utf-8")

    with pytest.raises(ex.FetchError, match="closure time is not a string or null"):
        ex.main(BUILD)
    assert places.read_text(encoding="utf-8") == OLD_PLACES
    assert not (tmp_path / "extract_report.md").exists()


@pytest.mark.parametrize(
    "how", ["precision-bool", "time-int", "subject-not-qid", "deprecated-not-list"]
)
def test_upgrade_checkpoint_data_is_type_checked(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    snapshot_path, source = _upgrade_ready(api, tmp_path, monkeypatch)
    api.fail["wbgetclaims:Q9004:P3999"] = _timeouts()
    with pytest.raises(ex.FetchError):
        ex.main(UPGRADE)
    checkpoint = tmp_path / "wikidata_snapshot.upgrade.json"
    state = _read(checkpoint)
    info = state["data"]["country_iso"]["Q9101"]
    entry = {f: None for f in ex.CLOSURE_FIELDS} | {"property": "P3999"}
    if how == "precision-bool":
        entry["precision"] = True
    elif how == "time-int":
        entry["time"] = 1
    elif how == "subject-not-qid":
        info["deprecated"][0]["intended_subject"] = ["Q9200", 5]
    else:
        info["deprecated"] = "FR"
    if how in ("precision-bool", "time-int"):
        state["done"]["closures"] = ["Q9004|P3999"]
        state["data"]["closures"] = {"Q9004|P3999": {"dates": [entry], "unknown": False}}
    checkpoint.write_text(json.dumps(state), encoding="utf-8")
    api.requests.clear()

    with pytest.raises(ex.FetchError, match="inconsistent"):
        ex.main(UPGRADE)
    assert api.requests == [] and snapshot_path.read_bytes() == source


def test_phase2_checkpoint_closure_data_is_type_checked(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = _details_cli(api, tmp_path, monkeypatch)
    api.fail["claims:Q9007"] = _timeouts()
    with pytest.raises(ex.FetchError):
        ex.main(FETCH_DETAILS)
    state = _read(checkpoint)
    state["data"]["claims"]["Q9004"]["closures"][0]["precision"] = "11"
    checkpoint.write_text(json.dumps(state), encoding="utf-8")
    api.requests.clear()

    with pytest.raises(ex.FetchError, match="inconsistent.*precision"):
        ex.main(FETCH_DETAILS)
    assert api.requests == []


# --- one canonical country per ISO code, from the confirmed places' P17 ---------


def _country(iso: str, source: str, name: str) -> dict[str, Any]:
    via = {"qid": "Q9200", "iso2": iso} if source == "P8327" else None
    deprecated = [{"value": iso, "intended_subject": ["Q9200"], "reason": []}] if via else None
    return {
        "iso2": iso,
        "iso2_source": source,
        "iso2_deprecated": deprecated,
        "iso2_via": via,
        "iso2_note": None,
        "labels": {"en": name},
        "mul_label": None,
    }


def _two_fr_countries(snapshot: dict[str, Any], first: str, second: str) -> None:
    """TTA (Q9002) has two current countries with FR: Q9101 (``first``), Q9102."""
    snapshot["countries"]["Q9101"] = _country("FR", first, "Constituent land")
    snapshot["countries"]["Q9102"] = _country("FR", second, "Kingdom land")
    snapshot["entities"]["Q9002"]["claims"]["P17"] = ["Q9101", "Q9102"]


def test_own_p297_wins_over_p8327_even_with_a_higher_qid(
    candidates: dict[str, Any], snapshot: dict[str, Any], selection: Any
) -> None:
    _two_fr_countries(snapshot, "P8327", "P297")
    ex.check_snapshot(snapshot, candidates)
    catalog, report = ex.build(selection, snapshot, AS_OF)

    [france] = [c for c in catalog["countries"] if c["iso2"] == "FR"]  # one entry per ISO
    assert france["qid"] == "Q9102" and france["names"] == {"en": "Kingdom land"}
    [via] = report.countries_via
    assert via.startswith("FR: Q9101 (Constituent land)")
    assert via.endswith("; not chosen, the catalog uses Q9102")
    [choice] = report.country_choices
    assert choice == (
        "FR: several P17 items of confirmed places: Q9102 (Kingdom land, own P297), "
        "Q9101 (Constituent land, through P8327); the catalog uses Q9102 "
        "(own current P297 before P8327)"
    )
    text = ex.render_report(report, snapshot)
    assert "## Countries with several Wikidata items for one ISO code" in text
    assert [c["iso2"] for c in catalog["countries"]] == sorted(
        c["iso2"] for c in catalog["countries"]
    )


def test_same_source_falls_back_to_the_lower_qid(snapshot: dict[str, Any], selection: Any) -> None:
    _two_fr_countries(snapshot, "P297", "P297")
    catalog, report = ex.build(selection, snapshot, AS_OF)
    assert next(c for c in catalog["countries"] if c["iso2"] == "FR")["qid"] == "Q9101"
    assert report.country_choices[0].endswith("the catalog uses Q9101 (same source: lower QID)")
    assert report.countries_via == []


def test_a_country_without_confirmed_places_is_never_chosen(
    candidates: dict[str, Any], snapshot: dict[str, Any], selection: Any
) -> None:
    # AMB stays ambiguous; one of its items gets a lower-QID country with code FR.
    snapshot["countries"]["Q9050"] = _country("FR", "P297", "Unrelated land")
    snapshot["entities"]["Q9005"]["claims"]["P17"] = ["Q9050"]
    ex.check_snapshot(snapshot, candidates)
    catalog, report = ex.build(selection, snapshot, AS_OF)

    assert "AMB" in report.excluded
    assert next(c for c in catalog["countries"] if c["iso2"] == "FR")["qid"] == "Q9101"
    assert report.country_choices == []
    assert "Q9050" not in json.dumps(catalog)


def test_canonical_country_is_unchanged_for_unique_codes(
    snapshot: dict[str, Any], selection: Any
) -> None:
    catalog, report = ex.build(selection, snapshot, AS_OF)
    assert [(c["iso2"], c["qid"]) for c in catalog["countries"]] == [
        ("CH", "Q9100"),
        ("FR", "Q9101"),
    ]
    assert report.country_choices == [] and report.countries_via == []


# --- after the snapshot was replaced; stale checkpoints; restore ---------------


def _restore_args(message: str) -> list[str]:
    [command] = re.findall(r"restore-snapshot [^\n]+", message)
    return command.split()


def test_failed_final_check_names_the_backup_and_the_exact_restore(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path, source = _upgrade_ready(api, tmp_path, monkeypatch)
    source_sha = ex.hashlib.sha256(source).hexdigest()
    real = ex.read_expected

    def broken(path: Path, expected: str) -> dict[str, Any]:
        if path.name == "wikidata_snapshot.json":
            raise ex.SelectionError("read back garbage")
        return real(path, expected)

    monkeypatch.setattr(ex, "read_expected", broken)
    with pytest.raises(ex.FetchError) as caught:
        ex.main(UPGRADE)
    message = str(caught.value)
    current_sha = ex.file_sha256(snapshot_path)
    backup = tmp_path / f"wikidata_snapshot.v3-{source_sha[:12]}.json"
    assert "WAS replaced, but the check after replacing failed: read back garbage" in message
    assert str(backup) in message and source_sha in message
    assert f"--replace-sha256 {current_sha}" in message
    checkpoint = tmp_path / "wikidata_snapshot.upgrade.json"
    assert checkpoint.exists()  # not removed before a confirmed, checked state
    assert backup.read_bytes() == source
    run = _read(tmp_path / "fetch_diagnostics.json")["runs"][-1]
    assert run["result"] == "failed_after_requests" and run["snapshot_replaced"] is True
    assert run["backup"] == str(backup) and run["backup_verified"] is True
    assert "restore-snapshot" in run["recovery"]

    # The printed command works, keeps the replaced file, and a new run needs no requests.
    monkeypatch.setattr(ex, "read_expected", real)
    assert ex.main(_restore_args(message)) == 0
    assert snapshot_path.read_bytes() == source
    assert (tmp_path / f"wikidata_snapshot.replaced-{current_sha[:12]}.json").exists()
    assert backup.read_bytes() == source and checkpoint.exists()
    api.requests.clear()
    assert ex.main(UPGRADE) == 0
    assert api.requests == [] and not checkpoint.exists()


def test_crash_before_removing_the_checkpoint_leaves_a_clearly_stale_checkpoint(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path, _ = _upgrade_ready(api, tmp_path, monkeypatch)
    checkpoint = tmp_path / "wikidata_snapshot.upgrade.json"
    real_unlink = Path.unlink

    def killed(self: Path, missing_ok: bool = False) -> None:
        if self == checkpoint:
            raise SystemExit("process killed")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", killed)
    with pytest.raises(SystemExit):
        ex.main(UPGRADE)
    monkeypatch.setattr(Path, "unlink", real_unlink)
    upgraded = snapshot_path.read_bytes()
    api.requests.clear()

    with pytest.raises(ex.SelectionError) as caught:
        ex.main(UPGRADE)
    message = str(caught.value)
    assert "STALE (made for the source of this snapshot" in message
    assert "it checks out against the current candidates" in message
    assert "(SHA-256 verified)" in message and "Nothing was changed" in message
    assert api.requests == [] and snapshot_path.read_bytes() == upgraded
    assert checkpoint.exists()


def test_a_checkpoint_of_another_source_next_to_a_schema4_snapshot_is_named_stale(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _upgrade_ready(api, tmp_path, monkeypatch)
    assert ex.main(UPGRADE) == 0
    checkpoint = tmp_path / "wikidata_snapshot.upgrade.json"
    checkpoint.write_text(json.dumps({"source_sha256": "0" * 64}), encoding="utf-8")

    with pytest.raises(ex.SelectionError, match="STALE \\(NOT made for the source"):
        ex.main(UPGRADE)
    assert checkpoint.exists()


def test_rerun_after_a_successful_upgrade_changes_nothing(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path, _ = _upgrade_ready(api, tmp_path, monkeypatch)
    assert ex.main(UPGRADE) == 0
    upgraded = snapshot_path.read_bytes()
    api.requests.clear()

    with pytest.raises(ex.SelectionError, match="already has schema 4; nothing to do; it checks"):
        ex.main(UPGRADE)
    assert api.requests == [] and snapshot_path.read_bytes() == upgraded


def test_restore_after_a_successful_upgrade_checks_the_backup(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path, source = _upgrade_ready(api, tmp_path, monkeypatch)
    assert ex.main(UPGRADE) == 0
    upgraded = snapshot_path.read_bytes()
    name = f"wikidata_snapshot.v3-{ex.hashlib.sha256(source).hexdigest()[:12]}.json"

    assert ex.main(["restore-snapshot", "--backup", name]) == 0  # SHA from the v4 snapshot
    assert snapshot_path.read_bytes() == source
    kept = (
        tmp_path / f"wikidata_snapshot.replaced-{ex.hashlib.sha256(upgraded).hexdigest()[:12]}.json"
    )
    assert kept.read_bytes() == upgraded
    assert ex.main(["restore-snapshot", "--backup", name, "--backup-sha256",
                    ex.hashlib.sha256(source).hexdigest()]) == 0  # fmt: skip
    assert snapshot_path.read_bytes() == source  # already restored: nothing to do


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("bad-name", "--backup must be a file name"),
        ("path", "--backup must be a file name"),
        ("tampered", "does not match its name"),
        ("wrong-sha", "expected"),
        ("unknown-current", "is not a schema 4 snapshot upgraded from"),
        ("no-sha-known", "no SHA-256 to check the backup against"),
    ],
)
def test_restore_refuses_unverified_backups_and_unknown_files(
    api: FakeWikidata,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    message: str,
) -> None:
    snapshot_path, source = _upgrade_ready(api, tmp_path, monkeypatch)
    assert ex.main(UPGRADE) == 0
    sha = ex.hashlib.sha256(source).hexdigest()
    name = f"wikidata_snapshot.v3-{sha[:12]}.json"
    backup = tmp_path / name
    args = ["restore-snapshot", "--backup", name]
    if case == "bad-name":
        args[2] = "wikidata_snapshot.json"
    elif case == "path":
        args[2] = f"../{name}"
    elif case == "tampered":
        backup.write_bytes(source + b" ")
    elif case == "wrong-sha":
        args += ["--backup-sha256", "0" * 64]
    elif case == "unknown-current":
        snapshot_path.write_text('{"entities": {}, "countries": {}}', encoding="utf-8")
        args += ["--backup-sha256", sha]
    else:
        snapshot_path.write_text('{"entities": {}, "countries": {}}', encoding="utf-8")
        args += ["--replace-sha256", ex.file_sha256(snapshot_path)]
    before_current, before_backup = snapshot_path.read_bytes(), backup.read_bytes()

    with pytest.raises((ex.SelectionError, ex.FetchError), match=message):
        ex.main(args)
    assert snapshot_path.read_bytes() == before_current
    assert backup.read_bytes() == before_backup


def test_restore_replaces_an_unknown_file_only_with_its_explicit_sha(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path, source = _upgrade_ready(api, tmp_path, monkeypatch)
    assert ex.main(UPGRADE) == 0
    sha = ex.hashlib.sha256(source).hexdigest()
    snapshot_path.write_bytes(b"\x00 damaged")
    current_sha = ex.file_sha256(snapshot_path)

    args = ["restore-snapshot", "--backup", f"wikidata_snapshot.v3-{sha[:12]}.json",
            "--backup-sha256", sha]  # fmt: skip
    with pytest.raises(ex.SelectionError, match=f"--replace-sha256 {current_sha}"):
        ex.main(args)
    assert ex.main([*args, "--replace-sha256", current_sha]) == 0
    assert snapshot_path.read_bytes() == source
    assert (tmp_path / f"wikidata_snapshot.replaced-{current_sha[:12]}.json").read_bytes() == (
        b"\x00 damaged"
    )


def test_an_existing_different_backup_is_never_overwritten(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path, source = _upgrade_ready(api, tmp_path, monkeypatch)
    backup = tmp_path / f"wikidata_snapshot.v3-{ex.hashlib.sha256(source).hexdigest()[:12]}.json"
    backup.write_bytes(b"something else")

    with pytest.raises(ex.FetchError, match="never overwritten.*not replaced"):
        ex.main(UPGRADE)
    assert backup.read_bytes() == b"something else"
    assert snapshot_path.read_bytes() == source
    assert (tmp_path / "wikidata_snapshot.upgrade.json").exists()
    run = _read(tmp_path / "fetch_diagnostics.json")["runs"][-1]
    assert run["result"] == "failed_after_requests" and run["snapshot_replaced"] is False


def test_a_failed_backup_write_leaves_everything_for_a_retry_without_requests(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path, source = _upgrade_ready(api, tmp_path, monkeypatch)
    real_link = ex.os.link
    monkeypatch.setattr(ex.os, "link", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(ex.FetchError, match="disk full.*not replaced"):
        ex.main(UPGRADE)
    assert snapshot_path.read_bytes() == source
    assert not list(tmp_path.glob("wikidata_snapshot.v3-*.json"))
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".new")]
    monkeypatch.setattr(ex.os, "link", real_link)
    api.requests.clear()

    assert ex.main(UPGRADE) == 0
    assert api.requests == []


def test_a_snapshot_changed_during_the_upgrade_is_not_replaced(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path, _ = _upgrade_ready(api, tmp_path, monkeypatch)
    real = ex.upgrade_snapshot

    def meanwhile(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = real(*args, **kwargs)
        snapshot_path.write_bytes(snapshot_path.read_bytes() + b"\n")  # someone edited it
        return result

    monkeypatch.setattr(ex, "upgrade_snapshot", meanwhile)
    with pytest.raises(ex.FetchError, match="changed during the upgrade"):
        ex.main(UPGRADE)
    assert _read(snapshot_path)["schema_version"] == 3
    assert (tmp_path / "wikidata_snapshot.upgrade.json").exists()


def test_other_candidates_with_a_partial_upgrade_are_refused_without_requests(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_path, source = _upgrade_ready(api, tmp_path, monkeypatch)
    api.fail["wbgetclaims:Q9004:P3999"] = _timeouts()
    with pytest.raises(ex.FetchError):
        ex.main(UPGRADE)
    candidates_path = tmp_path / "wikidata_candidates.json"
    candidates_path.write_text(candidates_path.read_text(encoding="utf-8") + "\n", "utf-8")
    api.requests.clear()

    with pytest.raises(ex.FetchError, match="another wikidata_candidates.json"):
        ex.main(UPGRADE)
    assert api.requests == [] and snapshot_path.read_bytes() == source


# --- project decision: Q21836433 (Verkehrsflughafen) is an airport class -----------

VERKEHRSFLUGHAFEN = "Q21836433"  # German commercial airport category (subclass of airport)
GREENFIELD = "Q55612991"  # how an airport was built, not what it is: not accepted
AIRBASE = "Q695850"  # military aerodrome: not accepted (would make civil codes ambiguous)
REAL_SNAPSHOT = ex.DATA_DIR / "wikidata_snapshot.json"


def test_real_airport_classes_are_exactly_the_approved_ones() -> None:
    classes = json.loads(ex.SELECTION.read_text(encoding="utf-8"))["airport_classes"]
    assert list(classes) == ["Q1248784", "Q644371", "Q62447", "Q94993988", VERKEHRSFLUGHAFEN]
    assert GREENFIELD not in classes and AIRBASE not in classes
    assert VERKEHRSFLUGHAFEN in ex.load_selection().airport_classes


def _with_real_classes() -> Any:
    data = json.loads(json.dumps(TEST_SELECTION))
    data["airport_classes"] = json.loads(ex.SELECTION.read_text(encoding="utf-8"))[
        "airport_classes"
    ]
    return _parse(data)


@pytest.mark.parametrize(
    ("classes", "confirmed"),
    [([VERKEHRSFLUGHAFEN], True), ([GREENFIELD], False), ([AIRBASE], False)],
)
def test_only_verkehrsflughafen_is_a_new_reason_to_confirm(
    snapshot: dict[str, Any], classes: list[str], confirmed: bool
) -> None:
    snapshot["entities"]["Q9002"]["claims"]["P31"] = classes  # TTA
    _, report = ex.build(_with_real_classes(), snapshot, AS_OF)
    assert ("TTA" in report.confirmed) is confirmed
    if not confirmed:
        assert report.unknown_classes["TTA"] == classes


def test_an_air_base_with_the_same_code_does_not_make_the_airport_ambiguous(
    snapshot: dict[str, Any],
) -> None:
    base = json.loads(json.dumps(snapshot["entities"]["Q9002"]))
    base.update(id="Q9030")
    base["claims"]["P31"] = [AIRBASE]
    snapshot["entities"]["Q9030"] = base
    snapshot["searches"]["TTA"] = ["Q9002", "Q9030"]
    catalog, report = ex.build(_with_real_classes(), snapshot, AS_OF)
    assert next(p for p in catalog["places"] if p["code"] == "TTA")["qid"] == "Q9002"
    assert "TTA" not in report.excluded


@pytest.fixture(scope="module")
def real_build() -> tuple[dict[str, Any], Any]:
    """The real selection and snapshot, built in memory (read only; nothing written)."""
    if not REAL_SNAPSHOT.exists():
        pytest.skip("no real snapshot in data/places")
    snapshot = json.loads(REAL_SNAPSHOT.read_text(encoding="utf-8"))
    if snapshot.get("schema_version") != ex.SNAPSHOT_SCHEMA:
        pytest.skip("the real snapshot is not schema 4")
    return ex.build(ex.load_selection(), snapshot, AS_OF)


def test_real_catalog_gains_ber_cgn_str_and_loses_nothing(
    real_build: tuple[dict[str, Any], Any],
) -> None:
    catalog, report = real_build
    places = {p["code"]: p for p in catalog["places"]}
    assert len(places) == 320
    for code, qid in (("BER", "Q160556"), ("CGN", "Q157741"), ("STR", "Q158732")):
        assert places[code]["qid"] == qid and places[code]["country"] == "DE"
        assert places[code]["kind"] == "airport" and code not in report.unknown_classes
    for code in ("BOD", "CEB", "HNL", "NOU", "PPT", "SGN", "SOF"):  # codes shared with air bases
        assert code in places, code
    assert len({p["qid"] for p in catalog["places"]}) == len(places)  # unique items
    assert places["IST"]["qid"] == "Q3661908" and places["UIO"]["qid"] == "Q1547557"
    closed = {"Q86473", "Q7376063"}
    assert not closed & {p["qid"] for p in catalog["places"]}
    assert places["BSL"]["swiss_departure"] == "main" and places["BSL"]["swiss_offered"]
    assert sorted(report.excluded) == ["BJS", "JKT", "NYC", "OSA", "RIO", "ROM", "SEL", "STO"]


# --- manual names and search aliases (data/places/manual_names.json) ------------------------

REAL_MANUAL = REPO / "data" / "places" / "manual_names.json"
REAL_PLACES = REPO / "data" / "places" / "places.json"
REAL_REPORT = REPO / "data" / "places" / "extract_report.md"
# Project-approved: exactly these 22 names for 20 places and two search aliases;
# later three French search aliases were added (CAI, CPT, LED).
APPROVED_NAMES = {
    "CAG": {"ru": "Аэропорт Кальяри-Эльмас"},
    "CEB": {"ru": "Международный аэропорт Мактан-Себу"},
    "CLJ": {"ru": "Международный аэропорт Клуж-Напока"},
    "COR": {"ru": "Международный аэропорт Кордова (Аргентина)"},
    "CTG": {"ru": "Международный аэропорт Картахены имени Рафаэля Нуньеса"},
    "CUZ": {"it": "Aeroporto di Cusco-Alejandro Velasco Astete"},
    "DJE": {"ru": "Международный аэропорт Джерба-Зарзис"},
    "GEO": {"it": "Aeroporto Internazionale Cheddi Jagan"},
    "GPS": {"de": "Flughafen Seymour (Baltra)", "ru": "Аэропорт Балтра (Сеймур)"},
    "IGR": {"ru": "Международный аэропорт Пуэрто-Игуасу"},
    "ISB": {"it": "Aeroporto Internazionale di Islamabad"},
    "JMK": {"ru": "Аэропорт Миконос"},
    "NBE": {"ru": "Международный аэропорт Энфида-Хаммамет"},
    "PBM": {"ru": "Международный аэропорт Парамарибо имени Йохана Адольфа Пенгела"},
    "TBU": {"it": "Aeroporto Internazionale di Fuaʻamotu"},
    "USM": {"it": "Aeroporto di Ko Samui"},
    "VFA": {"ru": "Аэропорт Виктория-Фолс"},
    "YTZ": {"ru": "Аэропорт Торонто-Сити имени Билли Бишопа"},
    "ZNZ": {
        "it": "Aeroporto Internazionale Abeid Amani Karume",
        "ru": "Международный аэропорт Занзибара имени Абейда Амани Каруме",
    },
    "ZQN": {"it": "Aeroporto di Queenstown"},
}
APPROVED_ALIASES = {
    "CAI": {"fr": ("Le Caire",)},
    "CPT": {"fr": ("Le Cap",)},
    "CTG": {"ru": ("Картахена",)},
    "LED": {"fr": ("Saint-Pétersbourg",)},
    "ZNZ": {"ru": ("Занзибар",)},
}
# SHA-256 of the canonical content of the approved manual file (recorded in places.json).
APPROVED_MANUAL_SHA256 = "e35c39334b7282cf7a43a29aa32eff190512708f5a42137e8d9117aab090109d"


def _manual(**changes: Any) -> dict[str, Any]:
    data = json.loads(json.dumps(TEST_MANUAL))
    data.update(changes)
    return data


def test_manual_name_fills_a_missing_language_and_is_reported(
    snapshot: dict[str, Any], selection: Any
) -> None:
    plain, _ = _build(selection, json.loads(json.dumps(snapshot)))
    catalog, report = ex.build(selection, snapshot, AS_OF, ex.parse_manual(TEST_MANUAL))
    places = {p["code"]: p for p in catalog["places"]}
    before = {p["code"]: p for p in plain["places"]}

    assert places["TTA"]["names"]["ru"] == "Тестовый аэропорт А"
    assert places["TTA"]["manual_names"] == ["ru"]
    assert report.missing_labels == {"country FR": ["ru"]}  # TTA is filled
    assert "TTA" not in report.mul_only
    assert places["TTB"]["aliases"]["ru"] == [*before["TTB"]["aliases"].get("ru", []), "Бэ-город"]
    assert places["TTB"]["manual_aliases"] == ["ru"]
    for code in places.keys() - {"TTA", "TTB"}:  # nothing else changes
        assert places[code] == before[code], code
    assert catalog["source"]["manual"] == {
        "file": "data/places/manual_names.json",
        "approved_by": "project",
        "approved_at": "2026-12-05",
        "content_sha256": ex.parse_manual(TEST_MANUAL).content_sha256(),
        "note": "manually approved names and search aliases of the project; not Wikidata",
    }
    text = ex.render_report(report, snapshot)
    assert "## Manual names and search aliases" in text
    assert "- TTA ru: Тестовый аэропорт А" in text
    assert "- TTB ru search alias: Бэ-город" in text
    assert "- TTA: ru" not in text  # no longer listed as missing


def test_build_without_manual_texts_has_no_manual_fields(
    snapshot: dict[str, Any], selection: Any
) -> None:
    catalog, report = _build(selection, snapshot)
    assert "manual" not in catalog["source"]
    assert not any("manual_names" in p or "manual_aliases" in p for p in catalog["places"])
    assert "## Manual names" not in ex.render_report(report, snapshot)


def test_manual_name_never_replaces_a_wikidata_label(
    snapshot: dict[str, Any], selection: Any
) -> None:
    manual = ex.parse_manual(_manual(names={"TTA": {"fr": "Autre nom"}}))
    with pytest.raises(ex.SelectionError, match=r"TTA\.fr .*would replace the Wikidata label"):
        ex.build(selection, snapshot, AS_OF, manual)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"names": {"AMB": {"ru": "Неизвестный"}}}, "manual name for AMB: the place is not in"),
        ({"search_aliases": {"ZZZ": {"ru": ["Зет"]}}}, "search alias for ZZZ: the place is not"),
    ],
)
def test_manual_texts_for_a_place_outside_the_catalog_are_refused(
    snapshot: dict[str, Any], selection: Any, changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(ex.SelectionError, match=message):
        ex.build(selection, snapshot, AS_OF, ex.parse_manual(_manual(**changes)))


def test_search_alias_equal_to_a_name_is_refused_with_the_search_normalization(
    snapshot: dict[str, Any], selection: Any
) -> None:
    plain, _ = _build(selection, json.loads(json.dumps(snapshot)))
    names = {p["code"]: p["names"] for p in plain["places"]}
    # The same text in other case and with other punctuation: equal after normalization.
    own = f"  {names['TTB']['en'].upper()}!".strip()
    other = names["TTA"]["en"].replace(" ", " - ")
    for alias, message in ((own, "duplicates a name or alias of TTB"), (other, "of TTA")):
        manual = ex.parse_manual(_manual(search_aliases={"TTB": {"ru": [alias]}}))
        with pytest.raises(ex.SelectionError, match=message):
            ex.build(selection, json.loads(json.dumps(snapshot)), AS_OF, manual)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"schema_version": 2}, "schema_version must be 1"),
        ({"schema_version": "1"}, "schema_version must be 1"),
        ({"schema_version": True}, "schema_version must be 1"),
        ({"kind": "selection"}, "kind must be"),
        ({"extra": 1}, "unexpected keys \\['extra'\\]"),
        ({"approved_at": "05.12.2026"}, "approved_at must be a date"),
        ({"approved_at": "2026-02-30"}, "approved_at must be a date"),
        ({"approved_by": ""}, "approved_by must be a non-empty string"),
        ({"names": {"tta": {"ru": "x"}}}, "invalid IATA code"),
        ({"names": {"TTA": {"es": "x"}}}, "unsupported language"),
        ({"names": {"TTA": {}}}, "non-empty object of languages"),
        ({"names": {"TTA": {"ru": ""}}}, "non-empty string"),
        ({"names": {"TTA": {"ru": 5}}}, "non-empty string"),
        ({"names": {"TTA": {"ru": " Тест"}}}, "spaces at the start or the end"),
        ({"names": {"TTA": {"ru": "Тест "}}}, "spaces at the start or the end"),
        ({"names": {"TTA": {"ru": "Café"}}}, "not in Unicode NFC form"),
        ({"names": {"TTA": {"ru": "Тест​А"}}}, "control or format characters"),
        ({"names": {"TTA": {"ru": "Тест\nА"}}}, "control or format characters"),
        ({"names": {"TTA": {"ru": "!!!"}}}, "no letters or digits"),
        ({"search_aliases": {"TTB": {"ru": []}}}, "non-empty list of strings"),
        ({"search_aliases": {"TTB": {"ru": "Бэ"}}}, "non-empty list of strings"),
        ({"search_aliases": {"TTB": {"ru": ["Бэ-город", "бэ город"]}}}, "duplicates 'Бэ-город'"),
        (
            {"search_aliases": {"TTB": {"ru": ["Бэ-город"], "fr": ["Gare B", "Бэ город"]}}},
            "duplicates 'Бэ-город' after normalization",  # across languages of one place
        ),
        ({"names": {}, "search_aliases": {}}, "neither names nor search aliases"),
    ],
)
def test_manual_file_is_validated_strictly(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ex.SelectionError, match=message):
        ex.parse_manual(_manual(**changes))


def test_manual_file_must_be_an_object_with_every_key() -> None:
    with pytest.raises(ex.SelectionError, match="must be a JSON object"):
        ex.parse_manual([])
    data = _manual()
    data.pop("note")
    with pytest.raises(ex.SelectionError, match="missing keys \\['note'\\]"):
        ex.parse_manual(data)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"names": {}, "names": {}}', "duplicate key 'names'"),
        ("{not json", "is not valid JSON"),
    ],
)
def test_load_manual_refuses_duplicate_keys_and_bad_json(
    tmp_path: Path, text: str, message: str
) -> None:
    path = tmp_path / "manual_names.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ex.SelectionError, match=message):
        ex.load_manual(path)
    with pytest.raises(ex.SelectionError, match="not found"):
        ex.load_manual(tmp_path / "absent.json")


def test_manual_build_does_not_depend_on_key_order_or_formatting(
    snapshot: dict[str, Any], selection: Any, tmp_path: Path
) -> None:
    first = tmp_path / "a.json"
    first.write_text(ex.dump_json(TEST_MANUAL), encoding="utf-8")
    reordered = dict(reversed(list(TEST_MANUAL.items())))
    second = tmp_path / "b.json"
    second.write_text(json.dumps(reordered, ensure_ascii=True, indent=7), encoding="utf-8")
    manual_a, manual_b = ex.load_manual(first), ex.load_manual(second)

    assert manual_a.content_sha256() == manual_b.content_sha256()
    built_a = ex.build(selection, json.loads(json.dumps(snapshot)), AS_OF, manual_a)
    built_b = ex.build(selection, json.loads(json.dumps(snapshot)), AS_OF, manual_b)
    assert ex.dump_json(built_a[0]) == ex.dump_json(built_b[0])
    assert ex.render_report(built_a[1], snapshot) == ex.render_report(built_b[1], snapshot)


@pytest.mark.parametrize(
    "manual_text",
    [
        None,  # the manual file is missing
        "{broken",
        json.dumps(_manual(names={"TTA": {"fr": "Autre nom"}}), ensure_ascii=False),
        json.dumps(_manual(search_aliases={"TTB": {"ru": [" Бэ"]}}), ensure_ascii=False),
    ],
)
def test_build_command_refuses_a_bad_manual_file_and_keeps_both_outputs(
    api: FakeWikidata,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manual_text: str | None,
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    report = tmp_path / "extract_report.md"
    report.write_text("old report\n", encoding="utf-8")
    manual = tmp_path / "manual_names.json"
    if manual_text is not None:
        manual.write_text(manual_text, encoding="utf-8")
    monkeypatch.setattr(ex, "MANUAL_NAMES", manual)

    with pytest.raises(ex.SelectionError, match="manual_names.json"):
        ex.main(BUILD)
    assert places.read_text(encoding="utf-8") == OLD_PLACES
    assert report.read_text(encoding="utf-8") == "old report\n"
    assert _no_build_temporaries(tmp_path)


def test_build_command_applies_the_manual_file(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    assert ex.main(BUILD) == 0
    first = places.read_bytes()
    built = {p["code"]: p for p in json.loads(first)["places"]}
    assert built["TTA"]["names"]["ru"] == "Тестовый аэропорт А"
    assert "Бэ-город" in built["TTB"]["aliases"]["ru"]
    assert ex.main(BUILD) == 0
    assert places.read_bytes() == first  # same inputs and as-of date, same bytes


@pytest.mark.parametrize(
    ("project_aliases", "message"),
    [
        # Another place already owns the alias outside the catalog: ambiguous search.
        ({"TTA": ("Бэ-город",)}, "conflicts with the project-approved search alias of TTA"),
        ({"TTA": ("  БЭ   ГОРОД ",)}, "conflicts with the project-approved search alias of TTA"),
        # The same place already has it outside the catalog: a redundant copy.
        ({"TTB": ("бэ-город",)}, "duplicates the project-approved search alias of TTB"),
    ],
)
def test_manual_alias_colliding_with_a_project_alias_is_refused(
    snapshot: dict[str, Any],
    selection: Any,
    project_aliases: dict[str, tuple[str, ...]],
    message: str,
) -> None:
    manual = ex.parse_manual(TEST_MANUAL)  # TTB/ru: "Бэ-город"
    with pytest.raises(ex.SelectionError, match=message):
        ex.build(selection, snapshot, AS_OF, manual, project_aliases)


def test_manual_alias_without_project_alias_conflict_builds_unchanged(
    snapshot: dict[str, Any], selection: Any
) -> None:
    manual = ex.parse_manual(TEST_MANUAL)
    plain = ex.build(selection, json.loads(json.dumps(snapshot)), AS_OF, manual)
    project_aliases = {"TTA": ("Совсем другое",), "GVA": ("Женева",)}
    checked = ex.build(selection, json.loads(json.dumps(snapshot)), AS_OF, manual, project_aliases)

    assert ex.dump_json(checked[0]) == ex.dump_json(plain[0])  # owner aliases never written
    assert ex.render_report(checked[1], snapshot) == ex.render_report(plain[1], snapshot)
    assert "Женева" not in ex.dump_json(checked[0])


def test_project_search_aliases_are_read_from_places_service_unchanged() -> None:
    from app.modules.places.service import PROJECT_SEARCH_ALIASES

    aliases = ex.load_project_search_aliases()
    assert aliases is PROJECT_SEARCH_ALIASES  # the single source, not a copy
    assert dict(aliases) == {"GVA": ("Женева",)}


def test_build_command_refuses_a_project_alias_conflict_and_keeps_both_outputs(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    report = tmp_path / "extract_report.md"
    report.write_text("old report\n", encoding="utf-8")
    monkeypatch.setattr(ex, "load_project_search_aliases", lambda: {"TTA": ("Бэ-город",)})

    with pytest.raises(ex.SelectionError, match="PROJECT_SEARCH_ALIASES"):
        ex.main(BUILD)
    assert places.read_text(encoding="utf-8") == OLD_PLACES
    assert report.read_text(encoding="utf-8") == "old report\n"
    assert _no_build_temporaries(tmp_path)


def test_build_command_checks_against_the_real_project_aliases(
    api: FakeWikidata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = _build_ready(api, tmp_path, monkeypatch)
    calls: list[object] = []
    real = ex.load_project_search_aliases

    def recording() -> Any:
        calls.append(None)
        return real()

    monkeypatch.setattr(ex, "load_project_search_aliases", recording)
    assert ex.main(BUILD) == 0
    assert calls == [None]
    assert "Женева" not in places.read_text(encoding="utf-8")


def test_normalize_text_is_the_search_normalization_of_places_service() -> None:
    from app.modules.places.search_text import normalize

    catalog = json.loads(REAL_PLACES.read_text(encoding="utf-8"))
    texts = [
        text
        for place in catalog["places"]
        for text in (*place["names"].values(), *(a for v in place["aliases"].values() for a in v))
    ]
    texts += ["Ёлка", "Йошкар-Ола", "Genève_Aéroport", "  Á--b  ", "Fuaʻamotu", "ß", "ǅ"]
    assert len(texts) > 1000
    for text in texts:
        assert ex.normalize_text(text) == normalize(text), text


def test_real_manual_file_is_exactly_the_approved_list() -> None:
    manual = ex.load_manual(REAL_MANUAL)
    names = {code: dict(langs) for code, langs in manual.names.items()}
    aliases = {code: dict(langs) for code, langs in manual.aliases.items()}
    assert names == APPROVED_NAMES
    assert sum(len(langs) for langs in names.values()) == 22 and len(names) == 20
    assert aliases == APPROVED_ALIASES
    assert sum(len(items) for langs in aliases.values() for items in langs.values()) == 5
    assert (manual.approved_by, manual.approved_at) == ("project", "2026-12-07")
    assert manual.content_sha256() == APPROVED_MANUAL_SHA256


def test_real_build_with_manual_texts_is_the_committed_catalog_and_report() -> None:
    if not REAL_SNAPSHOT.exists():
        pytest.skip("no real snapshot in data/places")
    snapshot = json.loads(REAL_SNAPSHOT.read_text(encoding="utf-8"))
    catalog, report = ex.build(
        ex.load_selection(),
        snapshot,
        AS_OF,
        ex.load_manual(REAL_MANUAL),
        ex.load_project_search_aliases(),  # the real "Женева" -> GVA: no conflict
    )

    assert ex.dump_json(catalog) == REAL_PLACES.read_text(encoding="utf-8")
    assert ex.render_report(report, snapshot) == REAL_REPORT.read_text(encoding="utf-8")
    assert report.missing_labels == {}
    places = {p["code"]: p for p in catalog["places"]}
    assert len(places) == 320
    assert all(set(p["names"]) == set(ex.LANGUAGES) for p in places.values())
    for code, langs in APPROVED_NAMES.items():
        assert places[code]["manual_names"] == list(langs), code
        for lang, name in langs.items():
            assert places[code]["names"][lang] == name
    assert {p["code"] for p in places.values() if "manual_names" in p} == set(APPROVED_NAMES)
    assert {p["code"] for p in places.values() if "manual_aliases" in p} == {
        "CAI",
        "CPT",
        "CTG",
        "LED",
        "ZNZ",
    }
    assert places["CTG"]["aliases"]["ru"] == ["Картахена"]
    assert places["ZNZ"]["aliases"]["ru"] == ["Занзибар"]
    # The French aliases are appended after the Wikidata aliases, which stay as they were.
    for code, alias in (("CAI", "Le Caire"), ("CPT", "Le Cap"), ("LED", "Saint-Pétersbourg")):
        assert places[code]["manual_aliases"] == ["fr"], code
        assert places[code]["aliases"]["fr"][-1] == alias, code
        assert places[code]["aliases"]["fr"].count(alias) == 1, code
    assert catalog["as_of"] == "2026-11-30"
    assert catalog["source"]["manual"]["approved_at"] == "2026-12-07"
    assert catalog["source"]["manual"]["content_sha256"] == APPROVED_MANUAL_SHA256
