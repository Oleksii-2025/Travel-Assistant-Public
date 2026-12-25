"""Most airports are not named after their city ("Schiphol", "Adolfo Suárez
Madrid-Barajas"), so the catalog alone cannot find them by the city's name. ``places.json``
is not changed. Manual runs only, from the repository root (the app and the tests never use
the network): python scripts/places/city_names.py --confirm-network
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
EXTRA_CITIES = {"TPE": ["Q1867"]}


def served_cities() -> dict[str, list[str]]:
    """Airport code -> the Wikidata items of the cities it serves (P931)."""
    places = json.loads(PLACES.read_text(encoding="utf-8"))["places"]
    entities = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["entities"]
    served = {
        place["code"]: sorted(entities[place["qid"]]["claims"]["P931"])
        for place in places
        if place["kind"] == "airport"
    }
    return {code: qids or EXTRA_CITIES[code] for code, qids in served.items()}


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
                    "props": "labels|aliases|info",
                    "languages": "|".join((*LANGUAGES, "mul")),
                },
            )
            answer.raise_for_status()
            data = answer.json()
            if "error" in data:
                sys.exit(f"Wikidata: {data['error'].get('code')}")
            for qid in batch:
                cities[qid] = _city(data["entities"][qid])
            time.sleep(1)
    return cities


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
        "revision": entity["lastrevid"],
    }


def main() -> None:
    if sys.argv[1:] != ["--confirm-network"]:
        sys.exit(__doc__)
    airports = served_cities()
    cities = fetch(sorted({q for items in airports.values() for q in items}))
    result = {
        "schema_version": 1,
        "source": "Wikidata (CC0 1.0): labels and aliases of the cities in P931",
        "retrieved_at": datetime.now(UTC).date().isoformat(),
        "airports": airports,
        "cities": cities,
    }
    text = json.dumps(result, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    OUTPUT.write_text(text, encoding="utf-8", newline="\n")
    print(f"{len(airports)} airports, {len(cities)} cities, {len(text.encode())} bytes")


if __name__ == "__main__":
    main()
