"""Build the places reference catalog from Wikidata.

Run by hand only — never by the bot or the tests. Network access happens in two
separately approved phases; everything else is offline.

``plan``              offline: validates ``data/places/selection.json`` and prints the
                      phase 1 requests.
``fetch-candidates``  phase 1, network (``--confirm-network``): a search per selected
                      IATA code (``haswbstatement:P238=<code>``, every result page via
                      ``continue``; an incomplete result stops the run) and the page size of every
                      candidate item (``prop=info``, up to 50 per request). Writes
                      ``data/places/wikidata_candidates.json`` and prints the exact QIDs,
                      sizes and the phase 2 plan.
``plan-details``      offline: prints the phase 2 plan from the candidates file again.
``fetch-details``     phase 2, network (``--confirm-network``), only from the candidates
                      file: labels and aliases in fr/de/it/en/ru (+ ``mul`` as a hint) with
                      ``wbgetentities`` (no language fallback); the needed claims with
                      ``wbgetentities&props=claims`` in batches for normal-size items, or
                      ``wbgetclaims`` per property for large items; the ISO 3166-1 code
                      (P297, with its qualifiers) of each country and of each P8327
                      target. Writes the trimmed, deterministic snapshot (schema 4)
                      ``data/places/wikidata_snapshot.json``.
``plan-upgrade``      offline: the requests ``upgrade-snapshot`` would make.
``upgrade-snapshot``  network (``--confirm-network``): a verified schema 3 snapshot ->
                      schema 4 with targeted ``wbgetclaims`` only (P297 of countries
                      without a current code and of their P8327 targets; P576/P3999 of
                      items that had a value). Resumable checkpoint; the source is kept
                      as ``wikidata_snapshot.v3-<sha12>.json`` and replaced only by a
                      verified schema 4 snapshot; a schema 4 snapshot next to a left-over
                      checkpoint is reported as stale, never upgraded again.
``restore-snapshot``  offline: puts a SHA-256-verified schema 3 backup back; replaces only
                      a snapshot upgraded from it (or one named by ``--replace-sha256``),
                      which is kept as ``wikidata_snapshot.replaced-<sha12>.json``.
``build``             offline: snapshot + selection + ``data/places/manual_names.json`` ->
                      ``data/places/places.json`` and ``data/places/extract_report.md``,
                      written as a verified pair (two separate replacements, not atomic
                      across both files; see ``write_build_outputs``). ``--as-of
                      YYYY-MM-DD`` (default: today, UTC) is the date closures are judged
                      on; it is recorded in places.json (same inputs and as-of date, same
                      output).

What is confirmed (anything else is reported and left out):

* airport — candidates that carry the code in a non-deprecated P238 statement and
  have an accepted airport class (P31); those confirmed closed on the as-of date
  (P576/P3999: Gregorian, precision year or finer, the period's last day on or before
  the date; deprecated statements ignored, preferred over normal) leave first; then
  exactly one must remain. Future, unknown ("somevalue"), too coarse, non-Gregorian or
  contradictory dates never exclude (reported). Its current country (P17, truthy) has
  the expected ISO code (P297): the single current P297, or else only through explicit
  P8327 on deprecated P297 statements (one target, whose single current code equals
  the deprecated value); never through P17/P361 of the country.
  Several IATA codes on one item are normal (EuroAirport: BSL, MLH, EAP): a preferred
  rank on one code does not invalidate the others; only deprecated codes do not count.
* city — exactly one non-airport candidate with the code and the expected country, and
  at least one listed airport confirmed and linked to it (airport P931 = the city).
* names — labels in fr/de/it/en/ru only. A missing label stays missing (no English or
  "mul" label is put in its place); the report lists it for manual work.
* manual texts — ``data/places/manual_names.json`` (project-approved, not Wikidata): a
  manual name only fills a language that has no Wikidata label (a conflict stops the
  build); search aliases are appended after the Wikidata aliases. Both are recorded per
  place (``manual_names`` / ``manual_aliases``: the languages) and listed in the report.

Data: Wikidata structured data, CC0 1.0 (https://www.wikidata.org/wiki/Wikidata:Licensing).
Stdlib + httpx only (httpx is already a backend dependency); ``build`` also reads
``PROJECT_SEARCH_ALIASES`` from the backend package (``backend/app``), its single
source, to check the manual search aliases against it.
"""

from __future__ import annotations

import argparse
import calendar
import email.utils
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data" / "places"
SELECTION = DATA_DIR / "selection.json"
CANDIDATES = DATA_DIR / "wikidata_candidates.json"
# Phase 1 progress (always incomplete; never read as candidates). Removed once complete.
CHECKPOINT = DATA_DIR / "wikidata_candidates.checkpoint.json"
SNAPSHOT = DATA_DIR / "wikidata_snapshot.json"
# Phase 2 progress (always incomplete; never read as a snapshot). Removed once complete.
DETAILS_CHECKPOINT = DATA_DIR / "wikidata_snapshot.checkpoint.json"
# Progress of upgrade-snapshot (schema 3 -> 4); removed after a verified upgrade.
UPGRADE_CHECKPOINT = DATA_DIR / "wikidata_snapshot.upgrade.checkpoint.json"
PLACES = DATA_DIR / "places.json"
REPORT = DATA_DIR / "extract_report.md"
# Project-approved manual names and search aliases (input of build; not Wikidata).
MANUAL_NAMES = DATA_DIR / "manual_names.json"
DIAGNOSTICS = DATA_DIR / "fetch_diagnostics.json"  # only when 429/503/maxlag or an error

LANGUAGES = ("fr", "de", "it", "en", "ru")
HINT_LANGUAGE = "mul"  # Wikidata's default-for-all-languages label: a hint, never a name
# Schema versions, per kind of file (checked against the file's own kind):
CANDIDATES_SCHEMA = 3  # wikidata_candidates.json and the phase 1 checkpoint
SNAPSHOT_SCHEMA = 4  # wikidata_snapshot.json, phase 2 and upgrade checkpoints
LEGACY_SNAPSHOT_SCHEMA = 3  # an older snapshot: accepted only by upgrade-snapshot
PLACES_SCHEMA = 4  # places.json (records the as-of date of the build)
MANUAL_SCHEMA = 1  # manual_names.json
MANUAL_KIND = "manual_place_texts"
SOURCE = {
    "name": "Wikidata",
    "license": "CC0 1.0",
    "license_url": "https://creativecommons.org/publicdomain/zero/1.0/",
    "licensing_policy": "https://www.wikidata.org/wiki/Wikidata:Licensing",
}
API_URL = "https://www.wikidata.org/w/api.php"
# User-Agent in the format Wikimedia asks for:
#   <client>/<version> (<contact URL>; <contact e-mail>; <purpose>) <HTTP library>/<version>
# Contacts: a public GitHub URL, given explicitly on every network run (--contact-url,
# never guessed), and the e-mail below. Replace the placeholder with a real, monitored
# address before any network run: Wikimedia asks for one.
CLIENT_NAME = "TravelAssistantPlacesExtractor"
CLIENT_VERSION = "0.4"
PROJECT_CONTACT_EMAIL = "contact@example.org"
USER_AGENT_PURPOSE = "places reference-data build from Wikidata, manual runs"
_EMAIL = re.compile(
    r"^[A-Za-z0-9._+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})*\.[A-Za-z]{2,24}$"
)
# GitHub usernames: letters, digits, single hyphens between them, at most 39 characters.
_GITHUB_USER = r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}"
_GITHUB_URL = re.compile(rf"^https://github\.com/{_GITHUB_USER}(?:/[A-Za-z0-9._-]{{1,100}})?$")
# Top-level GitHub paths that are site pages, not profiles.
_GITHUB_RESERVED = frozenset(
    {
        "about", "apps", "collections", "contact", "enterprise", "explore", "features",
        "login", "marketplace", "new", "notifications", "orgs", "organizations", "pricing",
        "pulls", "search", "security", "settings", "signup", "site", "sponsors", "topics",
        "trending", "users",
    }
)  # fmt: skip


def build_user_agent(contact_url: str, contact_email: str = PROJECT_CONTACT_EMAIL) -> str:
    """The User-Agent with both contacts: a public GitHub URL and the project e-mail.

    URL — strict: https only, host github.com, a valid username (optionally
    /<repository>), no port, credentials, query or fragment. E-mail — a plain address.
    Both validated here, never guessed.
    """
    url = contact_url.strip()
    if url.endswith("/") and not url.endswith("//"):
        url = url[:-1]
    path = url.removeprefix("https://github.com/")
    if not _GITHUB_URL.match(url) or path.split("/")[0].lower() in _GITHUB_RESERVED:
        raise SelectionError(
            "contact URL must be a public GitHub URL: https://github.com/<username> "
            "(or https://github.com/<username>/<repository>)"
        )
    email = contact_email.strip()
    if not _EMAIL.match(email) or ".." in email:
        raise SelectionError("contact e-mail must be a plain address like name@example.org")
    return (
        f"{CLIENT_NAME}/{CLIENT_VERSION} ({url}; {email}; {USER_AGENT_PURPOSE}) "
        f"httpx/{httpx.__version__}"
    )


REQUEST_DELAY_SECONDS = 3.0  # pause between requests (raised from 1 s after a busy search)
# Rate limits and overload (HTTP 429, HTTP 503, API maxlag, busy search backend):
MAX_RETRIES = 4  # retries per request after the first attempt
BACKOFF_START_SECONDS = 5.0  # without Retry-After: 5, 10, 20, 40 s
MAX_SINGLE_WAIT_SECONDS = 300.0  # a longer Retry-After stops the run (never shortened)
MAX_WAIT_PER_REQUEST_SECONDS = 600.0  # total waiting for one request
MAX_ACCEPTED_DB_LAG_SECONDS = 60.0  # a database lagging more than this: stop, do not retry
MIN_WAIT_SECONDS = 1.0  # no immediate retry, even with "Retry-After: 0" (no busy loop)
# Response headers kept in the diagnostics (never cookies, tokens or bodies).
DIAGNOSTIC_HEADERS = re.compile(
    r"^(retry-after|x-database-lag|ratelimit(-.+)?|x-ratelimit(-.+)?|x-wikimedia-ratelimit(-.+)?)$",
    re.IGNORECASE,
)
SEARCH_LIMIT = 10  # results per search page; further pages via "continue"
MAX_SEARCH_RESULTS = 50  # guard: a code on more items than this is reported as incomplete
MAX_SEARCH_PAGES = 10  # guard against a continuation that never ends
BATCH_SIZE = 50  # API limit for ids/titles per request (non-bot clients)
# Larger items (typically city items such as Paris or London, several MB each) get their
# claims per property (wbgetclaims); big airport hubs stay in the batches.
LARGE_PAGE_BYTES = 1_500_000
CLAIMS_BATCH_BYTES = 5_000_000  # summed page size of one wbgetentities claims batch
MAX_RESPONSE_BYTES = 20_000_000
MAX_TOTAL_BYTES = 30_000_000

P_INSTANCE_OF = "P31"
P_COUNTRY = "P17"
P_IATA = "P238"
P_SERVED = "P931"
P_DISSOLVED = "P576"
P_CLOSED = "P3999"
P_ISO2 = "P297"
KEPT_CLAIMS = (P_INSTANCE_OF, P_COUNTRY, P_IATA, P_SERVED, P_DISSOLVED, P_CLOSED)
# P17: the current country only (truthy). The others: every non-deprecated value.
TRUTHY_ONLY = frozenset({P_COUNTRY})

_IATA = re.compile(r"^[A-Z]{3}$")
_ISO2 = re.compile(r"^[A-Z]{2}$")
_QID = re.compile(r"^Q[1-9][0-9]*$")


class SelectionError(ValueError):
    """``selection.json`` (or a data file built from it) is malformed."""


class FetchError(RuntimeError):
    """Wikidata answered something unusable (the run stops; nothing is written)."""


# --- selection ---------------------------------------------------------------------------


SELECTION_SCHEMA = 2
REGIONS = ("europe", "north_america", "south_america", "asia", "africa", "oceania")
SWISS_TIERS = ("main", "additional")
SWISS_MAIN = ("ZRH", "GVA", "BSL")  # project decision: the departure buttons, in this order


@dataclass(frozen=True)
class AirportSpec:
    code: str
    country: str
    region: str
    swiss_tier: str | None = None  # "main" | "additional" for Swiss departure airports

    @property
    def swiss_offered(self) -> bool:
        return self.swiss_tier == "main"

    @property
    def category(self) -> str:
        return "swiss_departure" if self.swiss_tier else "destination"


@dataclass(frozen=True)
class CitySpec:
    code: str
    country: str
    region: str
    airports: tuple[str, ...]


@dataclass(frozen=True)
class Selection:
    airports: tuple[AirportSpec, ...]
    cities: tuple[CitySpec, ...]
    airport_classes: frozenset[str]
    countries: Mapping[str, str]  # reference for coverage: ISO 3166-1 alpha-2 -> region
    country_notes: Mapping[str, str] = field(default_factory=dict)

    @property
    def codes(self) -> list[str]:
        return [a.code for a in self.airports] + [c.code for c in self.cities]


def load_selection(path: Path = SELECTION) -> Selection:
    return parse_selection(json.loads(path.read_text(encoding="utf-8")))


def parse_selection(
    data: Mapping[str, Any], *, swiss_main: Sequence[str] = SWISS_MAIN
) -> Selection:
    if data.get("schema_version") != SELECTION_SCHEMA:
        raise SelectionError("unsupported schema_version")
    if tuple(data.get("languages", ())) != LANGUAGES:
        raise SelectionError(f"languages must be {list(LANGUAGES)}")
    if tuple(data.get("regions", ())) != REGIONS:
        raise SelectionError(f"regions must be {list(REGIONS)}")
    classes = data.get("airport_classes")
    if not isinstance(classes, dict) or not classes or not all(_QID.match(q) for q in classes):
        raise SelectionError("airport_classes must map QIDs to labels")
    countries = data.get("countries")
    if not isinstance(countries, dict) or not countries:
        raise SelectionError("countries must map ISO codes to regions")
    for iso, region in countries.items():
        if not _ISO2.match(str(iso)) or region not in REGIONS:
            raise SelectionError(f"invalid country entry: {iso!r}: {region!r}")

    def region_of(item: Mapping[str, Any], country: str) -> str:
        region = item.get("region", countries.get(country))
        if region not in REGIONS:
            raise SelectionError(f"no region for {item.get('code')!r} (country {country})")
        if country not in countries:
            raise SelectionError(f"country {country} of {item.get('code')!r} is not listed")
        return str(region)

    def airport(item: Mapping[str, Any], tier: str | None) -> AirportSpec:
        country = _country(item)
        return AirportSpec(_code(item, "airport"), country, region_of(item, country), tier)

    swiss = []
    for item in data.get("swiss_departure", []):
        tier = item.get("tier")
        if tier not in SWISS_TIERS:
            raise SelectionError(f"invalid Swiss tier for {item.get('code')!r}: {tier!r}")
        swiss.append(airport(item, tier))
    main = tuple(a.code for a in swiss if a.swiss_tier == "main")
    if main != tuple(swiss_main):
        raise SelectionError(f"main Swiss departure airports must be {list(swiss_main)}")
    destinations = [airport(item, None) for item in data.get("destinations", [])]
    cities = tuple(
        CitySpec(
            code=_code(item, "city"),
            country=_country(item),
            region=region_of(item, _country(item)),
            airports=tuple(_code({"code": c}, "city airport") for c in item.get("airports", [])),
        )
        for item in data.get("cities", [])
    )
    notes = data.get("country_notes", {})
    selection = Selection(
        tuple(swiss + destinations),
        cities,
        frozenset(classes),
        dict(sorted(countries.items())),
        dict(notes) if isinstance(notes, dict) else {},
    )
    codes = selection.codes
    duplicates = sorted({c for c in codes if codes.count(c) > 1})
    if duplicates:
        raise SelectionError(f"duplicate codes: {', '.join(duplicates)}")
    airport_codes = {a.code for a in selection.airports}
    for city in cities:
        if not city.airports:
            raise SelectionError(f"city {city.code} lists no airports")
        missing = [c for c in city.airports if c not in airport_codes]
        if missing:
            raise SelectionError(f"city {city.code} links unknown airports: {', '.join(missing)}")
    return selection


def _code(item: Mapping[str, Any], what: str) -> str:
    code = item.get("code")
    if not isinstance(code, str) or not _IATA.match(code):
        raise SelectionError(f"invalid {what} code: {code!r}")
    return code


def _country(item: Mapping[str, Any]) -> str:
    country = item.get("country")
    if not isinstance(country, str) or not _ISO2.match(country):
        raise SelectionError(f"invalid country for {item.get('code')!r}: {country!r}")
    return country


# --- reading Wikidata answers --------------------------------------------------------------


@dataclass(frozen=True)
class SearchPage:
    qids: list[str]  # item ids on this page (namespace 0), without duplicates
    hits: int  # number of hits on this page, as returned
    total_hits: int | None  # searchinfo.totalhits, if present
    continuation: dict[str, str] | None  # the "continue" object, if the result goes on


def parse_search_page(payload: Mapping[str, Any]) -> SearchPage:
    """One page of an ``action=query&list=search`` answer."""
    try:
        hits = payload["query"]["search"]
    except (KeyError, TypeError) as exc:
        raise FetchError("unexpected search response") from exc
    if not isinstance(hits, list):
        raise FetchError("unexpected search response")
    titles = [hit.get("title") for hit in hits if isinstance(hit, dict)]
    qids = sorted({t for t in titles if isinstance(t, str) and _QID.match(t)}, key=_qid_key)
    info = payload["query"].get("searchinfo")
    total = info.get("totalhits") if isinstance(info, dict) else None
    if total is not None and (not isinstance(total, int) or total < 0):
        raise FetchError("invalid searchinfo.totalhits")
    raw_continue = payload.get("continue")
    continuation = None
    if raw_continue is not None:
        if not isinstance(raw_continue, dict) or not raw_continue:
            raise FetchError("invalid search continuation")
        if not all(
            isinstance(v, str | int) and not isinstance(v, bool) for v in raw_continue.values()
        ):
            raise FetchError("invalid search continuation")
        continuation = {str(k): str(v) for k, v in raw_continue.items()}
    return SearchPage(qids, len(hits), total, continuation)


def search_titles(payload: Mapping[str, Any]) -> list[str]:
    """QIDs of a single search page (no continuation handling)."""
    return parse_search_page(payload).qids


def search_all(client: WikidataClient, code: str) -> list[str]:
    """Every item carrying ``code`` in the search index, over all result pages.

    Uses the API's own continuation (``continue`` with ``sroffset``) until the result
    ends. Never returns a partial result: a repeated or non-advancing continuation, an
    empty page that still continues, the guard limits (``MAX_SEARCH_RESULTS``,
    ``MAX_SEARCH_PAGES``) or ``searchinfo.totalhits`` above the hits received all stop
    the run with ``FetchError``. Duplicate QIDs across pages count once; several
    distinct items are kept (the build reports them as ambiguous).
    """
    base = search_params(code)
    qids: set[str] = set()
    received = 0
    total: int | None = None
    continuation: dict[str, str] = {}
    seen: set[tuple[tuple[str, str], ...]] = set()
    last_offset = -1
    for _ in range(MAX_SEARCH_PAGES):
        page = parse_search_page(client.get({**base, **continuation}, context=f"search {code}"))
        received += page.hits
        qids.update(page.qids)
        if page.total_hits is not None:
            total = page.total_hits
        if page.continuation is None:
            break
        token = tuple(sorted(page.continuation.items()))
        if token in seen:
            raise FetchError(f"search for {code}: repeated continuation {dict(token)}")
        seen.add(token)
        if page.hits == 0:
            raise FetchError(f"search for {code}: empty page but the result continues")
        offset = page.continuation.get("sroffset")
        if offset is not None:
            if not offset.isdigit() or int(offset) <= last_offset:
                raise FetchError(f"search for {code}: continuation does not advance ({offset})")
            last_offset = int(offset)
        if received >= MAX_SEARCH_RESULTS:
            raise FetchError(
                f"search for {code}: more than {MAX_SEARCH_RESULTS} results; incomplete, stopped"
            )
        continuation = page.continuation
    else:
        raise FetchError(f"search for {code}: more than {MAX_SEARCH_PAGES} pages; incomplete")
    if total is not None and total > received:
        raise FetchError(
            f"search for {code}: totalhits {total} but only {received} hits received; incomplete"
        )
    return sorted(qids, key=_qid_key)


