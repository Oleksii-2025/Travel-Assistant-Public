"""The cities served by the catalog's airports: names for search and for the city list.

Most airports are not named after their city ("Schiphol", "Adolfo Suárez Madrid-Barajas"),
so the catalog alone cannot find them by the city's name. The Wikidata snapshot of
``extract.py`` already records the cities each airport serves (P931); this script fetches
the labels, aliases and country of those cities (Wikidata, CC0 1.0) and writes
``backend/app/modules/places/city_names.json``. ``places.json`` is not changed.

Manual runs only, from the repository root (the app and the tests never use the network):

    python scripts/places/city_names.py --confirm-network
"""

from __future__ import annotations

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
PLACES = ROOT / "data" / "places" / "places.json"
SNAPSHOT = ROOT / "data" / "places" / "wikidata_snapshot.json"
OUTPUT = ROOT / "backend" / "app" / "modules" / "places" / "city_names.json"
API = "https://www.wikidata.org/w/api.php"
USER_AGENT = "travel-places-names/1.0 (manual reference-data build)"
LANGUAGES = ("de", "en", "fr", "it", "ru")
BATCH = 50
# Cities missing in P931 (it is empty or names only a region or a country): Taipei,
# Manila, Chennai, San Salvador.
EXTRA_CITIES = {"TPE": ["Q1867"], "MNL": ["Q1461"], "MAA": ["Q1352"], "SAL": ["Q3110"]}
# Items of P931 that are no cities: countries, provinces, metropolitan areas, islands with
# a town of their own in P931, and a few mistakes. Checked by hand. Their
# names find the airport but are never offered as a city.
NOT_CITIES = frozenset(
    """
    Q1015978 Q1024624 Q1050826 Q1061069 Q1075343 Q108143 Q110440 Q111989 Q1149484 Q11705539
    Q11777995 Q120641 Q1208 Q1210 Q121378 Q13580 Q16551 Q1754965 Q179295 Q188938 Q19903474
    Q200772 Q20618929 Q213205 Q21487155 Q216065 Q23099 Q233 Q233588 Q2367175 Q240 Q244
    Q2624848 Q26224651 Q26253 Q271529 Q2860219 Q2915506 Q30918979 Q3125978 Q3306139 Q3502890
    Q398 Q40846 Q4442915 Q47005 Q4852987 Q489821 Q56295224 Q56611904 Q580487 Q59133 Q656150
    Q668850 Q683705 Q707278 Q7296 Q732001 Q733 Q7473516 Q75653 Q792 Q806484 Q817 Q833754
    Q846 Q848613 Q8828 Q955990
    """.split()
)


def served_cities() -> dict[str, list[str]]:
    """Airport code -> the Wikidata items of the cities it serves (P931)."""
    places = json.loads(PLACES.read_text(encoding="utf-8"))["places"]
    entities = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["entities"]
    served = {
        place["code"]: sorted(entities[place["qid"]]["claims"]["P931"])
        for place in places
        if place["kind"] == "airport"
    }
    return {code: sorted({*qids, *EXTRA_CITIES.get(code, ())}) for code, qids in served.items()}


def fetch(qids: list[str]) -> dict[str, dict[str, object]]:
    cities: dict[str, dict[str, object]] = {}
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=30) as client:
        for start in range(0, len(qids), BATCH):
            batch = qids[start : start + BATCH]
            answer = client.get(
                API,
                params={
                    "action": "wbgetentities",
                    "format": "json",
                    "formatversion": "2",
                    "maxlag": "5",
                    "ids": "|".join(batch),
                    "props": "labels|aliases|info|claims",
                    "languages": "|".join((*LANGUAGES, "mul")),
                },
            )
            answer.raise_for_status()
            data = answer.json()
            if "error" in data:
                sys.exit(f"Wikidata: {data['error'].get('code')}")
            for qid in batch:
                cities[qid] = _city(data["entities"][qid])
            time.sleep(3)  # Wikidata answers 429 to faster runs
    return cities


def _countries(entity: dict) -> list[str]:
    """The items of the current countries (P17), preferred statements first."""
    claims = [
        claim
        for claim in entity.get("claims", {}).get("P17", [])
        if claim["rank"] != "deprecated"
        and "datavalue" in claim["mainsnak"]
        and "P582" not in claim.get("qualifiers", {})
    ]
    preferred = [claim for claim in claims if claim["rank"] == "preferred"] or claims
    return [claim["mainsnak"]["datavalue"]["value"]["id"] for claim in preferred]


def _city(entity: dict) -> dict[str, object]:
    labels = entity.get("labels", {})
    names = {lang: labels[lang]["value"] for lang in LANGUAGES if lang in labels}
    if "mul" in labels:  # one default label for the languages written in Latin letters
        for lang in ("de", "en", "fr", "it"):
            names.setdefault(lang, labels["mul"]["value"])
    aliases = {
        lang: sorted({a["value"] for a in entity["aliases"][lang]})
        for lang in LANGUAGES
        if entity.get("aliases", {}).get(lang)
    }
    return {
        "names": dict(sorted(names.items())),
        "aliases": aliases,
        "countries": _countries(entity),
        "revision": entity["lastrevid"],
    }


def set_countries(airports: dict[str, list[str]], cities: dict[str, dict[str, object]]) -> None:
    """Replace the items of the countries by one ISO code: the airport's own country when
    the city is there, else the city's (Basel is in CH, its airport BSL in FR)."""
    known = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["countries"]
    places = json.loads(PLACES.read_text(encoding="utf-8"))["places"]
    country_of = {place["code"]: place["country"] for place in places}
    for qid, city in cities.items():
        own = [known[item]["iso2"] for item in city.pop("countries") if item in known]
        there = [country_of[code] for code, qids in airports.items() if qid in qids]
        city["country"] = there[0] if not own or there[0] in own else own[0]


def main() -> None:
    if sys.argv[1:] != ["--confirm-network"]:
        sys.exit(__doc__)
    airports = served_cities()
    cities = fetch(sorted({q for items in airports.values() for q in items}))
    set_countries(airports, cities)
    places = json.loads(PLACES.read_text(encoding="utf-8"))["places"]
    catalog_cities = {place["qid"] for place in places if place["kind"] == "city"}
    result = {
        "schema_version": 2,
        "source": "Wikidata (CC0 1.0): labels, aliases and countries of the cities in P931",
        "unlisted": sorted(cities.keys() & (NOT_CITIES | catalog_cities)),
        "retrieved_at": datetime.now(UTC).date().isoformat(),
        "airports": airports,
        "cities": cities,
    }
    text = json.dumps(result, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    OUTPUT.write_text(text, encoding="utf-8", newline="\n")
    print(f"{len(airports)} airports, {len(cities)} cities, {len(text.encode())} bytes")


if __name__ == "__main__":
    main()
