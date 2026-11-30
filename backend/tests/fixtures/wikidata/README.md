# Synthetic Wikidata fixtures

**Fictional** items in Wikidata's formats (QIDs Q9001–Q9101; codes SSA, TTA, TTB, TTC, CLO, AMB, WCT, NOP, CLS, and a EuroAirport-like item carrying BSL, MLH and EAP). They test `scripts/places/extract.py` offline only; they are not real Wikidata data and never reach `data/places/`.

- `search_<CODE>.json`: answers of `action=query&list=search`.
- `entity_<QID>.json`: whole items (`Special:EntityData` format), places and two countries (Q9100, Q9101). The tests' mock API serves `prop=info`, `wbgetentities` and `wbgetclaims` answers from them.
- `claims_<QID>_P297.json`: `wbgetclaims` answers for countries.
- `sample_*.json`: literal examples of the `prop=info` and `wbgetentities` formats for the parser tests.