@dataclass(frozen=True)
class PageInfo:
    pages: dict[str, dict[str, int | None]]
    missing: list[str]
    redirects: dict[str, str]


def parse_page_info(payload: Mapping[str, Any]) -> PageInfo:
    """``action=query&prop=info&redirects=1`` (formatversion 2): sizes, missing, redirects."""
    query = payload.get("query")
    if not isinstance(query, dict) or not isinstance(query.get("pages"), list):
        raise FetchError("unexpected page info response")
    redirects = {
        r["from"]: r["to"]
        for r in query.get("redirects", [])
        if isinstance(r, dict) and _QID.match(str(r.get("from"))) and _QID.match(str(r.get("to")))
    }
    pages: dict[str, dict[str, int | None]] = {}
    missing: list[str] = []
    for page in query["pages"]:
        title = page.get("title") if isinstance(page, dict) else None
        if not isinstance(title, str) or not _QID.match(title):
            raise FetchError("unexpected page in page info response")
        if page.get("missing") or page.get("invalid"):
            missing.append(title)
            continue
        length = page.get("length")
        if not isinstance(length, int) or length < 0:
            raise FetchError(f"no page length for {title}")
        revision = page.get("lastrevid")
        pages[title] = {
            "length": length,
            "lastrevid": revision if isinstance(revision, int) else None,
        }
    return PageInfo(pages, sorted(missing, key=_qid_key), redirects)


