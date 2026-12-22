"""Approved alternative route codes (``flights/route_codes.py``).

The table holds only ``BSL`` ← ``EAP`` (one physical airport, project decision) and is read
only by the normalization: the request, the router, the places catalog, the cache key and
the search links keep the chosen code. No network.
"""

from __future__ import annotations

import ast
import json
from datetime import date
from pathlib import Path

import pytest

from app.modules.flights import route_codes
from app.modules.flights.route_codes import ROUTE_CODE_ALIASES, is_alias
from app.modules.flights.search_url import SearchRequest, search_params

APP_DIR = Path(__file__).resolve().parents[1] / "app"
PLACES = Path(__file__).resolve().parents[2] / "data" / "places" / "places.json"
MODULE = "app.modules.flights.route_codes"


def test_the_table_holds_only_the_approved_bsl_eap_pair() -> None:
    assert dict(ROUTE_CODE_ALIASES) == {"BSL": frozenset({"EAP"})}


def test_the_table_cannot_be_changed_at_run_time() -> None:
    with pytest.raises(TypeError):
        ROUTE_CODE_ALIASES["FCO"] = frozenset({"ROM"})  # type: ignore[index]
    with pytest.raises(AttributeError):
        ROUTE_CODE_ALIASES["BSL"].add("MLH")  # type: ignore[attr-defined]


def test_the_table_holds_no_city_code_and_no_unapproved_code() -> None:
    catalog = json.loads(PLACES.read_text(encoding="utf-8"))
    places = {place["code"]: place for place in catalog["places"]}
    cities = {code for code, place in places.items() if place["kind"] == "city"}
    for requested, accepted in ROUTE_CODE_ALIASES.items():
        assert places[requested]["kind"] == "airport"
        assert places[requested]["qid"] == "Q156971"  # EuroAirport Basel-Mulhouse-Freiburg
        assert requested not in accepted
        assert not (accepted | {requested}) & cities
        # An accepted code is never a place of its own in the catalog.
        assert not accepted & set(places)
    every = set(ROUTE_CODE_ALIASES) | {c for codes in ROUTE_CODE_ALIASES.values() for c in codes}
    for code in ("MLH", "ROM", "CIA", "FCO", "PAR", "CDG", "ORY", "MIL", "LON"):
        assert code not in every


@pytest.mark.parametrize(
    ("requested", "received", "expected"),
    [
        ("BSL", "EAP", True),
        ("BSL", "BSL", False),  # the code itself is an exact match, not an alternative
        ("BSL", "MLH", False),
        ("EAP", "BSL", False),  # directed
        ("FCO", "ROM", False),
        ("FCO", "CIA", False),
        ("PAR", "CDG", False),
        ("BSL", "eap", False),
        ("BSL", " EAP", False),
        ("BSL", "EAP ", False),
        ("BSL", "", False),
        ("BSL", None, False),
        ("BSL", 1, False),
    ],
)
def test_is_alias(requested: str, received: object, expected: bool) -> None:
    assert is_alias(requested, received) is expected


def _importers() -> set[str]:
    found = set()
    for path in APP_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
            if any(name == MODULE for name in names):
                found.add(path.relative_to(APP_DIR.parent).as_posix())
    return found


def test_only_the_normalization_reads_the_table() -> None:
    assert _importers() == {
        "app/modules/flights/normalize.py",
        "app/modules/flights/graphql_normalize.py",  # The same route rule
    }
    source = Path(route_codes.__file__).read_text(encoding="utf-8")
    assert "import app" not in source and "from app" not in source  # no dependency


def test_a_search_link_keeps_the_chosen_bsl() -> None:
    request = SearchRequest(origin="BSL", destination="VIE", depart=date(2027, 1, 14))
    params = search_params(request, today=date(2026, 12, 19))
    assert params.startswith("BSL") and "EAP" not in params