def parse_entities(
    payload: Mapping[str, Any], requested: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """``wbgetentities`` answer: one entity per requested QID (missing ones raise)."""
    entities = payload.get("entities")
    if not isinstance(entities, dict):
        raise FetchError("unexpected wbgetentities response")
    result: dict[str, dict[str, Any]] = {}
    for qid in requested:
        entity = entities.get(qid)
        if not isinstance(entity, dict) or "missing" in entity:
            raise FetchError(f"{qid} missing from wbgetentities response")
        if entity.get("id") != qid:
            raise FetchError(f"{qid} answered as {entity.get('id')!r} (redirect after phase 1?)")
        result[qid] = entity
    return result


def claims_of(payload: Mapping[str, Any]) -> dict[str, list[Any]]:
    """The ``claims`` object of a ``wbgetclaims`` answer."""
    claims = payload.get("claims")
    if not isinstance(claims, dict):
        raise FetchError("unexpected wbgetclaims response")
    return claims


def statement_values(statements: Sequence[Mapping[str, Any]], *, truthy: bool) -> list[str]:
    """Plain values of the usable statements.

    ``truthy=False``: every non-deprecated statement (normal and preferred) — several
    values are all valid, e.g. the IATA codes BSL, MLH and EAP of EuroAirport.
    ``truthy=True``: the preferred statements if any, else the normal ones (the
    "current" value, e.g. today's country). Deprecated statements never count.
    Values: strings, item ids, or ``"time"`` for time values (presence only).
    """
    usable = [s for s in statements if s.get("rank") != "deprecated"]
    if truthy:
        preferred = [s for s in usable if s.get("rank") == "preferred"]
        usable = preferred or usable
    return _values(usable)


def deprecated_values(statements: Sequence[Mapping[str, Any]]) -> list[str]:
    return _values([s for s in statements if s.get("rank") == "deprecated"])


def _values(statements: Iterable[Mapping[str, Any]]) -> list[str]:
    values: list[str] = []
    for statement in statements:
        snak = statement.get("mainsnak") or {}
        if snak.get("snaktype") != "value":
            continue
        datavalue = snak.get("datavalue") or {}
        value = datavalue.get("value")
        if datavalue.get("type") == "string" and isinstance(value, str):
            values.append(value.strip())
        elif datavalue.get("type") == "wikibase-entityid" and isinstance(value, dict):
            qid = value.get("id")
            if isinstance(qid, str) and _QID.match(qid):
                values.append(qid)
        elif datavalue.get("type") == "time":
            values.append("time")
    return sorted(set(values), key=_sort_value)


def iso_from_claims(payload: Mapping[str, Any]) -> str | None:
    """The single current ISO 3166-1 alpha-2 code from a ``wbgetclaims`` answer, else None."""
    values = statement_values(claims_of(payload).get(P_ISO2, []), truthy=True)
    codes = [v for v in values if _ISO2.match(v)]
    return codes[0] if len(codes) == 1 else None


# --- closure dates (P576, P3999) -------------------------------------------------------

GREGORIAN = "Q1985727"  # Wikidata's proleptic Gregorian calendar model
CLOSURE_PROPERTIES = (P_DISSOLVED, P_CLOSED)
CLOSURE_FIELDS = ("property", "time", "precision", "calendarmodel", "rank")
_WIKIDATA_TIME = re.compile(r"^\+([0-9]{4})-([0-9]{2})-([0-9]{2})T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")


def closure_statements(
    prop: str, statements: Sequence[Mapping[str, Any]]
) -> tuple[list[dict[str, Any]], bool]:
    """Dates of the current P576/P3999 statements, and whether one is "unknown value".

    Ranks: deprecated statements never count; preferred ones win over normal ones
    (statements of different ranks are not mixed). A ``somevalue`` statement ("unknown
    date") is reported as unknown, never as a date. Every kept date has its property,
    time, precision, calendar model (QID) and rank; malformed values are kept with
    ``None`` fields so that they are reported, not silently dropped.
    """
    usable = [s for s in statements if s.get("rank") != "deprecated"]
    preferred = [s for s in usable if s.get("rank") == "preferred"]
    dates: list[dict[str, Any]] = []
    unknown = False
    for statement in preferred or usable:
        snak = statement.get("mainsnak") or {}
        if snak.get("snaktype") == "somevalue":
            unknown = True
            continue
        if snak.get("snaktype") != "value":  # "novalue": explicitly no closure
            continue
        datavalue = snak.get("datavalue") or {}
        value = datavalue.get("value")
        value = value if datavalue.get("type") == "time" and isinstance(value, dict) else {}
        time_value = value.get("time")
        precision = value.get("precision")
        calendar = value.get("calendarmodel")
        dates.append(
            {
                "property": prop,
                "time": time_value if isinstance(time_value, str) else None,
                "precision": precision
                if isinstance(precision, int) and not isinstance(precision, bool)
                else None,
                "calendarmodel": calendar.rsplit("/", 1)[-1] if isinstance(calendar, str) else None,
                "rank": statement.get("rank"),
            }
        )
    dates.sort(key=lambda d: (d["property"], d["time"] or "", d["precision"] or 0))
    return dates, unknown


def closure_end_date(entry: Mapping[str, Any]) -> date | None:
    """The last day of the period a closure date stands for, or None if not usable.

    Usable: Gregorian calendar, precision year (9), month (10) or day (11 and finer);
    for a year or a month the last day of that year or month is used.
    """
    if entry.get("calendarmodel") != GREGORIAN:
        return None
    precision = entry.get("precision")
    if not isinstance(precision, int) or isinstance(precision, bool) or precision < 9:
        return None
    match = _WIKIDATA_TIME.match(entry.get("time") or "")
    if match is None:
        return None
    year, month, day = (int(part) for part in match.groups())
    if year < 1:
        return None
    try:
        if precision == 9:
            return date(year, 12, 31)
        if precision == 10:
            return date(year, month, calendar.monthrange(year, month)[1])
        return date(year, month, day)
    except (ValueError, calendar.IllegalMonthError):
        return None


@dataclass(frozen=True)
class ClosureStatus:
    state: str  # "open" | "closed" | "future" | "doubtful"
    detail: str


def describe_closure(entry: Mapping[str, Any]) -> str:
    return (
        f"{entry.get('property')} {entry.get('time')} (precision {entry.get('precision')}, "
        f"calendar {entry.get('calendarmodel')}, rank {entry.get('rank')})"
    )


def closure_status(entity: Mapping[str, Any], as_of: date) -> ClosureStatus:
    """Whether an item is confirmed closed on ``as_of``.

    Closed only if every closure date is usable (``closure_end_date``) and every
    period ends on or before ``as_of``. A future date keeps the item ("future"); an
    unusable date, an unknown date alone, or past and future dates together keep it
    too ("doubtful") — doubtful data never excludes an item automatically.
    """
    entries = entity.get("closures") or []
    unknown = entity.get("closure_unknown") or []
    if not entries and not unknown:
        return ClosureStatus("open", "")
    unusable = [e for e in entries if closure_end_date(e) is None]
    if unusable:
        return ClosureStatus(
            "doubtful",
            "closure date not usable: " + "; ".join(describe_closure(e) for e in unusable),
        )
    if not entries:
        return ClosureStatus(
            "doubtful", f"closure date unknown ({', '.join(sorted(unknown))}: unknown value)"
        )
    ends = [(e, closure_end_date(e)) for e in entries]
    past = [(e, end) for e, end in ends if end is not None and end <= as_of]
    future = [(e, end) for e, end in ends if end is not None and end > as_of]
    if past and future:
        return ClosureStatus(
            "doubtful",
            "contradictory closure dates: " + "; ".join(describe_closure(e) for e, _ in ends),
        )
    if future:
        return ClosureStatus(
            "future",
            "closure after the as-of date: "
            + "; ".join(f"{describe_closure(e)}, period ends {end}" for e, end in future),
        )
    return ClosureStatus(
        "closed",
        "; ".join(f"{describe_closure(e)}, period ends {end}" for e, end in past),
    )


# --- country ISO codes (P297) and the explicit P8327 rule ------------------------------

P_INTENDED_SUBJECT = "P8327"  # qualifier: "intended subject of deprecated statement"
P_DEPRECATION_REASON = "P2241"  # qualifier: "reason for deprecated rank"
COUNTRY_FIELDS = (
    "iso2",
    "iso2_source",
    "iso2_deprecated",
    "iso2_via",
    "iso2_note",
    "labels",
    "mul_label",
)


def _qualifier_items(statement: Mapping[str, Any], prop: str) -> list[str]:
    items: set[str] = set()
    for snak in (statement.get("qualifiers") or {}).get(prop, []):
        value = (snak.get("datavalue") or {}).get("value") if isinstance(snak, dict) else None
        qid = value.get("id") if isinstance(value, dict) else None
        if isinstance(qid, str) and _QID.match(qid):
            items.add(qid)
    return sorted(items, key=_qid_key)


def country_iso_info(payload: Mapping[str, Any]) -> dict[str, Any]:
    """P297 of a country from a ``wbgetclaims`` answer: current codes and deprecated ones.

    ``current``: the valid codes of the current statements (preferred, else normal).
    ``deprecated``: every deprecated statement's value with its P8327 ("intended
    subject") and P2241 ("reason") qualifiers.
    """
    statements = claims_of(payload).get(P_ISO2, [])
    current = [v for v in statement_values(statements, truthy=True) if _ISO2.match(v)]
    deprecated = []
    for statement in statements:
        if statement.get("rank") != "deprecated":
            continue
        values = _values([statement])
        deprecated.append(
            {
                "value": values[0] if len(values) == 1 else None,
                "intended_subject": _qualifier_items(statement, P_INTENDED_SUBJECT),
                "reason": _qualifier_items(statement, P_DEPRECATION_REASON),
            }
        )
    deprecated.sort(key=lambda d: (d["value"] or "", d["intended_subject"], d["reason"]))
    return {"current": sorted(set(current)), "deprecated": deprecated}


def p8327_target(info: Mapping[str, Any]) -> str | None:
    """The one item the deprecated P297 statements point to (P8327), if exactly one.

    Only for a country without a current code; never through P17, P361 or other links.
    """
    if info["current"]:
        return None
    targets = {t for d in info["deprecated"] for t in d["intended_subject"]}
    return next(iter(targets)) if len(targets) == 1 else None


def resolve_country_iso(
    info: Mapping[str, Any] | None, target_info: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The country's ISO code with its source, or no code and the reason why.

    1. One current P297: that code (source "P297").
    2. No current P297: only through explicit P8327 on deprecated P297 statements — all
       pointing to one target, the target having exactly one current P297, and every
       deprecated value pointing there equal to that code (source "P8327").
    Anything else (several codes, several targets, no target data, a mismatch): no code.
    The expected code from selection.json is still checked when building.
    """
    none: dict[str, Any] = {"iso2": None, "iso2_source": None, "iso2_via": None}
    if info is None:
        return {**none, "iso2_note": "P297 not retrieved"}
    current = list(info["current"])
    if len(current) == 1:
        return {"iso2": current[0], "iso2_source": "P297", "iso2_via": None, "iso2_note": None}
    if len(current) > 1:
        return {**none, "iso2_note": f"several current P297 values: {', '.join(current)}"}
    targets = sorted({t for d in info["deprecated"] for t in d["intended_subject"]}, key=_qid_key)
    if not targets:
        return {**none, "iso2_note": "no current P297 and no P8327 on deprecated P297"}
    if len(targets) > 1:
        return {**none, "iso2_note": f"P8327 points to several items: {', '.join(targets)}"}
    [target] = targets
    if target_info is None:
        return {**none, "iso2_note": f"P297 of P8327 target {target} not retrieved"}
    target_codes = list(target_info["current"])
    if len(target_codes) != 1:
        return {
            **none,
            "iso2_note": f"P8327 target {target} has {len(target_codes)} current P297 values",
        }
    values = {d["value"] for d in info["deprecated"] if target in d["intended_subject"]}
    if values != {target_codes[0]}:
        shown = ", ".join(sorted(str(v) for v in values))
        return {
            **none,
            "iso2_note": f"deprecated P297 ({shown}) differs from {target}'s {target_codes[0]}",
        }
    return {
        "iso2": target_codes[0],
        "iso2_source": P_INTENDED_SUBJECT,
        "iso2_via": {"qid": target, "iso2": target_codes[0]},
        "iso2_note": None,
    }


def trim(
    qid: str,
    labels_entity: Mapping[str, Any],
    claims: Mapping[str, Sequence[Mapping[str, Any]]],
    page: Mapping[str, Any],
    redirected_from: str | None = None,
) -> dict[str, Any]:
    """The parts of an item the build needs (the snapshot format)."""
    return combine_parts(
        qid, trim_labels_part(labels_entity), trim_claims_part(claims), page, redirected_from
    )


def combine_parts(
    qid: str,
    labels_part: Mapping[str, Any],
    claims_part: Mapping[str, Any],
    page: Mapping[str, Any],
    redirected_from: str | None = None,
) -> dict[str, Any]:
    """The snapshot entity from its trimmed labels part and trimmed claims part."""
    lastrevid = labels_part.get("lastrevid")
    return {
        "id": qid,
        "redirected_from": redirected_from,
        "lastrevid": lastrevid if lastrevid is not None else page.get("lastrevid"),
        "modified": labels_part.get("modified"),
        "page_length": page.get("length"),
        "labels": dict(labels_part["labels"]),
        "mul_label": labels_part["mul_label"],
        "aliases": {lang: list(v) for lang, v in labels_part["aliases"].items()},
        "claims": {p: list(v) for p, v in claims_part["claims"].items()},
        "deprecated_iata": list(claims_part["deprecated_iata"]),
        "closures": [dict(c) for c in claims_part["closures"]],
        "closure_unknown": list(claims_part["closure_unknown"]),
    }


def trim_labels_part(labels_entity: Mapping[str, Any]) -> dict[str, Any]:
    """Labels (fr/de/it/en/ru), the ``mul`` hint, aliases and revision of an entity."""
    labels = labels_entity.get("labels") or {}
    aliases = labels_entity.get("aliases") or {}
    hint = labels.get(HINT_LANGUAGE)
    return {
        "lastrevid": labels_entity.get("lastrevid"),
        "modified": labels_entity.get("modified"),
        "labels": {
            lang: clean_text(labels[lang]["value"])
            for lang in LANGUAGES
            if isinstance(labels.get(lang), dict) and clean_text(labels[lang].get("value"))
        },
        "mul_label": clean_text(hint.get("value")) or None if isinstance(hint, dict) else None,
        "aliases": {
            lang: sorted(
                {
                    clean_text(a.get("value"))
                    for a in aliases.get(lang, [])
                    if isinstance(a, dict) and clean_text(a.get("value"))
                },
                key=str.casefold,
            )
            for lang in LANGUAGES
            if aliases.get(lang)
        },
    }


def trim_claims_part(claims: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, Any]:
    """The kept claims of an entity (P17 truthy, the others non-deprecated), plus the
    closure dates (P576/P3999) with precision, calendar and rank (snapshot schema 4)."""
    closures: list[dict[str, Any]] = []
    unknown: list[str] = []
    for prop in CLOSURE_PROPERTIES:
        dates, is_unknown = closure_statements(prop, claims.get(prop, []))
        closures += dates
        if is_unknown:
            unknown.append(prop)
    return {
        "claims": {
            p: statement_values(claims.get(p, []), truthy=p in TRUTHY_ONLY) for p in KEPT_CLAIMS
        },
        "deprecated_iata": deprecated_values(claims.get(P_IATA, [])),
        "closures": closures,
        "closure_unknown": unknown,
    }


def clean_text(value: object) -> str:
    """Whitespace collapsed; control and format characters removed."""
    if not isinstance(value, str):
        return ""
    kept = "".join(ch for ch in value if unicodedata.category(ch) not in {"Cc", "Cf"})
    return " ".join(kept.split())


# --- requests ------------------------------------------------------------------------------


Params = dict[str, str]


def search_params(code: str) -> Params:
    return {
        "action": "query",
        "list": "search",
        "srsearch": f"haswbstatement:{P_IATA}={code}",
        "srnamespace": "0",
        "srlimit": str(SEARCH_LIMIT),
        "format": "json",
        "formatversion": "2",
        "maxlag": "5",
    }


def info_params(qids: Sequence[str]) -> Params:
    return {
        "action": "query",
        "prop": "info",
        "titles": "|".join(qids),
        "redirects": "1",
        "format": "json",
        "formatversion": "2",
        "maxlag": "5",
    }


def labels_params(qids: Sequence[str]) -> Params:
    # No "languagefallback": a missing label must stay missing.
    return {
        "action": "wbgetentities",
        "ids": "|".join(qids),
        "props": "info|labels|aliases",
        "languages": "|".join((*LANGUAGES, HINT_LANGUAGE)),
        "format": "json",
        "formatversion": "2",
        "maxlag": "5",
    }


def claims_params(qids: Sequence[str]) -> Params:
    return {
        "action": "wbgetentities",
        "ids": "|".join(qids),
        "props": "claims",
        "format": "json",
        "formatversion": "2",
        "maxlag": "5",
    }


def property_params(qid: str, prop: str) -> Params:
    return {
        "action": "wbgetclaims",
        "entity": qid,
        "property": prop,
        "format": "json",
        "formatversion": "2",
        "maxlag": "5",
    }


def render(params: Params) -> str:
    return str(httpx.URL(API_URL).copy_merge_params(params))


@dataclass
class RequestLog:
    count: int = 0  # HTTP requests answered completely (retries included)
    bytes: int = 0
    calls: int = 0  # logical requests (one per ``get``)
    network_failures: int = 0  # attempts without a complete answer (not counted above)


RATE_LIMITED = "rate_limited"  # HTTP 429
MAXLAG = "maxlag"  # API "maxlag" error (database replication lag), any status
OVERLOADED = "overloaded"  # HTTP 503 without a maxlag error
SEARCH_BUSY = "search_busy"  # CirrusSearch "too busy" error: the search backend is overloaded
NETWORK_ERROR = "network_error"  # no (complete) answer: time-out or a dropped connection
# Network failures that are safe to retry for an idempotent GET: time-outs (connect,
# read, write, pool), failed connections, a connection reset while reading, and a server
# that closed the connection without an answer. Protocol misuse, bad URLs or proxy
# errors are bugs or configuration problems and are not retried.
TRANSIENT_NETWORK_ERRORS: tuple[type[Exception], ...] = (
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.RemoteProtocolError,
)
# API error codes that mean "temporarily overloaded, try again later" (any HTTP status).
TEMPORARY_API_ERRORS = {"cirrussearch-too-busy-error": SEARCH_BUSY}


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """``Retry-After`` in seconds: either delta-seconds or an HTTP-date; None if absent/invalid."""
    if value is None or not value.strip():
        return None
    text = value.strip()
    if re.fullmatch(r"[0-9]+(\.[0-9]+)?", text):
        return float(text)
    try:
        moment = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:  # HTTP-dates are GMT
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - now).total_seconds())


def _database_lag(headers: httpx.Headers, payload: object) -> float | None:
    """Replication lag in seconds from ``X-Database-Lag`` or the maxlag error's ``lag``."""
    raw: object = headers.get("X-Database-Lag")
    if raw is None and isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        raw = payload["error"].get("lag")
    try:
        lag = float(raw) if raw is not None else None  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return lag if lag is not None and lag >= 0 else None


def _limit_headers(headers: httpx.Headers) -> dict[str, str]:
    """Rate-limit related response headers only (no cookies, no other headers)."""
    return {
        name.lower(): value[:200]
        for name, value in sorted(headers.items())
        if DIAGNOSTIC_HEADERS.match(name)
    }


class WikidataClient:
    """Sequential, polite requests: one at a time, a pause between them, size limits.

    HTTP 429, HTTP 503 and the API's maxlag error are retried at most ``MAX_RETRIES``
    times per request, waiting exactly the ``Retry-After`` the server asks for (seconds
    or HTTP-date, never shortened, at least ``MIN_WAIT_SECONDS``), else with exponential
    backoff from ``BACKOFF_START_SECONDS``. A wait above ``MAX_SINGLE_WAIT_SECONDS``, a
    total wait above ``MAX_WAIT_PER_REQUEST_SECONDS``, a database lag above
    ``MAX_ACCEPTED_DB_LAG_SECONDS`` or too many retries stop the run with a clear error.
    Every such event is recorded in ``diagnostics`` (no bodies, cookies or secrets).
    """

    def __init__(
        self,
        client: httpx.Client,
        *,
        delay: float = REQUEST_DELAY_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        max_total_bytes: int = MAX_TOTAL_BYTES,
        max_retries: int = MAX_RETRIES,
    ) -> None:
        self._client = client
        self._delay = delay
        self._sleep = sleep
        self._now = now
        self._max_response = max_response_bytes
        self._max_total = max_total_bytes
        self._max_retries = max_retries
        self.log = RequestLog()
        self.diagnostics: list[dict[str, Any]] = []
        self.user_agent = client.headers.get("User-Agent", "")

    @property
    def max_total_bytes(self) -> int:
        return self._max_total

    def get(self, params: Params, context: str = "") -> dict[str, Any]:
        self.log.calls += 1
        waited = 0.0
        attempt = 0
        while True:
            attempt += 1
            if (self.log.count or self.log.network_failures) and attempt == 1:
                self._sleep(self._delay)  # pause between requests (not after a wait)
            try:
                status, headers, body, url = self._download(params)
            except TRANSIENT_NETWORK_ERRORS as exc:
                # No answer (or an incomplete one): not counted as a request made, retried
                # with backoff like an overload, recorded with the exception class only.
                self.log.network_failures += 1
                empty = httpx.Headers()
                wait, reason = self._next_wait(NETWORK_ERROR, empty, None, attempt, waited)
                self._record(context, None, NETWORK_ERROR, attempt, empty, None, wait, waited,
                             reason, error=type(exc).__name__)  # fmt: skip
                if reason is not None:
                    raise FetchError(
                        f"{NETWORK_ERROR} ({type(exc).__name__}) for {context or 'request'}: "
                        f"{reason}"
                    ) from exc
                self._sleep(wait)
                waited += wait
                continue
            payload = _json_or_none(body) if status in (200, 503) else None
            if status == 200 and payload is None:
                raise FetchError(f"invalid JSON from {url}")
            kind = _limit_kind(status, payload)
            if kind is None:
                return _checked(status, payload, url)
            wait, reason = self._next_wait(kind, headers, payload, attempt, waited)
            self._record(context, status, kind, attempt, headers, payload, wait, waited, reason)
            if reason is not None:
                raise FetchError(f"{kind} (HTTP {status}) for {context or url}: {reason}")
            self._sleep(wait)
            waited += wait

    def _record(
        self,
        context: str,
        status: int | None,
        kind: str,
        attempt: int,
        headers: httpx.Headers,
        payload: object,
        wait: float,
        waited: float,
        reason: str | None,
        *,
        error: str | None = None,
    ) -> None:
        """One diagnostics event: no bodies, cookies or other headers; errors by class only."""
        self.diagnostics.append(
            {
                "request_number": self.log.calls,
                "http_request_number": self.log.count,
                "context": context,
                "status": status,
                "kind": kind,
                "error": error,
                "attempt": attempt,
                "user_agent": self.user_agent,
                "retry_after": headers.get("Retry-After"),
                "database_lag": _database_lag(headers, payload),
                "limit_headers": _limit_headers(headers),
                "wait_seconds": wait,
                "waited_before_seconds": waited,
                "outcome": reason or "retry",
                "time": _timestamp(self._now()),
            }
        )

    def _next_wait(
        self,
        kind: str,
        headers: httpx.Headers,
        payload: object,
        attempt: int,
        waited: float,
    ) -> tuple[float, str | None]:
        """Seconds to wait before the next attempt, and a stop reason (None = retry)."""
        retry_after = parse_retry_after(headers.get("Retry-After"), self._now())
        backoff = BACKOFF_START_SECONDS * 2 ** (attempt - 1)
        wait = max(retry_after, MIN_WAIT_SECONDS) if retry_after is not None else backoff
        lag = _database_lag(headers, payload)
        if kind in (MAXLAG, OVERLOADED) and lag is not None and lag > MAX_ACCEPTED_DB_LAG_SECONDS:
            return wait, f"database lag {lag:g} s above {MAX_ACCEPTED_DB_LAG_SECONDS:g} s; stopped"
        if attempt > self._max_retries:
            what = "still failing" if kind == NETWORK_ERROR else "still limited"
            return wait, f"{what} after {self._max_retries} retries; stopped"
        if wait > MAX_SINGLE_WAIT_SECONDS:
            return wait, (
                f"server asks to wait {wait:g} s, above {MAX_SINGLE_WAIT_SECONDS:g} s; stopped"
            )
        if waited + wait > MAX_WAIT_PER_REQUEST_SECONDS:
            return wait, (
                f"total wait would exceed {MAX_WAIT_PER_REQUEST_SECONDS:g} s for one request; "
                "stopped"
            )
        return wait, None

    def _download(self, params: Params) -> tuple[int, httpx.Headers, bytes, str]:
        with self._client.stream("GET", API_URL, params=params) as response:
            url = str(response.request.url)
            declared = response.headers.get("Content-Length", "")
            if declared.isdigit() and int(declared) > self._max_response:
                raise FetchError(f"response too large ({declared} bytes) for {url}")
            body = bytearray()
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > self._max_response:
                    raise FetchError(f"response larger than {self._max_response} bytes: {url}")
            self.log.count += 1
            self.log.bytes += len(body)
            if self.log.bytes > self._max_total:
                raise FetchError(f"download limit of {self._max_total} bytes exceeded")
            return response.status_code, response.headers, bytes(body), url


def _json_or_none(body: bytes) -> object:
    try:
        return json.loads(body)
    except ValueError:
        return None


def _limit_kind(status: int, payload: object) -> str | None:
    """Which limit was hit: maxlag or a busy search backend (API error codes, any status),
    rate limit (429), overload (503), or none."""
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if code == "maxlag":
        return MAXLAG
    if isinstance(code, str) and code in TEMPORARY_API_ERRORS:
        return TEMPORARY_API_ERRORS[code]
    if status == 429:
        return RATE_LIMITED
    if status == 503:
        return OVERLOADED
    return None


def _checked(status: int, payload: object, url: str) -> dict[str, Any]:
    if status != 200:
        raise FetchError(f"HTTP {status} for {url}")
    error = payload.get("error") if isinstance(payload, dict) else None
    if error is not None:
        code = error.get("code") if isinstance(error, dict) else ""
        raise FetchError(f"Wikidata API error {code!r} for {url}")
    if not isinstance(payload, dict):
        raise FetchError(f"unexpected response for {url}")
    return payload


# --- phase 1: candidates --------------------------------------------------------------------


def plan_candidates(selection: Selection) -> list[Params]:
    return [search_params(code) for code in sorted(selection.codes)]


CHECKPOINT_KIND = "phase1-checkpoint"


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def selection_sha256(path: Path = SELECTION) -> str:
    return file_sha256(path)


def new_checkpoint(selection: Selection, selection_sha: str, now: datetime) -> dict[str, Any]:
    return {
        "schema_version": CANDIDATES_SCHEMA,
        "kind": CHECKPOINT_KIND,
        "complete": False,
        "note": "INCOMPLETE phase 1 progress; not a candidates file. Resumed by fetch-candidates.",
        "selection_sha256": selection_sha,
        "codes_total": len(selection.codes),
        "started_at": _timestamp(now),
        "updated_at": _timestamp(now),
        "requests": {"count": 0, "bytes": 0},
        "searches": {},
        "ambiguous": {},
    }


def load_checkpoint(path: Path, selection: Selection, selection_sha: str) -> dict[str, Any]:
    """A saved phase 1 checkpoint, checked against the current selection.json.

    Refuses (``FetchError``) a checkpoint of another selection, another schema, a
    malformed file or codes outside the selection; the file is never changed here.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FetchError(f"checkpoint {path.name} is unreadable; not touched") from exc
    if not isinstance(data, dict) or data.get("kind") != CHECKPOINT_KIND:
        raise FetchError(f"{path.name} is not a phase 1 checkpoint; not touched")
    if data.get("schema_version") != CANDIDATES_SCHEMA:
        raise FetchError(f"checkpoint {path.name} has another schema version; not touched")
    if data.get("selection_sha256") != selection_sha:
        raise FetchError(
            f"checkpoint {path.name} belongs to another selection.json (SHA-256 differs); "
            "not touched — move it away to start over"
        )
    searches = data.get("searches")
    if not isinstance(searches, dict) or not set(searches) <= set(selection.codes):
        raise FetchError(f"checkpoint {path.name} lists codes outside the selection")
    for code, qids in searches.items():
        if not isinstance(qids, list) or not all(
            isinstance(q, str) and _QID.match(q) for q in qids
        ):
            raise FetchError(f"checkpoint {path.name}: invalid QIDs for {code}")
    return data


def fetch_candidates(
    selection: Selection,
    client: WikidataClient,
    now: datetime,
    *,
    checkpoint_path: Path | None = None,
    selection_sha: str | None = None,
) -> dict[str, Any]:
    """Phase 1: every code's search results, then the candidates' page sizes.

    With ``checkpoint_path``, progress is saved (atomically) after each fully searched
    code and a run resumes from it, skipping codes already done. The checkpoint is
    always marked incomplete; the candidates are returned only when every code of the
    selection has a complete search result and every candidate has page info.
    """
    checkpoint: dict[str, Any] | None = None
    if checkpoint_path is not None:
        if selection_sha is None:
            raise ValueError("selection_sha is required with a checkpoint")
        checkpoint = (
            load_checkpoint(checkpoint_path, selection, selection_sha)
            if checkpoint_path.exists()
            else new_checkpoint(selection, selection_sha, now)
        )
    done: dict[str, list[str]] = dict(checkpoint["searches"]) if checkpoint else {}
    before = dict(checkpoint["requests"]) if checkpoint else {"count": 0, "bytes": 0}
    for code in sorted(selection.codes):
        if code in done:
            continue  # already searched completely in an earlier run
        done[code] = search_all(client, code)
        if checkpoint is not None and checkpoint_path is not None:
            checkpoint["searches"] = dict(sorted(done.items()))
            checkpoint["ambiguous"] = {c: q for c, q in sorted(done.items()) if len(q) > 1}
            checkpoint["requests"] = {
                "count": before["count"] + client.log.count,
                "bytes": before["bytes"] + client.log.bytes,
            }
            checkpoint["updated_at"] = _timestamp(datetime.now(UTC))
            write_text(checkpoint_path, dump_json(checkpoint))
    missing_codes = sorted(set(selection.codes) - set(done))
    if missing_codes:  # pragma: no cover - the loop above covers every code or raises
        raise FetchError(f"codes without a complete search: {', '.join(missing_codes)}")
    raw = {code: done[code] for code in sorted(selection.codes)}
    qids = sorted({q for found in raw.values() for q in found}, key=_qid_key)
    pages: dict[str, dict[str, int | None]] = {}
    missing: list[str] = []
    redirects: dict[str, str] = {}
    for batch in _chunks(qids, BATCH_SIZE):
        info = parse_page_info(client.get(info_params(batch), context=f"page info {batch[0]}…"))
        pages.update(info.pages)
        missing += info.missing
        redirects.update(info.redirects)
    searches = {
        code: sorted({redirects.get(q, q) for q in found} - set(missing), key=_qid_key)
        for code, found in raw.items()
    }
    unresolved = sorted(
        {q for found in searches.values() for q in found} - set(pages), key=_qid_key
    )
    if unresolved:
        raise FetchError(f"no page info for {', '.join(unresolved)}")
    result = {
        "schema_version": CANDIDATES_SCHEMA,
        "source": SOURCE,
        "retrieved_at": _timestamp(now),
        "user_agent": client.user_agent,
        "requests": {
            "count": before["count"] + client.log.count,
            "bytes": before["bytes"] + client.log.bytes,
        },
        "searches": searches,
        "pages": {q: pages[q] for q in sorted(pages, key=_qid_key)},
        "missing": sorted(set(missing), key=_qid_key),
        "redirects": dict(sorted(redirects.items())),
    }
    if checkpoint is not None:
        result["selection_sha256"] = checkpoint["selection_sha256"]
        result["searches_started_at"] = checkpoint["started_at"]
    if set(result["searches"]) != set(selection.codes):  # pragma: no cover - defensive
        raise FetchError("candidates do not cover every selected code")
    return result


# --- phase 2: details -----------------------------------------------------------------------


@dataclass(frozen=True)
class DetailsPlan:
    label_batches: list[list[str]]
    claim_batches: list[list[str]]
    large: list[str]

    def requests(self) -> list[Params]:
        """Every phase 2 request known in advance (country requests come after claims)."""
        return (
            [labels_params(b) for b in self.label_batches]
            + [claims_params(b) for b in self.claim_batches]
            + [property_params(q, p) for q in self.large for p in KEPT_CLAIMS]
        )


def plan_details(candidates: Mapping[str, Any]) -> DetailsPlan:
    if candidates.get("kind") == CHECKPOINT_KIND:
        raise SelectionError("this is an incomplete phase 1 checkpoint, not a candidates file")
    if candidates.get("kind") == PHASE2_CHECKPOINT_KIND:
        raise SelectionError("this is an incomplete phase 2 checkpoint, not a candidates file")
    if file_kind(candidates) != EXPECTED_FILES["candidates"][0]:
        raise SelectionError(f"expected a phase 1 candidates file, got {file_kind(candidates)}")
    _check_version(candidates, "candidates", CANDIDATES_SCHEMA)
    pages: Mapping[str, Mapping[str, Any]] = candidates["pages"]
    qids = sorted({q for found in candidates["searches"].values() for q in found}, key=_qid_key)
    small = [q for q in qids if pages[q]["length"] <= LARGE_PAGE_BYTES]
    large = [q for q in qids if pages[q]["length"] > LARGE_PAGE_BYTES]
    claim_batches: list[list[str]] = []
    batch: list[str] = []
    size = 0
    for qid in small:
        length = pages[qid]["length"]
        if batch and (len(batch) == BATCH_SIZE or size + length > CLAIMS_BATCH_BYTES):
            claim_batches.append(batch)
            batch, size = [], 0
        batch.append(qid)
        size += length
    if batch:
        claim_batches.append(batch)
    return DetailsPlan(list(_chunks(qids, BATCH_SIZE)), claim_batches, large)


LABELS_BATCH_ESTIMATE = 250_000  # bytes per labels batch (5 languages + mul), generous
PROPERTY_REQUEST_ESTIMATE = 50_000  # bytes per wbgetclaims answer of a large item, generous
COUNTRY_REQUESTS_ESTIMATE = 3_000  # bytes per country (P297 answer + share of a labels batch)


def estimate_details_bytes(candidates: Mapping[str, Any], plan: DetailsPlan) -> int:
    """Estimate of the phase 2 download, from the phase 1 page sizes.

    The claims part is estimated by the items' page sizes (``length`` from phase 1).
    This is an approximation, not a guaranteed upper bound: a claims answer leaves out
    labels, descriptions and sitelinks, but the API output can carry fields the stored
    page does not (e.g. a data type on every value), so an answer may in places be
    larger. The rest uses generous fixed allowances. The real guard is the measured
    size of every answer against ``--max-total-mb`` during the run; with a checkpoint,
    stopping there loses nothing.
    """
    pages = candidates["pages"]
    # Countries are known only after the claims; each candidate adds at most one or two.
    country_upper_bound = len(pages)
    return (
        sum(pages[q]["length"] for batch in plan.claim_batches for q in batch)
        + LABELS_BATCH_ESTIMATE * len(plan.label_batches)
        + PROPERTY_REQUEST_ESTIMATE * len(plan.large) * len(KEPT_CLAIMS)
        + COUNTRY_REQUESTS_ESTIMATE * country_upper_bound
    )


PHASE2_CHECKPOINT_KIND = "phase2-checkpoint"
UPGRADE_CHECKPOINT_KIND = "upgrade-checkpoint"
# Units of phase 2 work, in the order they run; each is saved once complete.
PHASE2_UNITS = (
    "labels",
    "claims",
    "large",
    "country_iso",
    "country_targets",
    "country_labels",
)
LABELS_PART_FIELDS = {"lastrevid", "modified", "labels", "mul_label", "aliases"}
CLAIMS_PART_FIELDS = {"claims", "deprecated_iata", "closures", "closure_unknown"}


def _plan_record(plan: DetailsPlan) -> dict[str, Any]:
    return {
        "label_batches": plan.label_batches,
        "claim_batches": plan.claim_batches,
        "large": plan.large,
    }


def new_details_checkpoint(plan: DetailsPlan, candidates_sha: str, now: datetime) -> dict[str, Any]:
    return {
        "schema_version": SNAPSHOT_SCHEMA,
        "kind": PHASE2_CHECKPOINT_KIND,
        "complete": False,
        "note": "INCOMPLETE phase 2 progress; not a snapshot. Resumed by fetch-details.",
        "candidates_sha256": candidates_sha,
        "plan": _plan_record(plan),
        "started_at": _timestamp(now),
        "updated_at": _timestamp(now),
        "requests": {"count": 0, "bytes": 0, "network_failures": 0},
        "done": {unit: [] for unit in PHASE2_UNITS},
        "data": {
            "labels": {},
            "claims": {},
            "country_iso": {},
            "country_targets": {},
            "country_labels": {},
        },
    }


def _country_qids(claims_parts: Mapping[str, Mapping[str, Any]]) -> list[str]:
    return sorted(
        {c for part in claims_parts.values() for c in part["claims"][P_COUNTRY]}, key=_qid_key
    )


def _needed_targets(country_infos: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """P8327 targets whose P297 must still be requested (not themselves countries here)."""
    targets = {p8327_target(info) for info in country_infos.values()}
    return sorted((t for t in targets if t and t not in country_infos), key=_qid_key)


# --- strict type checks shared by the snapshot and the checkpoints (raise ValueError) ------

KEPT_RANKS = ("preferred", "normal")  # deprecated closure statements are never kept
ISO_SOURCES = ("P297", "P8327", None)
DEPRECATED_FIELDS = {"value", "intended_subject", "reason"}


def _is_qid(value: object) -> bool:
    return isinstance(value, str) and _QID.match(value) is not None


def _is_iso2(value: object) -> bool:
    return isinstance(value, str) and _ISO2.match(value) is not None


def _check_qid_list(value: object, what: str) -> None:
    if not isinstance(value, list) or not all(_is_qid(v) for v in value):
        raise ValueError(f"{what} is not a list of QIDs")
    if len(set(value)) != len(value):
        raise ValueError(f"{what} has duplicate QIDs")


def check_closure_entry(entry: object, what: str) -> None:
    """One stored closure date: exactly its fields, each of its type (bool is no int)."""
    if not isinstance(entry, dict) or set(entry) != set(CLOSURE_FIELDS):
        raise ValueError(f"{what}: closure entry has missing or unexpected fields")
    if entry["property"] not in CLOSURE_PROPERTIES:
        raise ValueError(f"{what}: closure entry for an unsupported property")
    if not _is_str_or_none(entry["time"]):
        raise ValueError(f"{what}: closure time is not a string or null")
    precision = entry["precision"]
    if precision is not None and not _is_int(precision):
        raise ValueError(f"{what}: closure precision is not an integer or null")
    if not _is_str_or_none(entry["calendarmodel"]):
        raise ValueError(f"{what}: closure calendar model is not a string or null")
    if entry["rank"] is not None and entry["rank"] not in KEPT_RANKS:
        raise ValueError(f"{what}: closure rank is not preferred, normal or null")


def check_closure_unknown(value: object, what: str) -> None:
    if not isinstance(value, list) or not all(v in CLOSURE_PROPERTIES for v in value):
        raise ValueError(f"{what}: closure_unknown is not a list of P576/P3999")
    if len(set(value)) != len(value):
        raise ValueError(f"{what}: closure_unknown has duplicates")


def check_deprecated_entry(entry: object, what: str) -> None:
    """One deprecated P297 statement: value, P8327 targets and P2241 reasons."""
    if not isinstance(entry, dict) or set(entry) != DEPRECATED_FIELDS:
        raise ValueError(f"{what}: deprecated P297 entry has missing or unexpected fields")
    if not _is_str_or_none(entry["value"]):
        raise ValueError(f"{what}: deprecated P297 value is not a string or null")
    _check_qid_list(entry["intended_subject"], f"{what}: P8327")
    _check_qid_list(entry["reason"], f"{what}: P2241")


def _check_iso_info(info: object) -> None:
    """P297 data of one country as stored in a checkpoint (``country_iso_info``)."""
    if not isinstance(info, dict) or set(info) != {"current", "deprecated"}:
        raise ValueError("country ISO data: unexpected fields")
    current = info["current"]
    if not isinstance(current, list) or not all(_is_iso2(c) for c in current):
        raise ValueError("country ISO data: invalid current code")
    if not isinstance(info["deprecated"], list):
        raise ValueError("country ISO data: deprecated is not a list")
    for item in info["deprecated"]:
        check_deprecated_entry(item, "country ISO data")


def load_details_checkpoint(path: Path, plan: DetailsPlan, candidates_sha: str) -> dict[str, Any]:
    """A saved phase 2 checkpoint, checked against the candidates and the plan.

    Refuses (``FetchError``) a file of another kind or schema, of other candidates
    (SHA-256), with another plan, or whose "done" marks and data disagree. The file is
    never changed here, and nothing is requested before this check passes.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FetchError(f"checkpoint {path.name} is unreadable; not touched") from exc
    if not isinstance(data, dict) or data.get("kind") != PHASE2_CHECKPOINT_KIND:
        raise FetchError(f"{path.name} is not a phase 2 checkpoint; not touched")
    if data.get("schema_version") != SNAPSHOT_SCHEMA:
        raise FetchError(f"checkpoint {path.name} has another schema version; not touched")
    if data.get("candidates_sha256") != candidates_sha:
        raise FetchError(
            f"checkpoint {path.name} belongs to another wikidata_candidates.json "
            "(SHA-256 differs); not touched — move it away to start phase 2 over"
        )
    if data.get("plan") != _plan_record(plan):
        raise FetchError(f"checkpoint {path.name} was made for another phase 2 plan")
    done, stored = data.get("done"), data.get("data")
    if not isinstance(done, dict) or not isinstance(stored, dict):
        raise FetchError(f"checkpoint {path.name} is malformed")
    try:
        _check_details_consistency(plan, done, stored)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise FetchError(f"checkpoint {path.name} is inconsistent: {exc}") from exc
    return data


def _check_details_consistency(
    plan: DetailsPlan, done: Mapping[str, Any], stored: Mapping[str, Any]
) -> None:
    """Every unit marked done has its data, and nothing else is stored."""
    if set(done) != set(PHASE2_UNITS) or set(stored) != set(PHASE2_UNITS) - {"large"}:
        raise ValueError("unexpected units")

    def indexes(unit: str, total: int) -> list[int]:
        values = done[unit]
        if not all(isinstance(i, int) and 0 <= i < total for i in values):
            raise ValueError(f"{unit}: unknown batch numbers")
        if len(set(values)) != len(values):
            raise ValueError(f"{unit}: duplicate batch numbers")
        return values

    label_qids = {
        q for i in indexes("labels", len(plan.label_batches)) for q in plan.label_batches[i]
    }
    claim_qids = {
        q for i in indexes("claims", len(plan.claim_batches)) for q in plan.claim_batches[i]
    }
    large = done["large"]
    if not set(large) <= set(plan.large) or len(set(large)) != len(large):
        raise ValueError("large: unknown or duplicate items")
    claim_qids |= set(large)
    if set(stored["labels"]) != label_qids:
        raise ValueError("labels: data and done batches differ")
    if set(stored["claims"]) != claim_qids:
        raise ValueError("claims: data and done batches differ")
    for part in stored["labels"].values():
        if set(part) != LABELS_PART_FIELDS:
            raise ValueError("labels: unexpected fields")
    for part in stored["claims"].values():
        if set(part) != CLAIMS_PART_FIELDS or set(part["claims"]) != set(KEPT_CLAIMS):
            raise ValueError("claims: unexpected fields")
        if not isinstance(part["closures"], list):
            raise ValueError("claims: closures is not a list")
        for entry in part["closures"]:
            check_closure_entry(entry, "claims")
        check_closure_unknown(part["closure_unknown"], "claims")
    all_claims = len(done["claims"]) == len(plan.claim_batches) and set(large) == set(plan.large)
    country_iso = done["country_iso"]
    country_targets = done["country_targets"]
    country_labels = done["country_labels"]
    if (country_iso or country_targets or country_labels) and not all_claims:
        raise ValueError("countries done before all claims")
    countries = _country_qids(stored["claims"]) if all_claims else []
    if not set(country_iso) <= set(countries) or len(set(country_iso)) != len(country_iso):
        raise ValueError("country_iso: unknown or duplicate countries")
    if set(stored["country_iso"]) != set(country_iso):
        raise ValueError("country_iso: data and done countries differ")
    for info in stored["country_iso"].values():
        _check_iso_info(info)
    all_iso = set(country_iso) == set(countries)
    if country_targets and not all_iso:
        raise ValueError("country_targets done before all country ISO codes")
    needed = _needed_targets(stored["country_iso"]) if all_iso else []
    if not set(country_targets) <= set(needed) or len(set(country_targets)) != len(country_targets):
        raise ValueError("country_targets: unknown or duplicate targets")
    if set(stored["country_targets"]) != set(country_targets):
        raise ValueError("country_targets: data and done targets differ")
    for info in stored["country_targets"].values():
        _check_iso_info(info)
    batches = list(_chunks(countries, BATCH_SIZE))
    if not all(isinstance(i, int) and 0 <= i < len(batches) for i in country_labels):
        raise ValueError("country_labels: unknown batch numbers")
    if len(set(country_labels)) != len(country_labels):
        raise ValueError("country_labels: duplicate batch numbers")
    labelled = {q for i in country_labels for q in batches[i]}
    if set(stored["country_labels"]) != labelled:
        raise ValueError("country_labels: data and done batches differ")


def estimate_remaining_bytes(
    candidates: Mapping[str, Any], plan: DetailsPlan, done: Mapping[str, Any]
) -> int:
    """Estimate of what is still to download (same basis and caveats as the full one)."""
    pages = candidates["pages"]
    finished_claims = set(done["claims"])
    finished_labels = set(done["labels"])
    remaining_large = [q for q in plan.large if q not in set(done["large"])]
    countries_left = 0 if done["country_iso"] and done["country_labels"] else len(pages)
    return (
        sum(
            pages[q]["length"]
            for i, batch in enumerate(plan.claim_batches)
            if i not in finished_claims
            for q in batch
        )
        + LABELS_BATCH_ESTIMATE
        * sum(1 for i in range(len(plan.label_batches)) if i not in finished_labels)
        + PROPERTY_REQUEST_ESTIMATE * len(remaining_large) * len(KEPT_CLAIMS)
        + COUNTRY_REQUESTS_ESTIMATE * countries_left
    )


def build_country(
    info: Mapping[str, Any] | None,
    target_info: Mapping[str, Any] | None,
    labels_part: Mapping[str, Any],
) -> dict[str, Any]:
    """A snapshot country (schema 4): resolved code with its source, and names."""
    resolved = resolve_country_iso(info, target_info)
    return {
        **resolved,
        "iso2_deprecated": [dict(d) for d in info["deprecated"]] if info is not None else None,
        "labels": dict(labels_part["labels"]),
        "mul_label": labels_part["mul_label"],
    }


def fetch_details(
    candidates: Mapping[str, Any],
    client: WikidataClient,
    now: datetime,
    *,
    checkpoint_path: Path | None = None,
    candidates_sha: str | None = None,
) -> dict[str, Any]:
    """Phase 2: labels, claims and countries of every candidate, as a complete snapshot.

    With ``checkpoint_path``, every finished unit (a labels batch, a claims batch, a
    large item, a country's P297, a P8327 target's P297, a country labels batch) is
    saved atomically together with its trimmed data, and a run resumes from it:
    finished units are not requested again; an unfinished one is requested again. The
    snapshot is returned only when everything is there and checked (``check_snapshot``).
    """
    plan = plan_details(candidates)
    if checkpoint_path is not None:
        if candidates_sha is None:
            raise ValueError("candidates_sha is required with a checkpoint")
        state = (
            load_details_checkpoint(checkpoint_path, plan, candidates_sha)
            if checkpoint_path.exists()
            else new_details_checkpoint(plan, candidates_sha, now)
        )
    else:
        state = new_details_checkpoint(plan, candidates_sha or "", now)
    done: dict[str, list[Any]] = state["done"]
    stored: dict[str, dict[str, Any]] = state["data"]
    before = dict(state["requests"])
    estimate = estimate_remaining_bytes(candidates, plan, done)
    if estimate > client.max_total_bytes:
        raise FetchError(
            f"phase 2 may download up to {estimate} bytes, above the limit of "
            f"{client.max_total_bytes}; raise it explicitly (--max-total-mb) if acceptable"
        )

    def save() -> None:
        if checkpoint_path is None:
            return
        state["requests"] = {
            "count": before.get("count", 0) + client.log.count,
            "bytes": before.get("bytes", 0) + client.log.bytes,
            "network_failures": before.get("network_failures", 0) + client.log.network_failures,
        }
        state["updated_at"] = _timestamp(datetime.now(UTC))
        write_text(checkpoint_path, dump_json(state))

    for index, batch in enumerate(plan.label_batches):
        if index in done["labels"]:
            continue
        answer = client.get(labels_params(batch), context=f"labels {batch[0]}…")
        parts = {q: trim_labels_part(e) for q, e in parse_entities(answer, batch).items()}
        stored["labels"].update(parts)
        done["labels"].append(index)
        save()
    for index, batch in enumerate(plan.claim_batches):
        if index in done["claims"]:
            continue
        answer = client.get(claims_params(batch), context=f"claims {batch[0]}…")
        parts = {
            q: trim_claims_part(e.get("claims") or {})
            for q, e in parse_entities(answer, batch).items()
        }
        stored["claims"].update(parts)
        done["claims"].append(index)
        save()
    for qid in plan.large:
        if qid in done["large"]:
            continue
        raw = {
            prop: claims_of(
                client.get(property_params(qid, prop), context=f"claims {qid} {prop}")
            ).get(prop, [])
            for prop in KEPT_CLAIMS
        }
        stored["claims"][qid] = trim_claims_part(raw)
        done["large"].append(qid)
        save()
    country_qids = _country_qids(stored["claims"])
    for qid in country_qids:
        if qid in done["country_iso"]:
            continue
        answer = client.get(property_params(qid, P_ISO2), context=f"country {qid}")
        stored["country_iso"][qid] = country_iso_info(answer)
        done["country_iso"].append(qid)
        save()
    for target in _needed_targets(stored["country_iso"]):
        if target in done["country_targets"]:
            continue
        answer = client.get(property_params(target, P_ISO2), context=f"P8327 target {target}")
        stored["country_targets"][target] = country_iso_info(answer)
        done["country_targets"].append(target)
        save()
    for index, batch in enumerate(_chunks(country_qids, BATCH_SIZE)):
        if index in done["country_labels"]:
            continue
        answer = client.get(labels_params(batch), context=f"country labels {batch[0]}…")
        parts = {q: trim_labels_part(e) for q, e in parse_entities(answer, batch).items()}
        stored["country_labels"].update(parts)
        done["country_labels"].append(index)
        save()

    redirected = {to: frm for frm, to in candidates["redirects"].items()}
    entities = {
        qid: combine_parts(
            qid,
            stored["labels"][qid],
            stored["claims"][qid],
            candidates["pages"][qid],
            redirected.get(qid),
        )
        for qid in sorted(stored["labels"], key=_qid_key)
    }
    known_iso = {**stored["country_targets"], **stored["country_iso"]}
    countries = {}
    for qid in country_qids:
        info = stored["country_iso"][qid]
        target = p8327_target(info)
        countries[qid] = build_country(
            info, known_iso.get(target) if target else None, stored["country_labels"][qid]
        )
    phase1 = candidates["requests"]
    snapshot = {
        "schema_version": SNAPSHOT_SCHEMA,
        "source": {**SOURCE, "api": API_URL},
        "candidates_retrieved_at": candidates["retrieved_at"],
        "candidates_sha256": candidates_sha,
        "details_started_at": state["started_at"],
        "retrieved_at": _timestamp(now),
        "user_agent": client.user_agent,
        "requests": {
            "count": phase1["count"] + before.get("count", 0) + client.log.count,
            "bytes": phase1["bytes"] + before.get("bytes", 0) + client.log.bytes,
        },
        "searches": candidates["searches"],
        "missing": candidates["missing"],
        "entities": entities,
        "countries": countries,
    }
    check_snapshot(snapshot, candidates)
    return snapshot


def _fail(message: str) -> None:
    raise FetchError(f"snapshot: {message}")


def _is_str_or_none(value: object) -> bool:
    return value is None or isinstance(value, str)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_str_list(value: object, what: str) -> None:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        _fail(f"{what} is not a list of strings")


def _check_entity_common(qid: str, entity: object) -> dict[str, Any]:
    if not isinstance(entity, dict) or entity.get("id") != qid:
        _fail(f"item {qid} is incomplete")
    assert isinstance(entity, dict)  # noqa: S101 - narrowed by the check above
    claims = entity.get("claims")
    if not isinstance(claims, dict) or set(claims) != set(KEPT_CLAIMS):
        _fail(f"item {qid} is incomplete")
    for prop, values in claims.items():
        _check_str_list(values, f"item {qid} claim {prop}")
    labels = entity.get("labels")
    if not isinstance(labels, dict):
        _fail(f"item {qid} has no labels part")
    if not all(lang in LANGUAGES and isinstance(v, str) for lang, v in labels.items()):
        _fail(f"item {qid} has invalid labels")
    aliases = entity.get("aliases")
    if not isinstance(aliases, dict) or not all(lang in LANGUAGES for lang in aliases):
        _fail(f"item {qid} has invalid aliases")
    for lang, values in aliases.items():
        _check_str_list(values, f"item {qid} aliases {lang}")
    if not _is_str_or_none(entity.get("mul_label")):
        _fail(f"item {qid} has an invalid mul label")
    if not _is_str_or_none(entity.get("redirected_from")):
        _fail(f"item {qid} has an invalid redirect")
    if entity.get("lastrevid") is not None and not _is_int(entity.get("lastrevid")):
        _fail(f"item {qid} has an invalid revision")
    _check_str_list(entity.get("deprecated_iata"), f"item {qid} deprecated_iata")
    return entity


def check_snapshot(
    snapshot: Mapping[str, Any],
    candidates: Mapping[str, Any],
    *,
    schema: int = SNAPSHOT_SCHEMA,
) -> None:
    """A snapshot is complete and well-formed: every field build and the report read.

    Every candidate item and every country of their P17 must be there, with the
    fields of ``schema`` (4; 3 only for upgrade-snapshot's input). Raises
    ``FetchError`` (nothing written) if anything is missing or malformed.
    """
    if snapshot.get("kind") == PHASE2_CHECKPOINT_KIND:
        raise FetchError("this is an incomplete phase 2 checkpoint, not a snapshot")
    if snapshot.get("kind") == UPGRADE_CHECKPOINT_KIND:
        raise FetchError("this is an incomplete upgrade checkpoint, not a snapshot")
    found = snapshot.get("schema_version")
    if schema == SNAPSHOT_SCHEMA and found == LEGACY_SNAPSHOT_SCHEMA:
        raise FetchError("snapshot has schema 3; run upgrade-snapshot to bring it to schema 4")
    if found != schema:
        raise FetchError("snapshot: unsupported schema_version")
    for key in ("candidates_retrieved_at", "retrieved_at"):
        if not isinstance(snapshot.get(key), str):
            _fail(f"{key} is missing")
    requests = snapshot.get("requests")
    if not isinstance(requests, dict) or not all(
        _is_int(requests.get(k)) for k in ("count", "bytes")
    ):
        _fail("requests counters are missing")
    if not isinstance(snapshot.get("missing"), list):
        _fail("missing list is missing")
    expected = {q for found_qids in candidates["searches"].values() for q in found_qids}
    entities = snapshot.get("entities")
    if not isinstance(entities, dict) or set(entities) != expected:
        raise FetchError("snapshot: the items differ from the candidates")
    if snapshot.get("searches") != candidates["searches"]:
        raise FetchError("snapshot: the searches differ from the candidates")
    for qid, entity in entities.items():
        item = _check_entity_common(qid, entity)
        if schema == SNAPSHOT_SCHEMA:
            closures = item.get("closures")
            if not isinstance(closures, list):
                _fail(f"item {qid} has no closures list")
            try:
                for entry in closures:
                    check_closure_entry(entry, f"item {qid}")
                check_closure_unknown(item.get("closure_unknown"), f"item {qid}")
            except ValueError as exc:
                _fail(str(exc))
    countries = snapshot.get("countries")
    needed = {c for e in entities.values() for c in e["claims"][P_COUNTRY]}
    if not isinstance(countries, dict) or set(countries) != needed:
        raise FetchError("snapshot: countries differ from the items' P17 values")
    fields = set(COUNTRY_FIELDS) if schema == SNAPSHOT_SCHEMA else {"iso2", "labels", "mul_label"}
    for qid, country in countries.items():
        if not isinstance(country, dict) or set(country) != fields:
            raise FetchError(f"snapshot: country {qid} is incomplete")
        iso = country["iso2"]
        if iso is not None and (not isinstance(iso, str) or not _ISO2.match(iso)):
            _fail(f"country {qid} has an invalid ISO code")
        labels = country["labels"]
        if not isinstance(labels, dict) or not all(
            lang in LANGUAGES and isinstance(v, str) for lang, v in labels.items()
        ):
            _fail(f"country {qid} has invalid labels")
        if not _is_str_or_none(country["mul_label"]):
            _fail(f"country {qid} has an invalid mul label")
        if schema == SNAPSHOT_SCHEMA:
            _check_country_v4(qid, country)


def _check_country_v4(qid: str, country: Mapping[str, Any]) -> None:
    """The ISO fields of a schema 4 country: types, allowed values and their links.

    ``iso2_source`` P297: a code, no target. P8327: a code, a target ``{"qid", "iso2"}``
    with the same code, deprecated P297 statements whose P8327 targets are exactly that
    target and whose values pointing there all equal the code. None: no code, no
    target, and a note saying why. ``iso2_via`` has only ``qid`` and ``iso2`` (no rank:
    the target's code is its single current, non-deprecated P297).
    """
    source, via, iso = country["iso2_source"], country["iso2_via"], country["iso2"]
    if source not in ISO_SOURCES:
        _fail(f"country {qid} has an unknown ISO source {source!r}")
    if iso is not None and not _is_iso2(iso):
        _fail(f"country {qid} has an invalid ISO code")
    if (source is None) != (iso is None):
        _fail(f"country {qid}: ISO code and source disagree")
    deprecated = country["iso2_deprecated"]
    if deprecated is not None:
        if not isinstance(deprecated, list):
            _fail(f"country {qid} has an invalid deprecated P297 list")
        try:
            for entry in deprecated:
                check_deprecated_entry(entry, f"country {qid}")
        except ValueError as exc:
            _fail(str(exc))
    if via is not None:
        if not isinstance(via, dict) or set(via) != {"qid", "iso2"}:
            _fail(f"country {qid}: iso2_via must have exactly qid and iso2")
        if not _is_qid(via["qid"]) or not _is_iso2(via["iso2"]):
            _fail(f"country {qid}: iso2_via has an invalid QID or ISO code")
    if source == P_INTENDED_SUBJECT:
        if via is None or via["iso2"] != iso:
            _fail(f"country {qid}: P8327 normalisation without a matching target")
        if not deprecated:
            _fail(f"country {qid}: P8327 normalisation without deprecated P297")
        targets = {t for d in deprecated for t in d["intended_subject"]}
        if targets != {via["qid"]}:
            _fail(f"country {qid}: iso2_via {via['qid']} is not the only P8327 target")
        values = {d["value"] for d in deprecated if via["qid"] in d["intended_subject"]}
        if values != {iso}:
            _fail(f"country {qid}: deprecated P297 pointing to {via['qid']} is not {iso}")
    elif via is not None:
        _fail(f"country {qid}: a target without P8327 normalisation")
    note = country["iso2_note"]
    if not _is_str_or_none(note):
        _fail(f"country {qid} has an invalid note")
    if source is None and not note:
        _fail(f"country {qid}: no ISO code and no note explaining why")


# --- upgrade-snapshot: schema 3 -> 4 with a few targeted requests ---------------------------


@dataclass(frozen=True)
class UpgradePlan:
    """What a schema 3 snapshot lacks: P297 with qualifiers, and closure dates.

    ``countries``: countries without a current ISO code in the old snapshot (their P297
    is requested again with qualifiers, for the P8327 rule). ``closures``: (item,
    property) pairs whose P576/P3999 had a non-deprecated value in the old snapshot
    (their dates are requested). P8327 targets are known only after the countries.
    """

    countries: list[str]
    closures: list[tuple[str, str]]

    def record(self) -> dict[str, Any]:
        return {"countries": self.countries, "closures": [list(p) for p in self.closures]}


def plan_upgrade(snapshot: Mapping[str, Any]) -> UpgradePlan:
    countries = sorted(
        (q for q, c in snapshot["countries"].items() if c.get("iso2") is None), key=_qid_key
    )
    pairs = [
        (qid, prop)
        for qid in sorted(snapshot["entities"], key=_qid_key)
        for prop in CLOSURE_PROPERTIES
        if snapshot["entities"][qid]["claims"][prop]
    ]
    return UpgradePlan(countries, pairs)


def _pair_key(qid: str, prop: str) -> str:
    return f"{qid}|{prop}"


def new_upgrade_checkpoint(
    plan: UpgradePlan, source_sha: str, candidates_sha: str, now: datetime
) -> dict[str, Any]:
    return {
        "schema_version": SNAPSHOT_SCHEMA,
        "kind": UPGRADE_CHECKPOINT_KIND,
        "complete": False,
        "note": "INCOMPLETE upgrade progress; not a snapshot. Resumed by upgrade-snapshot.",
        "source_sha256": source_sha,
        "candidates_sha256": candidates_sha,
        "plan": plan.record(),
        "started_at": _timestamp(now),
        "updated_at": _timestamp(now),
        "requests": {"count": 0, "bytes": 0, "network_failures": 0},
        "done": {"country_iso": [], "country_targets": [], "closures": []},
        "data": {"country_iso": {}, "country_targets": {}, "closures": {}},
    }


def load_upgrade_checkpoint(
    path: Path, plan: UpgradePlan, source_sha: str, candidates_sha: str
) -> dict[str, Any]:
    """A saved upgrade checkpoint of exactly this source snapshot, candidates and plan."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FetchError(f"checkpoint {path.name} is unreadable; not touched") from exc
    if not isinstance(data, dict) or data.get("kind") != UPGRADE_CHECKPOINT_KIND:
        raise FetchError(f"{path.name} is not an upgrade checkpoint; not touched")
    if data.get("schema_version") != SNAPSHOT_SCHEMA:
        raise FetchError(f"checkpoint {path.name} has another schema version; not touched")
    if data.get("source_sha256") != source_sha:
        raise FetchError(
            f"checkpoint {path.name} belongs to another source snapshot (SHA-256 differs); "
            "not touched — move it away to start the upgrade over"
        )
    if data.get("candidates_sha256") != candidates_sha:
        raise FetchError(f"checkpoint {path.name} belongs to other candidates; not touched")
    if data.get("plan") != plan.record():
        raise FetchError(f"checkpoint {path.name} was made for another upgrade plan")
    done, stored = data.get("done"), data.get("data")
    if not isinstance(done, dict) or not isinstance(stored, dict):
        raise FetchError(f"checkpoint {path.name} is malformed")
    try:
        _check_upgrade_consistency(plan, done, stored)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise FetchError(f"checkpoint {path.name} is inconsistent: {exc}") from exc
    return data


def _check_upgrade_consistency(
    plan: UpgradePlan, done: Mapping[str, Any], stored: Mapping[str, Any]
) -> None:
    units = {"country_iso", "country_targets", "closures"}
    if set(done) != units or set(stored) != units:
        raise ValueError("unexpected units")
    country_iso = done["country_iso"]
    if not set(country_iso) <= set(plan.countries) or len(set(country_iso)) != len(country_iso):
        raise ValueError("country_iso: unknown or duplicate countries")
    if set(stored["country_iso"]) != set(country_iso):
        raise ValueError("country_iso: data and done countries differ")
    for info in stored["country_iso"].values():
        _check_iso_info(info)
    targets = done["country_targets"]
    all_iso = set(country_iso) == set(plan.countries)
    if targets and not all_iso:
        raise ValueError("country_targets done before all country ISO codes")
    needed = _needed_targets(stored["country_iso"]) if all_iso else []
    if not set(targets) <= set(needed) or len(set(targets)) != len(targets):
        raise ValueError("country_targets: unknown or duplicate targets")
    if set(stored["country_targets"]) != set(targets):
        raise ValueError("country_targets: data and done targets differ")
    for info in stored["country_targets"].values():
        _check_iso_info(info)
    keys = {_pair_key(q, p) for q, p in plan.closures}
    closures = done["closures"]
    if not set(closures) <= keys or len(set(closures)) != len(closures):
        raise ValueError("closures: unknown or duplicate pairs")
    if set(stored["closures"]) != set(closures):
        raise ValueError("closures: data and done pairs differ")
    for key, part in stored["closures"].items():
        if not isinstance(part, dict) or set(part) != {"dates", "unknown"}:
            raise ValueError("closures: unexpected fields")
        prop = key.split("|", 1)[1]
        if not isinstance(part["dates"], list):
            raise ValueError("closures: dates is not a list")
        for entry in part["dates"]:
            check_closure_entry(entry, f"closures {key}")
            if entry["property"] != prop:
                raise ValueError(f"closures {key}: date of another property")
        if not isinstance(part["unknown"], bool):
            raise ValueError("closures: malformed unknown flag")


def upgrade_snapshot(
    source: Mapping[str, Any],
    candidates: Mapping[str, Any],
    client: WikidataClient,
    now: datetime,
    *,
    source_sha: str,
    candidates_sha: str,
    checkpoint_path: Path | None = None,
) -> dict[str, Any]:
    """A schema 4 snapshot from a verified schema 3 one, with targeted requests only.

    Requests (one ``wbgetclaims`` each, through ``client``): P297 of every country
    without a current code, P297 of each P8327 target found there, and P576/P3999 of
    every (item, property) pair that had a value. Everything else comes from the source
    unchanged. With ``checkpoint_path`` every finished request is saved atomically
    together with its data, and a run resumes from it. The source is never changed.
    """
    check_snapshot(source, candidates, schema=LEGACY_SNAPSHOT_SCHEMA)
    if source.get("candidates_sha256") != candidates_sha:
        raise FetchError("source snapshot was made from another wikidata_candidates.json")
    plan = plan_upgrade(source)
    if checkpoint_path is not None and checkpoint_path.exists():
        state = load_upgrade_checkpoint(checkpoint_path, plan, source_sha, candidates_sha)
    else:
        state = new_upgrade_checkpoint(plan, source_sha, candidates_sha, now)
    done: dict[str, list[str]] = state["done"]
    stored: dict[str, dict[str, Any]] = state["data"]
    before = dict(state["requests"])
    upper = len(plan.countries) * 2 + len(plan.closures) - len(done["closures"])
    estimate = PROPERTY_REQUEST_ESTIMATE * upper
    if estimate > client.max_total_bytes:
        raise FetchError(
            f"upgrade may download up to {estimate} bytes, above the limit of "
            f"{client.max_total_bytes}"
        )

    def save() -> None:
        if checkpoint_path is None:
            return
        state["requests"] = {
            "count": before.get("count", 0) + client.log.count,
            "bytes": before.get("bytes", 0) + client.log.bytes,
            "network_failures": before.get("network_failures", 0) + client.log.network_failures,
        }
        state["updated_at"] = _timestamp(datetime.now(UTC))
        write_text(checkpoint_path, dump_json(state))

    for qid in plan.countries:
        if qid in done["country_iso"]:
            continue
        answer = client.get(property_params(qid, P_ISO2), context=f"upgrade country {qid}")
        stored["country_iso"][qid] = country_iso_info(answer)
        done["country_iso"].append(qid)
        save()
    for target in _needed_targets(stored["country_iso"]):
        if target in done["country_targets"]:
            continue
        answer = client.get(property_params(target, P_ISO2), context=f"upgrade target {target}")
        stored["country_targets"][target] = country_iso_info(answer)
        done["country_targets"].append(target)
        save()
    for qid, prop in plan.closures:
        key = _pair_key(qid, prop)
        if key in done["closures"]:
            continue
        answer = client.get(property_params(qid, prop), context=f"upgrade {qid} {prop}")
        dates, unknown = closure_statements(prop, claims_of(answer).get(prop, []))
        stored["closures"][key] = {"dates": dates, "unknown": unknown}
        done["closures"].append(key)
        save()

    entities: dict[str, Any] = {}
    for qid, entity in source["entities"].items():
        closures: list[dict[str, Any]] = []
        unknown: list[str] = []
        for prop in CLOSURE_PROPERTIES:
            part = stored["closures"].get(_pair_key(qid, prop))
            if part is None:
                continue
            closures += [dict(d) for d in part["dates"]]
            if part["unknown"]:
                unknown.append(prop)
        closures.sort(key=lambda d: (d["property"], d["time"] or "", d["precision"] or 0))
        entities[qid] = {**entity, "closures": closures, "closure_unknown": unknown}
    known_iso = {**stored["country_targets"], **stored["country_iso"]}
    countries: dict[str, Any] = {}
    for qid, old in source["countries"].items():
        labels_part = {"labels": old["labels"], "mul_label": old["mul_label"]}
        if old["iso2"] is not None:
            countries[qid] = {
                "iso2": old["iso2"],
                "iso2_source": "P297",
                "iso2_deprecated": None,  # not requested again: the current code is enough
                "iso2_via": None,
                "iso2_note": None,
                "labels": dict(old["labels"]),
                "mul_label": old["mul_label"],
            }
            continue
        info = stored["country_iso"][qid]
        target = p8327_target(info)
        countries[qid] = build_country(info, known_iso.get(target) if target else None, labels_part)
    added = {
        "count": before.get("count", 0) + client.log.count,
        "bytes": before.get("bytes", 0) + client.log.bytes,
    }
    snapshot = {
        **{k: v for k, v in source.items() if k not in ("entities", "countries")},
        "schema_version": SNAPSHOT_SCHEMA,
        "requests": {
            "count": source["requests"]["count"] + added["count"],
            "bytes": source["requests"]["bytes"] + added["bytes"],
        },
        "upgrade": {
            "from_schema": LEGACY_SNAPSHOT_SCHEMA,
            "source_sha256": source_sha,
            "started_at": state["started_at"],
            "upgraded_at": _timestamp(now),
            "user_agent": client.user_agent,
            "requests": added,
            "countries_requested": len(plan.countries),
            "targets_requested": len(stored["country_targets"]),
            "closure_pairs_requested": len(plan.closures),
            "note": (
                "entities, labels, claims and searches as retrieved for the source "
                "snapshot; P297 (with qualifiers) and P576/P3999 dates as retrieved by "
                "the upgrade"
            ),
        },
        "entities": entities,
        "countries": countries,
    }
    check_snapshot(snapshot, candidates)
    return snapshot


def describe_upgrade(snapshot: Mapping[str, Any]) -> list[str]:
    plan = plan_upgrade(snapshot)
    lines = [
        f"Upgrade plan (schema {LEGACY_SNAPSHOT_SCHEMA} -> {SNAPSHOT_SCHEMA}): "
        f"{len(plan.countries)} country {P_ISO2} requests, {len(plan.closures)} closure "
        "requests, then one P297 request per distinct P8327 target found.",
        f"Countries without a current ISO code: {', '.join(plan.countries) or 'none'}",
        "Closure pairs: " + (", ".join(f"{q} {p}" for q, p in plan.closures) or "none"),
        "",
    ]
    lines += [render(property_params(q, P_ISO2)) for q in plan.countries]
    lines += [render(property_params(q, p)) for q, p in plan.closures]
    return lines


# --- build (offline) ------------------------------------------------------------------------


@dataclass
class Report:
    confirmed: list[str] = field(default_factory=list)
    excluded: dict[str, str] = field(default_factory=dict)
    swiss_offered: list[str] = field(default_factory=list)
    missing_labels: dict[str, list[str]] = field(default_factory=dict)
    mul_only: dict[str, str] = field(default_factory=dict)
    other_codes: dict[str, list[str]] = field(default_factory=dict)
    link_issues: list[str] = field(default_factory=list)
    unknown_classes: dict[str, list[str]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    coverage: Coverage | None = None
    country_notes: dict[str, str] = field(default_factory=dict)
    as_of: str = ""
    closed: list[str] = field(default_factory=list)  # closed items left out, per code
    closure_notes: list[str] = field(default_factory=list)  # future or doubtful dates, kept
    countries_via: list[str] = field(default_factory=list)  # ISO codes through P8327
    country_choices: list[str] = field(default_factory=list)  # several items, one ISO
    # Manual texts applied (None: build without a manual file; then no report section).
    manual: list[str] | None = None


def _entity_name(entity: Mapping[str, Any]) -> str:
    labels = entity.get("labels") or {}
    for lang in ("en", *LANGUAGES):
        if labels.get(lang):
            return str(labels[lang])
    return str(entity.get("mul_label") or "no label")


def parse_as_of(value: str) -> date:
    """A strict ISO date ``YYYY-MM-DD`` (the --as-of option)."""
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value or ""):
        raise SelectionError(f"--as-of must be a date YYYY-MM-DD, got {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise SelectionError(f"--as-of is not a valid date: {value!r}") from exc


# --- manual names and search aliases (project-approved, not Wikidata) -------------------------

_MANUAL_KEYS = frozenset(
    {"schema_version", "kind", "approved_by", "approved_at", "note", "names", "search_aliases"}
)
_MANUAL_CODE = re.compile(r"^[A-Z]{3}$")
_MANUAL_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_NOT_WORD = re.compile(r"[^\w]+|_+")
MANUAL_FILE_LABEL = "data/places/manual_names.json"


def normalize_text(text: str) -> str:
    """The search normalization of ``app.modules.places.service.normalize`` (same code).

    Copied because this script uses only the standard library and httpx; a test checks
    that both functions give the same result for every text of the catalog.
    """
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(_NOT_WORD.sub(" ", stripped.casefold()).split())


@dataclass(frozen=True)
class ManualTexts:
    """Project-approved names (fill missing languages only) and search aliases."""

    names: Mapping[str, Mapping[str, str]]  # code -> language -> name
    aliases: Mapping[str, Mapping[str, tuple[str, ...]]]  # code -> language -> aliases
    approved_by: str
    approved_at: str

    def canonical(self) -> dict[str, Any]:
        """The content, independent of key order and formatting of the file."""
        return {
            "approved_at": self.approved_at,
            "approved_by": self.approved_by,
            "names": {c: dict(langs) for c, langs in self.names.items()},
            "search_aliases": {
                c: {lang: list(items) for lang, items in langs.items()}
                for c, langs in self.aliases.items()
            },
        }

    def content_sha256(self) -> str:
        return hashlib.sha256(dump_json(self.canonical()).encode("utf-8")).hexdigest()


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SelectionError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _manual_text(value: object, where: str) -> str:
    """A non-empty NFC string without surrounding spaces or control characters."""
    if not isinstance(value, str) or not value:
        raise SelectionError(f"{where} must be a non-empty string")
    if value != value.strip():
        raise SelectionError(f"{where} has spaces at the start or the end: {value!r}")
    if not unicodedata.is_normalized("NFC", value):
        raise SelectionError(f"{where} is not in Unicode NFC form: {value!r}")
    if any(unicodedata.category(ch).startswith("C") for ch in value):
        raise SelectionError(f"{where} contains control or format characters: {value!r}")
    return value


def _manual_languages(value: object, where: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not value:
        raise SelectionError(f"{where} must be a non-empty object of languages")
    unknown = sorted(lang for lang in value if lang not in LANGUAGES)
    if unknown:
        raise SelectionError(
            f"{where}: unsupported language(s) {unknown}; allowed {list(LANGUAGES)}"
        )
    return value


def _manual_codes(value: object, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SelectionError(f"{where} must be an object keyed by IATA code")
    bad = sorted(str(code) for code in value if not _MANUAL_CODE.match(str(code)))
    if bad:
        raise SelectionError(f"{where}: invalid IATA code(s) {bad}")
    return value


def parse_manual(data: object) -> ManualTexts:
    """Validate the decoded manual names file strictly (``SelectionError`` otherwise)."""
    if not isinstance(data, dict):
        raise SelectionError("the manual names file must be a JSON object")
    unknown = sorted(set(data) - _MANUAL_KEYS)
    missing = sorted(_MANUAL_KEYS - set(data))
    if unknown or missing:
        raise SelectionError(f"unexpected keys {unknown} / missing keys {missing}")
    version = data["schema_version"]
    if type(version) is not int or version != MANUAL_SCHEMA:
        raise SelectionError(f"schema_version must be {MANUAL_SCHEMA}")
    if data["kind"] != MANUAL_KIND:
        raise SelectionError(f"kind must be {MANUAL_KIND!r}")
    approved_by = _manual_text(data["approved_by"], "approved_by")
    approved_at = _manual_text(data["approved_at"], "approved_at")
    try:
        if not _MANUAL_DATE.match(approved_at):
            raise ValueError
        date.fromisoformat(approved_at)
    except ValueError:
        raise SelectionError(
            f"approved_at must be a date YYYY-MM-DD, got {approved_at!r}"
        ) from None
    _manual_text(data["note"], "note")

    names: dict[str, dict[str, str]] = {}
    for code, langs in sorted(_manual_codes(data["names"], "names").items()):
        checked: dict[str, str] = {}
        for lang, value in _manual_languages(langs, f"names.{code}").items():
            name = _manual_text(value, f"names.{code}.{lang}")
            if not normalize_text(name):
                raise SelectionError(f"names.{code}.{lang} has no letters or digits: {name!r}")
            checked[lang] = name
        names[code] = {lang: checked[lang] for lang in LANGUAGES if lang in checked}

    aliases: dict[str, dict[str, tuple[str, ...]]] = {}
    for code, langs in sorted(_manual_codes(data["search_aliases"], "search_aliases").items()):
        seen: dict[str, str] = {}  # normalized -> alias, over all languages of the place
        per_lang: dict[str, tuple[str, ...]] = {}
        for lang, items in _manual_languages(langs, f"search_aliases.{code}").items():
            where = f"search_aliases.{code}.{lang}"
            if not isinstance(items, list) or not items:
                raise SelectionError(f"{where} must be a non-empty list of strings")
            for index, item in enumerate(items):
                alias = _manual_text(item, f"{where}[{index}]")
                key = normalize_text(alias)
                if not key:
                    raise SelectionError(f"{where}[{index}] has no letters or digits: {alias!r}")
                if key in seen:
                    raise SelectionError(
                        f"{where}[{index}] {alias!r} duplicates {seen[key]!r} after normalization"
                    )
                seen[key] = alias
            per_lang[lang] = tuple(items)
        aliases[code] = {lang: per_lang[lang] for lang in LANGUAGES if lang in per_lang}

    if not names and not aliases:
        raise SelectionError("the manual names file lists neither names nor search aliases")
    return ManualTexts(
        names=names, aliases=aliases, approved_by=approved_by, approved_at=approved_at
    )


def load_manual(path: Path = MANUAL_NAMES) -> ManualTexts:
    """Read and validate the manual names file (duplicate JSON keys are refused)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise SelectionError(f"{path.name} not found: expected the manual names file") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise SelectionError(f"{path.name} cannot be read as UTF-8 text") from exc
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except SelectionError as exc:  # a duplicate key (SelectionError is a ValueError)
        raise SelectionError(f"{path.name}: {exc}") from None
    except ValueError as exc:
        raise SelectionError(f"{path.name} is not valid JSON") from exc
    try:
        return parse_manual(data)
    except SelectionError as exc:
        raise SelectionError(f"{path.name}: {exc}") from None


BACKEND_DIR = ROOT / "backend"


def load_project_search_aliases() -> Mapping[str, Sequence[str]]:
    """``PROJECT_SEARCH_ALIASES`` of ``PlacesService`` (read, never copied).

    These search-only aliases live outside places.json (currently "Женева" -> GVA); a
    manual search alias must not collide with them.
    """
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    try:
        from app.modules.places.service import PROJECT_SEARCH_ALIASES
    except ImportError as exc:
        raise SelectionError(
            "cannot read PROJECT_SEARCH_ALIASES from backend/app "
            "(run build with the backend virtual environment)"
        ) from exc
    return PROJECT_SEARCH_ALIASES


def _place_texts(place: Mapping[str, Any]) -> Iterable[str]:
    yield from place["names"].values()
    for items in place["aliases"].values():
        yield from items


def apply_manual(
    places: Sequence[dict[str, Any]],
    manual: ManualTexts,
    report: Report,
    project_aliases: Mapping[str, Sequence[str]] | None = None,
) -> None:
    """Fill missing names and append search aliases; any conflict stops the build.

    A manual name never replaces a Wikidata label. A search alias must not equal (after
    the search normalization) a name or alias of its own place or of another place, nor
    a project-approved search alias outside the catalog (``project_aliases``: of another
    place it would be ambiguous, of the same place a redundant copy).
    """
    by_code = {place["code"]: place for place in places}
    applied: list[str] = []
    for code, langs in sorted(manual.names.items()):
        place = by_code.get(code)
        if place is None:
            raise SelectionError(
                f"manual name for {code}: the place is not in the catalog "
                "(not selected or not confirmed)"
            )
        for lang, name in langs.items():
            if lang in place["names"]:
                raise SelectionError(
                    f"manual name {code}.{lang} {name!r} would replace the Wikidata label "
                    f"{place['names'][lang]!r}; remove it from {MANUAL_NAMES.name} or decide "
                    "which name to keep"
                )
            place["names"][lang] = name
            applied.append(f"{code} {lang}: {name}")
        place["names"] = {
            lang: place["names"][lang] for lang in LANGUAGES if lang in place["names"]
        }
        place["manual_names"] = [lang for lang in LANGUAGES if lang in langs]
        still_missing = [lang for lang in report.missing_labels.get(code, []) if lang not in langs]
        if still_missing:
            report.missing_labels[code] = still_missing
        else:
            report.missing_labels.pop(code, None)
            report.mul_only.pop(code, None)

    owners: dict[str, set[str]] = {}
    for place in places:
        for text in _place_texts(place):
            owners.setdefault(normalize_text(text), set()).add(place["code"])
    approved: dict[str, set[str]] = {}  # normalized project-approved alias -> its places
    for approved_code, items in (project_aliases or {}).items():
        for item in items:
            approved.setdefault(normalize_text(item), set()).add(approved_code)
    for code, langs in sorted(manual.aliases.items()):
        place = by_code.get(code)
        if place is None:
            raise SelectionError(
                f"search alias for {code}: the place is not in the catalog "
                "(not selected or not confirmed)"
            )
        for lang, items in langs.items():
            for alias in items:
                key = normalize_text(alias)
                reserved = approved.get(key, set())
                if code in reserved:
                    raise SelectionError(
                        f"search alias {code}.{lang} {alias!r} duplicates the project-approved "
                        f"search alias of {code} (PROJECT_SEARCH_ALIASES) after "
                        "normalization"
                    )
                if reserved:
                    raise SelectionError(
                        f"search alias {code}.{lang} {alias!r} conflicts with the project-approved "
                        f"search alias of {', '.join(sorted(reserved))} "
                        "(PROJECT_SEARCH_ALIASES) after normalization"
                    )
                holders = owners.get(key, set())
                if code in holders:
                    raise SelectionError(
                        f"search alias {code}.{lang} {alias!r} duplicates a name or alias of "
                        f"{code} after normalization"
                    )
                if holders:
                    raise SelectionError(
                        f"search alias {code}.{lang} {alias!r} matches a name or alias of "
                        f"{', '.join(sorted(holders))} after normalization"
                    )
                owners.setdefault(key, set()).add(code)
                applied.append(f"{code} {lang} search alias: {alias}")
            place["aliases"][lang] = [*place["aliases"].get(lang, []), *items]
        place["aliases"] = {
            lang: place["aliases"][lang] for lang in LANGUAGES if lang in place["aliases"]
        }
        place["manual_aliases"] = [lang for lang in LANGUAGES if lang in langs]
    report.manual = applied


def build(
    selection: Selection,
    snapshot: Mapping[str, Any],
    as_of: date | None = None,
    manual: ManualTexts | None = None,
    project_aliases: Mapping[str, Sequence[str]] | None = None,
) -> tuple[dict[str, Any], Report]:
    """The catalog and its report; closures are judged on ``as_of`` (default: today, UTC).

    ``manual`` (the project-approved manual names and search aliases) is applied after the
    places are confirmed; its search aliases are also checked against ``project_aliases``
    (``PROJECT_SEARCH_ALIASES``, which never enter the output). The ``build``
    command always passes both. Same selection, snapshot, manual texts and ``as_of``
    give the same output.
    """
    if snapshot.get("kind") == PHASE2_CHECKPOINT_KIND:
        raise SelectionError("this is an incomplete phase 2 checkpoint, not a snapshot")
    if file_kind(snapshot) != EXPECTED_FILES["snapshot"][0]:
        raise SelectionError(f"expected a phase 2 snapshot, got {file_kind(snapshot)}")
    _check_version(snapshot, "snapshot", SNAPSHOT_SCHEMA)
    day = as_of if as_of is not None else datetime.now(UTC).date()
    report = Report(country_notes=dict(selection.country_notes), as_of=day.isoformat())
    searches: Mapping[str, list[str]] = snapshot["searches"]
    entities: Mapping[str, dict[str, Any]] = snapshot["entities"]
    country_items: Mapping[str, Mapping[str, Any]] = snapshot["countries"]
    countries = {qid: item.get("iso2") for qid, item in country_items.items()}
    classes = selection.airport_classes

    def is_airport(entity: Mapping[str, Any]) -> bool:
        return bool(set(entity["claims"][P_INSTANCE_OF]) & classes)

    def with_code(code: str) -> list[dict[str, Any]] | None:
        """Items carrying ``code`` in a non-deprecated P238; None (and a reason) if none."""
        found = searches.get(code, [])
        if not found:
            report.excluded[code] = f"no Wikidata item found by search for {P_IATA}={code}"
            return None
        items = [entities[q] for q in found if q in entities]
        absent = [q for q in found if q not in entities]
        if absent:
            report.notes.append(f"{code}: candidates without data: {', '.join(absent)}")
        carrying = [e for e in items if code in e["claims"][P_IATA]]
        if carrying:
            return carrying
        deprecated = [e["id"] for e in items if code in e.get("deprecated_iata", [])]
        if deprecated:
            report.excluded[code] = (
                f"{code} only on deprecated {P_IATA} statements ({', '.join(deprecated)})"
            )
        else:
            ids = ", ".join(e["id"] for e in items) or "none retrievable"
            report.excluded[code] = f"search results do not carry {code} in {P_IATA} ({ids})"
        return None

    def country_ok(code: str, entity: Mapping[str, Any], expected: str) -> bool:
        isos = sorted({countries.get(q) or f"?{q}" for q in entity["claims"][P_COUNTRY]})
        if expected in isos:
            if len(isos) > 1:
                report.notes.append(f"{code}: several current countries: {', '.join(isos)}")
            return True
        found = ", ".join(isos) if isos else "none"
        report.excluded[code] = f"country {expected} not confirmed (Wikidata: {found})"
        return False

    places: list[dict[str, Any]] = []
    airport_by_code: dict[str, dict[str, Any]] = {}

    for spec in selection.airports:
        code = spec.code
        carrying = with_code(code)
        if carrying is None:
            continue
        airports = [e for e in carrying if is_airport(e)]
        if not airports:
            seen = sorted({c for e in carrying for c in e["claims"][P_INSTANCE_OF]}, key=_qid_key)
            report.unknown_classes[code] = seen
            ids = ", ".join(e["id"] for e in carrying)
            report.excluded[code] = (
                f"no item carrying {code} has an accepted airport class ({P_INSTANCE_OF}; {ids})"
            )
            continue
        # Confirmed closed airports leave before the ambiguity check (IST, UIO).
        open_airports = []
        for item in airports:
            status = closure_status(item, day)
            if status.state == "closed":
                report.closed.append(
                    f"{code}: {item['id']} ({_entity_name(item)}): {status.detail} "
                    f"— closed on or before {report.as_of}"
                )
                continue
            if status.state in ("future", "doubtful"):
                report.closure_notes.append(
                    f"{code}: {item['id']} ({_entity_name(item)}) kept: {status.detail}"
                )
            open_airports.append(item)
        if not open_airports:
            ids = ", ".join(e["id"] for e in airports)
            report.excluded[code] = f"every airport item carrying {code} is closed ({ids})"
            continue
        if len(open_airports) > 1:
            ids = ", ".join(e["id"] for e in open_airports)
            report.excluded[code] = f"ambiguous: several airport items carry {code} ({ids})"
            continue
        [entity] = open_airports
        if not country_ok(code, entity, spec.country):
            continue
        place = _place(entity, code, "airport", spec.country, spec.region, report)
        place["category"] = spec.category
        place["swiss_departure"] = spec.swiss_tier
        place["swiss_offered"] = spec.swiss_offered
        place["city_code"] = None
        airport_by_code[code] = place
        places.append(place)

    for city in selection.cities:
        code = city.code
        carrying = with_code(code)
        if carrying is None:
            continue
        cities = [e for e in carrying if not is_airport(e)]
        if not cities:
            ids = ", ".join(e["id"] for e in carrying)
            report.excluded[code] = f"only airport items carry {code} ({ids})"
            continue
        if len(cities) > 1:
            ids = ", ".join(e["id"] for e in cities)
            report.excluded[code] = f"ambiguous: several non-airport items carry {code} ({ids})"
            continue
        [entity] = cities
        if not country_ok(code, entity, city.country):
            continue
        linked: list[str] = []
        for airport_code in city.airports:
            airport = airport_by_code.get(airport_code)
            if airport is None:
                report.link_issues.append(f"{code} → {airport_code}: airport not confirmed")
                continue
            served = entities[airport["qid"]]["claims"][P_SERVED]
            if entity["id"] not in served:
                report.link_issues.append(
                    f"{code} → {airport_code}: {P_SERVED} of {airport['qid']} does not name "
                    f"{entity['id']} ({', '.join(served) or f'no {P_SERVED}'})"
                )
                continue
            linked.append(airport_code)
        if not linked:
            report.excluded[code] = f"no listed airport confirmed and linked ({P_SERVED})"
            continue
        place = _place(entity, code, "city", city.country, city.region, report)
        place["category"] = "destination_city"
        place["airports"] = sorted(linked)
        place["swiss_departure"] = None
        place["swiss_offered"] = False
        place["flight_search_compatibility"] = "unverified"
        for airport_code in linked:
            airport_by_code[airport_code]["city_code"] = code
        places.append(place)

    places.sort(key=lambda p: p["code"])
    _check_output(places, selection)
    if manual is not None:
        apply_manual(places, manual, report, project_aliases)
    report.confirmed = [p["code"] for p in places]
    offered = {a.code for a in selection.airports if a.swiss_offered}
    report.swiss_offered = [
        f"{p['code']} (country {p['country']})"
        for spec in selection.airports
        for p in places
        if p["code"] == spec.code and spec.code in offered
    ]
    report.coverage = coverage(selection, report.confirmed)
    catalog = {
        "schema_version": PLACES_SCHEMA,
        "as_of": report.as_of,
        "source": {
            **SOURCE,
            "candidates_retrieved_at": snapshot["candidates_retrieved_at"],
            "retrieved_at": snapshot["retrieved_at"],
            "snapshot": "data/places/wikidata_snapshot.json",
            "regions": "UN M49 macro-regions (Americas split), assigned in selection.json",
        },
        "languages": list(LANGUAGES),
        "regions": list(REGIONS),
        "countries": _countries(places, entities, country_items, selection, report),
        "places": places,
    }
    if manual is not None:
        catalog["source"]["manual"] = {
            "file": MANUAL_FILE_LABEL,
            "approved_by": manual.approved_by,
            "approved_at": manual.approved_at,
            "content_sha256": manual.content_sha256(),
            "note": "manually approved names and search aliases of the project; not Wikidata",
        }
    return catalog, report


COUNTRY_PRIORITY = {"P297": 0, P_INTENDED_SUBJECT: 1}  # own current P297 before P8327


def _countries(
    places: Sequence[Mapping[str, Any]],
    entities: Mapping[str, Mapping[str, Any]],
    country_items: Mapping[str, Mapping[str, Any]],
    selection: Selection,
    report: Report,
) -> list[dict[str, Any]]:
    """Countries of the confirmed places: one entry per ISO code, sorted by ISO code.

    Candidates for a code are only the P17 items of confirmed places with that code
    (never other countries of the snapshot). Among several: an own current P297 first,
    then a code through P8327, then the lower numeric QID. Every P8327 country among the
    candidates is reported, chosen or not, and so is every choice among several items.
    """
    candidates: dict[str, set[str]] = {}
    for place in places:
        for qid in entities[place["qid"]]["claims"][P_COUNTRY]:
            if country_items[qid].get("iso2") == place["country"]:
                candidates.setdefault(place["country"], set()).add(qid)

    def priority(qid: str) -> tuple[int, int, str]:
        source = country_items[qid].get("iso2_source")
        return (COUNTRY_PRIORITY.get(source, 2), *_qid_key(qid))

    def described(qid: str) -> str:
        source = country_items[qid].get("iso2_source")
        how = "own P297" if source == "P297" else f"through {source}"
        return f"{qid} ({_entity_name(country_items[qid])}, {how})"

    result = []
    for iso in sorted({p["country"] for p in places}):
        ordered = sorted(candidates[iso], key=priority)
        qid, item = ordered[0], country_items[ordered[0]]
        for other in ordered:
            if country_items[other].get("iso2_source") != P_INTENDED_SUBJECT:
                continue
            via = country_items[other]["iso2_via"]
            chosen = "" if other == qid else f"; not chosen, the catalog uses {qid}"
            report.countries_via.append(
                f"{iso}: {other} ({_entity_name(country_items[other])}) has only a deprecated "
                f"{P_ISO2} {iso}; code taken through {P_INTENDED_SUBJECT} from {via['qid']} "
                f"({via['iso2']}){chosen}"
            )
        if len(ordered) > 1:
            rule = (
                "own current P297 before P8327"
                if priority(ordered[0])[0] != priority(ordered[1])[0]
                else "same source: lower QID"
            )
            report.country_choices.append(
                f"{iso}: several P17 items of confirmed places: "
                + ", ".join(described(q) for q in ordered)
                + f"; the catalog uses {qid} ({rule})"
            )
        labels = item.get("labels") or {}
        names = {lang: labels[lang] for lang in LANGUAGES if lang in labels}
        missing = [lang for lang in LANGUAGES if lang not in names]
        if missing:
            report.missing_labels[f"country {iso}"] = missing
            if item.get("mul_label"):
                report.mul_only[f"country {iso}"] = item["mul_label"]
        result.append({"iso2": iso, "qid": qid, "region": selection.countries[iso], "names": names})
    return result


@dataclass(frozen=True)
class Coverage:
    places: dict[str, dict[str, int]]  # region -> {"airports": n, "cities": n}
    covered: dict[str, list[str]]  # region -> countries with at least one place
    uncovered: dict[str, list[str]]  # region -> reference countries without any place


def coverage(selection: Selection, codes: Iterable[str] | None = None) -> Coverage:
    """Places and countries per region: the whole selection, or only ``codes``."""
    wanted = set(selection.codes if codes is None else codes)
    places = {region: {"airports": 0, "cities": 0} for region in REGIONS}
    covered: dict[str, set[str]] = {region: set() for region in REGIONS}
    # Places count in their own region (Tahiti: Oceania); a country counts in its region.
    for airport in selection.airports:
        if airport.code in wanted:
            places[airport.region]["airports"] += 1
            covered[selection.countries[airport.country]].add(airport.country)
    for city in selection.cities:
        if city.code in wanted:
            places[city.region]["cities"] += 1
            covered[selection.countries[city.country]].add(city.country)
    uncovered = {
        region: sorted(
            iso
            for iso, r in selection.countries.items()
            if r == region and iso not in {c for cs in covered.values() for c in cs}
        )
        for region in REGIONS
    }
    return Coverage(places, {r: sorted(c) for r, c in covered.items()}, uncovered)


def render_coverage(cov: Coverage, notes: Mapping[str, str]) -> list[str]:
    lines = ["| Region | Airports | Cities | Countries covered | Countries not covered |"]
    lines.append("|---|---|---|---|---|")
    for region in REGIONS:
        lines.append(
            f"| {region} | {cov.places[region]['airports']} | {cov.places[region]['cities']} "
            f"| {len(cov.covered[region])} | {len(cov.uncovered[region])} |"
        )
    lines.append("")
    for region in REGIONS:
        lines.append(f"- {region} covered: {', '.join(cov.covered[region]) or 'none'}")
        lines.append(f"- {region} not covered: {', '.join(cov.uncovered[region]) or 'none'}")
    for iso, note in sorted(notes.items()):
        lines.append(f"- note {iso}: {note}")
    return lines


def _place(
    entity: Mapping[str, Any], code: str, kind: str, country: str, region: str, report: Report
) -> dict[str, Any]:
    names = {lang: entity["labels"][lang] for lang in LANGUAGES if lang in entity["labels"]}
    missing = [lang for lang in LANGUAGES if lang not in names]
    if missing:
        report.missing_labels[code] = missing
        if entity.get("mul_label"):
            report.mul_only[code] = entity["mul_label"]
    other = sorted(c for c in entity["claims"][P_IATA] if c != code)
    if other:
        report.other_codes[code] = other
    if entity.get("redirected_from"):
        report.notes.append(f"{code}: {entity['redirected_from']} redirects to {entity['id']}")
    return {
        "code": code,
        "kind": kind,
        "qid": entity["id"],
        "revision": entity.get("lastrevid"),
        "country": country,
        "region": region,
        "names": names,
        "aliases": {lang: list(v) for lang, v in sorted(entity["aliases"].items()) if v},
    }


def _check_output(places: Iterable[Mapping[str, Any]], selection: Selection) -> None:
    counts: dict[str, int] = {}
    for place in places:
        for key in (place["code"], place["qid"]):
            counts[key] = counts.get(key, 0) + 1
    duplicates = sorted(key for key, n in counts.items() if n > 1)
    if duplicates:
        raise SelectionError(f"duplicate codes or QIDs in output: {', '.join(duplicates)}")
    unselected = sorted(p["code"] for p in places if p["code"] not in selection.codes)
    if unselected:  # pragma: no cover - places are built from the selection only
        raise SelectionError(f"codes outside the selection: {', '.join(unselected)}")


def render_report(report: Report, snapshot: Mapping[str, Any]) -> str:
    lines = [
        "# Places extraction report",
        "",
        f"Source: Wikidata (CC0 1.0); candidates retrieved {snapshot['candidates_retrieved_at']}, "
        f"details retrieved {snapshot['retrieved_at']}; {snapshot['requests']['count']} "
        f"requests, {snapshot['requests']['bytes']} bytes.",
        f"Closures judged as of {report.as_of} (--as-of).",
        "",
        f"## Confirmed ({len(report.confirmed)})",
        "",
        ", ".join(report.confirmed) or "none",
        "",
        "## Swiss airports offered for departure (in this order)",
        "",
    ]
    lines += [f"- {entry}" for entry in report.swiss_offered] or ["none"]
    lines += ["", f"## Not included ({len(report.excluded)})", ""]
    lines += [f"- {code}: {reason}" for code, reason in sorted(report.excluded.items())] or ["none"]
    lines += ["", "## Closed airport items left out (before the ambiguity check)", ""]
    lines += [f"- {entry}" for entry in sorted(report.closed)] or ["none"]
    lines += ["", "## Closure dates not applied (future or doubtful; item kept)", ""]
    lines += [f"- {entry}" for entry in sorted(report.closure_notes)] or ["none"]
    lines += ["", f"## Country codes through {P_INTENDED_SUBJECT} (deprecated {P_ISO2})", ""]
    lines += [f"- {entry}" for entry in sorted(report.countries_via)] or ["none"]
    lines += ["", "## Countries with several Wikidata items for one ISO code", ""]
    lines += [f"- {entry}" for entry in sorted(report.country_choices)] or ["none"]
    if report.coverage is not None:
        lines += ["", "## Coverage of the confirmed places", ""]
        lines += render_coverage(report.coverage, report.country_notes)
    lines += ["", "## Missing translations (fill in manually; no automatic fallback)", ""]
    lines += [
        f"- {code}: {', '.join(langs)}"
        + (f" (Wikidata 'mul' label: {report.mul_only[code]})" if code in report.mul_only else "")
        for code, langs in sorted(report.missing_labels.items())
    ] or ["none"]
    if report.manual is not None:
        lines += [
            "",
            f"## Manual names and search aliases ({MANUAL_FILE_LABEL}; project-approved, "
            "not Wikidata)",
            "",
        ]
        lines += [f"- {entry}" for entry in report.manual] or ["none"]
    lines += ["", "## Other IATA codes on the same item (not offered as separate places)", ""]
    lines += [
        f"- {code}: {', '.join(codes)}" for code, codes in sorted(report.other_codes.items())
    ] or ["none"]
    lines += ["", "## City ↔ airport links not confirmed", ""]
    lines += [f"- {issue}" for issue in sorted(report.link_issues)] or ["none"]
    lines += ["", "## Unaccepted P31 classes (review airport_classes)", ""]
    lines += [
        f"- {code}: {', '.join(qids) or 'none'}"
        for code, qids in sorted(report.unknown_classes.items())
    ] or ["none"]
    lines += ["", "## Notes", ""]
    lines += [f"- {note}" for note in sorted(set(report.notes))] or ["none"]
    return "\n".join(lines) + "\n"


def describe_candidates(candidates: Mapping[str, Any]) -> list[str]:
    """Human summary of phase 1 and the exact phase 2 plan."""
    plan = plan_details(candidates)
    pages = candidates["pages"]
    lines = [
        f"Phase 1: {candidates['requests']['count']} requests, "
        f"{candidates['requests']['bytes']} bytes, retrieved {candidates['retrieved_at']}.",
        "",
        "Candidates per code (QID: page length in bytes):",
    ]
    for code, qids in sorted(candidates["searches"].items()):
        found = ", ".join(f"{q}: {pages[q]['length']}" for q in qids) or "none"
        lines.append(f"  {code}: {found}")
    if candidates["missing"]:
        lines.append(f"Missing items: {', '.join(candidates['missing'])}")
    if candidates["redirects"]:
        lines.append(
            "Redirects: " + ", ".join(f"{a} -> {b}" for a, b in candidates["redirects"].items())
        )
    known = plan.requests()
    total_small = sum(pages[q]["length"] for batch in plan.claim_batches for q in batch)
    lines += [
        "",
        f"Phase 2 plan: {len(known)} requests known now "
        f"({len(plan.label_batches)} label batches, {len(plan.claim_batches)} claim batches "
        f"covering {total_small} bytes of item pages, {len(plan.large)} large items x "
        f"{len(KEPT_CLAIMS)} properties), then per distinct country one {P_ISO2} request "
        f"and its labels ({BATCH_SIZE} countries per labels request).",
        f"Large items (> {LARGE_PAGE_BYTES} bytes): {', '.join(plan.large) or 'none'}",
        f"Estimated phase 2 download (approximation from page sizes, not a guaranteed "
        f"maximum): {estimate_details_bytes(candidates, plan)} bytes; default limit "
        f"{MAX_TOTAL_BYTES} bytes per run (--max-total-mb).",
        "",
        *[render(params) for params in known],
    ]
    return lines


# --- helpers / CLI -----------------------------------------------------------------------------


def dump_json(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def write_text(path: Path, text: str) -> None:
    """Atomic write: a temporary file in the same folder, then a rename over ``path``.

    A failure leaves the previous file intact (and removes the temporary file).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


# What each command expects to read: a human name and the usual file name.
EXPECTED_FILES = {
    "candidates": ("a phase 1 candidates file", "wikidata_candidates.json"),
    "snapshot": ("a phase 2 snapshot", "wikidata_snapshot.json"),
}


def file_kind(data: object) -> str:
    """What a data file of this script is, judged by its content (for clear errors)."""
    if not isinstance(data, dict):
        return "not a JSON object"
    kind = data.get("kind")
    if kind == CHECKPOINT_KIND:
        return "an incomplete phase 1 checkpoint"
    if kind == PHASE2_CHECKPOINT_KIND:
        return "an incomplete phase 2 checkpoint"
    if kind == UPGRADE_CHECKPOINT_KIND:
        return "an incomplete upgrade checkpoint"
    if kind == MANUAL_KIND:
        return "a manual names file"
    if kind is not None:
        return f"a file of unknown kind {str(kind)[:40]!r}"
    if "entities" in data and "countries" in data:
        return "a phase 2 snapshot"
    if "pages" in data and "searches" in data:
        return "a phase 1 candidates file"
    if "places" in data:
        return "a places catalog"
    if "swiss_departure" in data or "destinations" in data:
        return "a selection file"
    return "an unrecognised JSON file"


def require_file(data: object, expected: str, path: Path) -> dict[str, Any]:
    """``data`` if it is the expected kind of file, else a clear ``SelectionError``."""
    want, usual = EXPECTED_FILES[expected]
    got = file_kind(data)
    if got != want or not isinstance(data, dict):
        raise SelectionError(f"{path.name}: expected {want} ({usual}), got {got}")
    if expected == "snapshot" and data.get("schema_version") == LEGACY_SNAPSHOT_SCHEMA:
        raise SelectionError(
            f"{path.name}: this phase 2 snapshot has schema {LEGACY_SNAPSHOT_SCHEMA}; "
            f"run upgrade-snapshot to bring it to schema {SNAPSHOT_SCHEMA}"
        )
    return data


def read_expected(path: Path, expected: str) -> dict[str, Any]:
    """Read ``path`` and check it is the expected kind of file (no KeyError later)."""
    want, usual = EXPECTED_FILES[expected]
    try:
        data = read_json(path)
    except FileNotFoundError as exc:
        raise SelectionError(f"{path.name} not found: expected {want} ({usual})") from exc
    except (UnicodeDecodeError, ValueError) as exc:
        raise SelectionError(f"{path.name} is not valid JSON: expected {want} ({usual})") from exc
    return require_file(data, expected, path)


def verify_snapshot(
    snapshot: Mapping[str, Any], candidates: Mapping[str, Any], candidates_sha: str
) -> None:
    """A snapshot is complete and was made from exactly these candidates (SHA-256)."""
    check_snapshot(snapshot, candidates)
    if snapshot.get("candidates_sha256") != candidates_sha:
        raise FetchError(
            "snapshot was made from another wikidata_candidates.json (SHA-256 differs)"
        )


def _read_back(path: Path) -> bytes:
    """The bytes of a just written file (a separate function so tests can damage it)."""
    return path.read_bytes()


def write_verified_snapshot(
    path: Path, text: str, candidates: Mapping[str, Any], candidates_sha: str
) -> None:
    """Write the snapshot only if the written file checks out.

    The text goes to a temporary file in the same folder, which is read back and
    checked: valid JSON, a phase 2 snapshot, complete for the current candidates,
    the same candidates SHA-256, and byte for byte what was prepared. Only then it
    replaces ``path`` (``os.replace``). On any failure the existing snapshot (if any)
    is left as it was, the temporary file is removed and ``FetchError`` is raised.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    prepared = text.encode("utf-8")
    try:
        with temporary.open("wb") as handle:
            handle.write(prepared)
            handle.flush()
            os.fsync(handle.fileno())
        raw = _read_back(temporary)
        try:
            written = json.loads(raw.decode("utf-8"))
            require_file(written, "snapshot", path)
            verify_snapshot(written, candidates, candidates_sha)
        except (UnicodeDecodeError, ValueError, SelectionError, FetchError) as exc:
            raise FetchError(f"{path.name} not written (checkpoint kept): {exc}") from exc
        if raw != prepared:
            raise FetchError(
                f"{path.name} not written (checkpoint kept): the file read back differs "
                "from what was prepared"
            )
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _check_places_text(text: str, as_of: str) -> None:
    data = json.loads(text)
    if file_kind(data) != "a places catalog" or data.get("schema_version") != PLACES_SCHEMA:
        raise ValueError("not a places catalog of the current schema")
    if data.get("as_of") != as_of or not isinstance(data.get("places"), list):
        raise ValueError("places catalog without its as-of date or places")


def _check_report_text(text: str, as_of: str) -> None:
    if not text.startswith("# Places extraction report\n") or as_of not in text:
        raise ValueError("not a complete extraction report")


class BuildOutputError(FetchError):
    """places.json and the report could not be written as a pair (the message says
    exactly which file is in which state)."""


def _create_temporary(path: Path, data: bytes, suffix: str, created: list[Path]) -> Path:
    """A new file next to ``path`` holding ``data`` (fsynced). Never overwrites anything:
    an existing file of that name is an error. Recorded in ``created`` for clean-up."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{suffix}")
    with temporary.open("xb") as handle:  # "x": refuses an existing file
        created.append(temporary)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return temporary


def _remove_created(created: Sequence[Path], keep: Path | None = None) -> None:
    """Remove the temporary files this build created (never the outputs themselves)."""
    for temporary in created:
        if temporary != keep and temporary.exists():
            temporary.unlink()


def write_build_outputs(
    places_path: Path, places_text: str, report_path: Path, report_text: str, as_of: str
) -> None:
    """Write places.json and the report as a pair, as reliably as two files allow.

    Two ``os.replace`` calls are not one transaction, so this is not atomic across both
    files; instead:

    1. Both texts are checked, written to new temporary files, read back and checked
       again, and the previous places.json is copied byte for byte to a temporary file
       (and read back). Any failure here: nothing was replaced, both files unchanged.
    2. places.json is replaced, then the report. If the report cannot be replaced, the
       previous places.json is put back from its byte copy (or the new one removed if
       there was none) and checked byte for byte.
    3. If putting it back fails too, ``BuildOutputError`` says so explicitly: which file
       is new, which is old, and where the previous places.json bytes are kept.

    Temporary files are created exclusively (never over an existing file) and only
    the ones created here are removed.
    """
    created: list[Path] = []
    before = "nothing was replaced; "
    unchanged = f"{places_path.name} and {report_path.name} are unchanged"
    previous: bytes | None = None
    saved: Path | None = None
    try:
        prepared = []
        for path, text, check in (
            (places_path, places_text, _check_places_text),
            (report_path, report_text, _check_report_text),
        ):
            check(text, as_of)
            data = text.encode("utf-8")
            temporary = _create_temporary(path, data, "tmp", created)
            raw = _read_back(temporary)
            if raw != data:
                raise ValueError(f"{path.name}: the file read back differs from the prepared text")
            check(raw.decode("utf-8"), as_of)
            prepared.append(temporary)
        if places_path.exists():
            previous = places_path.read_bytes()
            saved = _create_temporary(places_path, previous, "previous", created)
            if _read_back(saved) != previous:
                raise ValueError(f"the copy of the previous {places_path.name} differs")
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        _remove_created(created)
        raise BuildOutputError(f"build outputs not written: {before}{unchanged}: {exc}") from exc
    new_places, new_report = prepared
    try:
        os.replace(new_places, places_path)
    except OSError as exc:  # os.replace leaves the destination as it was
        _remove_created(created)
        raise BuildOutputError(f"build outputs not written: {before}{unchanged}: {exc}") from exc
    try:
        os.replace(new_report, report_path)
    except OSError as exc:
        try:
            if saved is None:
                places_path.unlink()
                restored = not places_path.exists()
            else:
                os.replace(saved, places_path)
                restored = places_path.read_bytes() == previous
            if not restored:
                raise OSError(f"the restored {places_path.name} differs from the previous one")
        except OSError as restore_exc:
            _remove_created(created, keep=saved)
            if saved is None:
                how = f"there was no previous {places_path.name}; delete the new one by hand"
            else:
                how = (
                    f"the previous {places_path.name} is kept byte for byte at {saved}; "
                    f"rename it to {places_path.name} by hand"
                )
            raise BuildOutputError(
                f"INCONSISTENT build outputs: {report_path.name} could not be replaced "
                f"({exc}) and restoring {places_path.name} failed ({restore_exc}). "
                f"State: {places_path.name} is the NEW version (as of {as_of}); "
                f"{report_path.name} is the PREVIOUS version (unchanged); {how}."
            ) from exc
        _remove_created(created)
        state = "removed (there was none before)" if saved is None else "restored byte for byte"
        raise BuildOutputError(
            f"build outputs not written: {report_path.name} could not be replaced ({exc}); "
            f"{places_path.name} {state} and checked; {report_path.name} unchanged"
        ) from exc
    _remove_created(created)


def _check_version(data: Mapping[str, Any], what: str, expected: int) -> None:
    found = data.get("schema_version")
    if what == "snapshot" and found == LEGACY_SNAPSHOT_SCHEMA:
        raise SelectionError("snapshot has schema 3; run upgrade-snapshot to bring it to schema 4")
    if found != expected:
        raise SelectionError(f"unsupported {what} schema_version")


def _chunks(items: Sequence[str], size: int) -> Iterable[list[str]]:
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


def _timestamp(now: datetime) -> str:
    return now.astimezone(UTC).replace(microsecond=0).isoformat()


def _qid_key(qid: str) -> tuple[int, str]:
    return (int(qid[1:]), qid) if _QID.match(qid) else (sys.maxsize, qid)


def _sort_value(value: str) -> tuple[int, int, str]:
    return (0, *_qid_key(value)) if _QID.match(value) else (1, 0, value)


def _http_client(user_agent: str) -> httpx.Client:
    headers = {"User-Agent": user_agent, "Accept": "application/json"}
    return httpx.Client(headers=headers, timeout=30.0, follow_redirects=False)


def write_diagnostics(
    phase: str, client: WikidataClient, started: datetime, failure: BaseException | None
) -> bool:
    """Append this run to ``fetch_diagnostics.json`` if limits were hit or the run failed.

    Contents: status codes, limit headers, waits and attempts, the User-Agent and the
    error message — never response bodies, cookies or tokens. Earlier runs are kept:
    the file is a list of runs (an older single-run file becomes its first entry; an
    unreadable file is left untouched and this run goes to a new, dated file).
    """
    if not client.diagnostics and failure is None:
        return False
    run = {
        "phase": phase,
        "started_at": _timestamp(started),
        "finished_at": _timestamp(datetime.now(UTC)),
        "user_agent": client.user_agent,
        "result": "failed" if failure is not None else "completed",
        "failure": f"{type(failure).__name__}: {failure}" if failure is not None else None,
        "requests": {
            "http": client.log.count,
            "logical": client.log.calls,
            "bytes": client.log.bytes,
            "network_failures": client.log.network_failures,
        },
        "events": client.diagnostics,
    }
    _append_diagnostics_run(run, started)
    return True


def _append_diagnostics_run(run: Mapping[str, Any], started: datetime) -> None:
    target = DIAGNOSTICS
    runs: list[Any] = []
    if DIAGNOSTICS.exists():
        try:
            existing = json.loads(DIAGNOSTICS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        if isinstance(existing, dict) and isinstance(existing.get("runs"), list):
            runs = list(existing["runs"])
        elif isinstance(existing, dict) and "phase" in existing:
            runs = [existing]  # the single-run format written before
        else:
            stamp = started.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
            target = DIAGNOSTICS.with_name(f"{DIAGNOSTICS.stem}.{stamp}{DIAGNOSTICS.suffix}")
    runs.append(dict(run))
    write_text(target, dump_json({"runs": runs}))


def _run_network(
    phase: str, user_agent: str, run: Callable[[WikidataClient], Any], **limits: int
) -> Any:
    started = datetime.now(UTC)
    with _http_client(user_agent) as http:
        client = WikidataClient(http, **limits)
        try:
            result = run(client)
        except BaseException as exc:
            if write_diagnostics(phase, client, started, exc):
                print(f"Stopped; diagnostics -> {DIAGNOSTICS}", file=sys.stderr)
            raise
        if write_diagnostics(phase, client, started, None):
            print(f"Limits were hit; diagnostics -> {DIAGNOSTICS}")
        print(f"{client.log.count} HTTP requests, {client.log.bytes} bytes")
        return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    plan_cmd = sub.add_parser("plan", help="print the phase 1 requests (offline)")
    plan_cmd.add_argument("--contact-url", help="show the User-Agent with this contact URL")
    contact_help = (
        "public GitHub URL put in the User-Agent (required): https://github.com/<username> "
        "or https://github.com/<username>/<repository>"
    )
    phase1 = sub.add_parser("fetch-candidates", help="phase 1 (network): searches, page sizes")
    phase1.add_argument("--confirm-network", action="store_true", required=True)
    phase1.add_argument("--contact-url", required=True, help=contact_help)
    sub.add_parser("plan-details", help="print the phase 2 plan from the candidates (offline)")
    phase2 = sub.add_parser("fetch-details", help="phase 2 (network): labels, claims, countries")
    phase2.add_argument("--confirm-network", action="store_true", required=True)
    phase2.add_argument("--contact-url", required=True, help=contact_help)
    phase2.add_argument(
        "--max-total-mb",
        type=int,
        default=MAX_TOTAL_BYTES // 1_000_000,
        help=(
            "download limit in MB for this run of phase 2 (not cumulative over resumed "
            "runs; the checkpoint keeps the bytes actually received). Checked against "
            "the estimate before the first request and against the measured answers"
        ),
    )
    sub.add_parser(
        "plan-upgrade", help="print the upgrade-snapshot requests for a schema 3 snapshot (offline)"
    )
    upgrade = sub.add_parser(
        "upgrade-snapshot",
        help="(network) bring a schema 3 snapshot to schema 4: P297 with P8327, closure dates",
    )
    upgrade.add_argument("--confirm-network", action="store_true", required=True)
    upgrade.add_argument("--contact-url", required=True, help=contact_help)
    restore = sub.add_parser(
        "restore-snapshot", help="(offline) put a verified schema 3 backup back in place"
    )
    restore.add_argument("--backup", required=True, help="wikidata_snapshot.v3-<12 hex>.json")
    restore.add_argument("--backup-sha256", help="expected full SHA-256 of the backup")
    restore.add_argument(
        "--replace-sha256",
        help="SHA-256 of the current snapshot, to replace a file not upgraded from the backup",
    )
    build_cmd = sub.add_parser("build", help="build places.json and the report (offline)")
    build_cmd.add_argument(
        "--as-of",
        help="date YYYY-MM-DD on which closures are judged (default: today, UTC); "
        "recorded in places.json",
    )
    sub.add_parser("coverage", help="airports, cities and countries per region (offline)")
    args = parser.parse_args(argv)

    selection = load_selection()
    if args.command == "coverage":
        cov = coverage(selection)
        print(f"{len(selection.airports)} airports, {len(selection.cities)} cities (candidates)")
        print(*render_coverage(cov, selection.country_notes), sep="\n")
        return 0
    if args.command == "plan":
        requests = plan_candidates(selection)
        print(f"Phase 1: {len(requests)} searches, then page info for the candidates")
        agent = (
            build_user_agent(args.contact_url)
            if args.contact_url
            else f"{CLIENT_NAME}/{CLIENT_VERSION} (<--contact-url>; {PROJECT_CONTACT_EMAIL}; "
            f"{USER_AGENT_PURPOSE}) httpx/{httpx.__version__}"
        )
        print(f"({BATCH_SIZE} per request). User-Agent: {agent}")
        print(f"Pause between requests: {REQUEST_DELAY_SECONDS} s; no parallel requests.")
        print(
            "429/503/maxlag: Retry-After honoured "
            f"(else backoff from {BACKOFF_START_SECONDS:g} s), "
            f"at most {MAX_RETRIES} retries per request."
        )
        print(*(render(params) for params in requests), sep="\n")
        return 0
    if args.command == "fetch-candidates":
        agent = build_user_agent(args.contact_url)
        sha = selection_sha256(SELECTION)
        if CHECKPOINT.exists():
            saved = load_checkpoint(CHECKPOINT, selection, sha)  # refuses a foreign one
            print(
                f"Resuming phase 1: {len(saved['searches'])} of {len(selection.codes)} codes "
                f"already searched (checkpoint {CHECKPOINT.name})."
            )
        candidates = _run_network(
            "fetch-candidates",
            agent,
            lambda client: fetch_candidates(
                selection,
                client,
                datetime.now(UTC),
                checkpoint_path=CHECKPOINT,
                selection_sha=sha,
            ),
        )
        write_text(CANDIDATES, dump_json(candidates))  # complete: every code, every page
        CHECKPOINT.unlink(missing_ok=True)  # superseded by the complete candidates file
        print(*describe_candidates(candidates), sep="\n")
        return 0
    if args.command == "plan-details":
        print(*describe_candidates(read_expected(CANDIDATES, "candidates")), sep="\n")
        return 0
    if args.command == "fetch-details":
        agent = build_user_agent(args.contact_url)
        candidates = read_expected(CANDIDATES, "candidates")
        candidates_sha = file_sha256(CANDIDATES)
        plan = plan_details(candidates)
        if DETAILS_CHECKPOINT.exists():
            saved = load_details_checkpoint(DETAILS_CHECKPOINT, plan, candidates_sha)
            finished = {unit: len(values) for unit, values in saved["done"].items()}
            print(f"Resuming phase 2 from {DETAILS_CHECKPOINT.name}: {finished} units done.")
        snapshot = _run_network(
            "fetch-details",
            agent,
            lambda client: fetch_details(
                candidates,
                client,
                datetime.now(UTC),
                checkpoint_path=DETAILS_CHECKPOINT,
                candidates_sha=candidates_sha,
            ),
            max_total_bytes=args.max_total_mb * 1_000_000,
        )
        # Written to a temporary file, read back and checked, and only then put in place.
        write_verified_snapshot(SNAPSHOT, dump_json(snapshot), candidates, candidates_sha)
        DETAILS_CHECKPOINT.unlink(missing_ok=True)  # only after a complete, checked snapshot
        print(f"-> {SNAPSHOT}")
        return 0
    if args.command in ("plan-upgrade", "upgrade-snapshot"):
        return _upgrade_command(args)
    if args.command == "restore-snapshot":
        return _restore_command(args)
    # build: only from a complete snapshot of exactly the current candidates; every check
    # comes before any file is written, so a refused build leaves places.json as it was.
    as_of = parse_as_of(args.as_of) if args.as_of else datetime.now(UTC).date()
    snapshot = read_expected(SNAPSHOT, "snapshot")
    candidates = read_expected(CANDIDATES, "candidates")
    verify_snapshot(snapshot, candidates, file_sha256(CANDIDATES))
    manual = load_manual(MANUAL_NAMES)  # required: refuses a missing or invalid file
    project_aliases = load_project_search_aliases()
    catalog, report = build(selection, snapshot, as_of, manual, project_aliases)
    write_build_outputs(
        PLACES, dump_json(catalog), REPORT, render_report(report, snapshot), report.as_of
    )
    print(
        f"{len(report.confirmed)} confirmed, {len(report.excluded)} not included, "
        f"as of {report.as_of} -> {PLACES}"
    )
    return 0


_BACKUP_NAME = re.compile(r"^wikidata_snapshot\.v3-([0-9a-f]{12})\.json$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _backup_path(source_sha: str) -> Path:
    return SNAPSHOT.with_name(f"{SNAPSHOT.stem}.v{LEGACY_SNAPSHOT_SCHEMA}-{source_sha[:12]}.json")


def _restore_hint(source_sha: str, current_sha: str | None = None) -> str:
    """Where the verified schema 3 source is, and the exact command to go back to it."""
    command = (
        f"python scripts/places/extract.py restore-snapshot --backup "
        f"{_backup_path(source_sha).name} --backup-sha256 {source_sha}"
    )
    if current_sha is not None:
        command += f" --replace-sha256 {current_sha}"
    return (
        f"The schema 3 source is kept at {_backup_path(source_sha)} (SHA-256 {source_sha}); "
        f"to return to it safely (checked, never automatic): {command}"
    )


def _write_new_file(path: Path, data: bytes) -> None:
    """Create ``path`` with ``data``; never replaces an existing file (FileExistsError).

    The bytes go to a temporary file first (fsynced) and are then hard-linked to
    ``path``, so ``path`` is either absent or complete.
    """
    created: list[Path] = []
    try:
        temporary = _create_temporary(path, data, "new", created)
        os.link(temporary, path)
    finally:
        _remove_created(created)


def _read_json_or_none(path: Path) -> Any:
    try:
        return json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None


def _checkpoint_source_sha() -> str | None:
    state = _read_json_or_none(UPGRADE_CHECKPOINT)
    sha = state.get("source_sha256") if isinstance(state, dict) else None
    return sha if isinstance(sha, str) and _SHA256.match(sha) else None


def _upgrade_source_sha(snapshot: object) -> str | None:
    upgrade = snapshot.get("upgrade") if isinstance(snapshot, dict) else None
    sha = upgrade.get("source_sha256") if isinstance(upgrade, dict) else None
    return sha if isinstance(sha, str) and _SHA256.match(sha) else None


def _read_legacy_snapshot(path: Path) -> tuple[dict[str, Any], str]:
    """The schema 3 snapshot and its exact text (for the backup), or a clear error.

    A schema 4 snapshot is never upgraded again: the error says whether an upgrade
    checkpoint is left over (stale), whether the snapshot checks out, and where the
    schema 3 source is kept.
    """
    try:
        text = path.read_bytes().decode("utf-8")
        data = json.loads(text)
    except FileNotFoundError as exc:
        raise SelectionError(f"{path.name} not found: nothing to upgrade") from exc
    except (UnicodeDecodeError, ValueError) as exc:
        raise SelectionError(f"{path.name} is not valid JSON; not touched") from exc
    if file_kind(data) != EXPECTED_FILES["snapshot"][0]:
        raise SelectionError(f"{path.name}: expected a phase 2 snapshot, got {file_kind(data)}")
    if data.get("schema_version") == SNAPSHOT_SCHEMA:
        raise SelectionError(_schema4_message(path, data))
    if data.get("schema_version") != LEGACY_SNAPSHOT_SCHEMA:
        raise SelectionError(f"{path.name}: only a schema {LEGACY_SNAPSHOT_SCHEMA} snapshot")
    return data, text


def _schema4_message(path: Path, snapshot: Mapping[str, Any]) -> str:
    try:
        candidates = read_expected(CANDIDATES, "candidates")
        verify_snapshot(snapshot, candidates, file_sha256(CANDIDATES))
        checked = "it checks out against the current candidates"
    except (SelectionError, FetchError, OSError) as exc:
        checked = f"it does NOT check out ({exc})"
    source_sha = _upgrade_source_sha(snapshot)
    backup = ""
    if source_sha is not None:
        kept = _backup_path(source_sha)
        verified = kept.exists() and file_sha256(kept) == source_sha
        backup = (
            f" The schema 3 source is kept at {kept} (SHA-256 verified)."
            if verified
            else f" The schema 3 source backup {kept.name} is missing or differs."
        )
    if not UPGRADE_CHECKPOINT.exists():
        return (
            f"{path.name} already has schema {SNAPSHOT_SCHEMA}; nothing to do; {checked}.{backup}"
        )
    checkpoint_sha = _checkpoint_source_sha()
    relation = (
        "made for the source of this snapshot"
        if checkpoint_sha is not None and checkpoint_sha == source_sha
        else "NOT made for the source of this snapshot"
    )
    return (
        f"{path.name} already has schema {SNAPSHOT_SCHEMA}, but the upgrade checkpoint "
        f"{UPGRADE_CHECKPOINT.name} is still there: it is STALE ({relation}; source SHA-256 "
        f"{checkpoint_sha or 'unreadable'}). The snapshot: {checked}.{backup} Nothing was "
        "changed. If the schema 4 snapshot is what you want, delete the stale checkpoint by "
        "hand; to go back to schema 3, use restore-snapshot (the checkpoint then lets a new "
        "upgrade-snapshot run finish without requests)."
    )


def _record_after_network(
    started: datetime, failure: BaseException, replaced: bool, source_sha: str, hint: str
) -> None:
    """A diagnostics entry for a failure after the requests (backup, write, final check)."""
    backup = _backup_path(source_sha)
    try:
        _append_diagnostics_run(
            {
                "phase": "upgrade-snapshot",
                "started_at": _timestamp(started),
                "finished_at": _timestamp(datetime.now(UTC)),
                "result": "failed_after_requests",
                "failure": f"{type(failure).__name__}: {failure}",
                "snapshot_replaced": replaced,
                "backup": str(backup) if backup.exists() else None,
                "backup_verified": backup.exists() and file_sha256(backup) == source_sha,
                "source_sha256": source_sha,
                "checkpoint_kept": UPGRADE_CHECKPOINT.exists(),
                "recovery": hint,
            },
            started,
        )
    except OSError:  # the error itself is raised by the caller in any case
        pass


def _upgrade_command(args: argparse.Namespace) -> int:
    source, source_text = _read_legacy_snapshot(SNAPSHOT)
    source_sha = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
    candidates = read_expected(CANDIDATES, "candidates")
    candidates_sha = file_sha256(CANDIDATES)
    # The source must be complete and made from these candidates before anything else.
    check_snapshot(source, candidates, schema=LEGACY_SNAPSHOT_SCHEMA)
    if source.get("candidates_sha256") != candidates_sha:
        raise FetchError("snapshot was made from another wikidata_candidates.json")
    if args.command == "plan-upgrade":
        print(*describe_upgrade(source), sep="\n")
        return 0
    agent = build_user_agent(args.contact_url)
    if UPGRADE_CHECKPOINT.exists():
        saved = load_upgrade_checkpoint(
            UPGRADE_CHECKPOINT, plan_upgrade(source), source_sha, candidates_sha
        )
        finished = {unit: len(values) for unit, values in saved["done"].items()}
        print(f"Resuming the upgrade from {UPGRADE_CHECKPOINT.name}: {finished} done.")
    upgraded = _run_network(
        "upgrade-snapshot",
        agent,
        lambda client: upgrade_snapshot(
            source,
            candidates,
            client,
            datetime.now(UTC),
            source_sha=source_sha,
            candidates_sha=candidates_sha,
            checkpoint_path=UPGRADE_CHECKPOINT,
        ),
    )
    started = datetime.now(UTC)
    backup = _backup_path(source_sha)
    kept = (
        f"{SNAPSHOT.name} not replaced (still the schema 3 source); "
        f"{UPGRADE_CHECKPOINT.name} kept, a new run needs no requests"
    )
    # 1. A byte-exact copy of the source, never over an existing file, checked by SHA-256.
    try:
        if not backup.exists():
            _write_new_file(backup, source_text.encode("utf-8"))
        if file_sha256(backup) != source_sha:
            raise FetchError(
                f"backup {backup.name} exists but differs from the source (SHA-256); it is never "
                "overwritten — check it and move it away by hand"
            )
        if file_sha256(SNAPSHOT) != source_sha:
            raise FetchError(f"{SNAPSHOT.name} changed during the upgrade")
    except (OSError, FetchError) as exc:
        _record_after_network(started, exc, False, source_sha, kept)
        raise FetchError(f"{exc}; {kept}") from exc
    # 2. The schema 4 snapshot: temporary file, read back, checked, only then replaced.
    try:
        write_verified_snapshot(SNAPSHOT, dump_json(upgraded), candidates, candidates_sha)
    except (OSError, FetchError) as exc:
        _record_after_network(started, exc, False, source_sha, kept)
        raise FetchError(f"{exc}; {kept}") from exc
    # 3. Checked again where it now is; the checkpoint goes only after that.
    try:
        verify_snapshot(read_expected(SNAPSHOT, "snapshot"), candidates, candidates_sha)
    except (OSError, SelectionError, FetchError) as exc:
        current = file_sha256(SNAPSHOT) if SNAPSHOT.exists() else None
        hint = _restore_hint(source_sha, current)
        _record_after_network(started, exc, True, source_sha, hint)
        raise FetchError(
            f"{SNAPSHOT.name} WAS replaced, but the check after replacing failed: {exc}. "
            f"{UPGRADE_CHECKPOINT.name} kept. {hint}"
        ) from exc
    UPGRADE_CHECKPOINT.unlink(missing_ok=True)  # only after a verified schema 4 snapshot
    print(f"-> {SNAPSHOT} (schema {SNAPSHOT_SCHEMA}); schema 3 source kept as {backup.name}")
    return 0


def _restore_command(args: argparse.Namespace) -> int:
    """Put a verified schema 3 backup back in place of wikidata_snapshot.json (offline).

    The backup must be named ``wikidata_snapshot.v3-<12 hex>.json`` (in data/places),
    its SHA-256 must equal the expected one (``--backup-sha256``, else the source
    recorded in the current schema 4 snapshot or in the upgrade checkpoint) and its
    name, and it must be a complete schema 3 snapshot of the current candidates. The
    current file is replaced only if it is a schema 4 snapshot upgraded from exactly
    that backup, or if ``--replace-sha256`` names its SHA-256 (an explicit decision);
    it is first kept as ``wikidata_snapshot.replaced-<12 hex>.json``. The backup and
    the upgrade checkpoint are never changed.
    """
    match = _BACKUP_NAME.match(args.backup)
    if match is None:
        raise SelectionError(
            "--backup must be a file name like wikidata_snapshot.v3-<12 hex>.json in data/places"
        )
    backup = SNAPSHOT.with_name(args.backup)
    if not backup.is_file():
        raise SelectionError(f"backup {backup} not found")
    data = backup.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if sha[:12] != match.group(1):
        raise SelectionError(f"backup {backup.name}: its content does not match its name")
    current_bytes = SNAPSHOT.read_bytes() if SNAPSHOT.exists() else None
    current = _read_json_or_none(SNAPSHOT) if current_bytes is not None else None
    expected = args.backup_sha256 or _upgrade_source_sha(current) or _checkpoint_source_sha()
    if expected is None:
        raise SelectionError("no SHA-256 to check the backup against; pass --backup-sha256")
    if sha != expected:
        raise SelectionError(
            f"backup {backup.name} has SHA-256 {sha}, expected {expected}; not restored"
        )
    try:
        source = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SelectionError(f"backup {backup.name} is not valid JSON; not restored") from exc
    if file_kind(source) != EXPECTED_FILES["snapshot"][0] or (
        source.get("schema_version") != LEGACY_SNAPSHOT_SCHEMA
    ):
        raise SelectionError(f"backup {backup.name} is not a schema 3 snapshot; not restored")
    candidates = read_expected(CANDIDATES, "candidates")
    check_snapshot(source, candidates, schema=LEGACY_SNAPSHOT_SCHEMA)
    if source.get("candidates_sha256") != file_sha256(CANDIDATES):
        raise FetchError(f"backup {backup.name} belongs to other candidates; not restored")
    if current_bytes == data:
        print(f"{SNAPSHOT.name} already is {backup.name}; nothing to do")
        return 0
    if current_bytes is not None:
        current_sha = hashlib.sha256(current_bytes).hexdigest()
        upgraded_from_it = (
            isinstance(current, dict)
            and current.get("schema_version") == SNAPSHOT_SCHEMA
            and _upgrade_source_sha(current) == sha
        )
        if not upgraded_from_it and args.replace_sha256 != current_sha:
            raise SelectionError(
                f"{SNAPSHOT.name} (SHA-256 {current_sha}) is not a schema 4 snapshot upgraded "
                f"from {backup.name}; not replaced. If you are sure it may be replaced, pass "
                f"--replace-sha256 {current_sha}"
            )
        replaced = SNAPSHOT.with_name(f"{SNAPSHOT.stem}.replaced-{current_sha[:12]}.json")
        if not replaced.exists():
            _write_new_file(replaced, current_bytes)
        if file_sha256(replaced) != current_sha:
            raise FetchError(f"{replaced.name} exists and differs; nothing replaced")
    created: list[Path] = []
    try:
        temporary = _create_temporary(SNAPSHOT, data, "restore", created)
        if _read_back(temporary) != data:
            raise FetchError("the restored copy read back differs; nothing replaced")
        now_bytes = SNAPSHOT.read_bytes() if SNAPSHOT.exists() else None
        if now_bytes != current_bytes:
            raise FetchError(f"{SNAPSHOT.name} changed meanwhile; nothing replaced")
        os.replace(temporary, SNAPSHOT)
    finally:
        _remove_created(created)
    if file_sha256(SNAPSHOT) != sha:
        raise FetchError(f"{SNAPSHOT.name} after restoring differs from {backup.name}")
    print(
        f"-> {SNAPSHOT} is {backup.name} again (SHA-256 {sha}); the backup and "
        f"{UPGRADE_CHECKPOINT.name} (if any) were not changed"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
