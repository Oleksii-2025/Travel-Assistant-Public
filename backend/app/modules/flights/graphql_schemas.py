"""Travelpayouts GraphQL (Data API cache): the query and the reading of an answer.

Answers are read strictly: a record whose shape is not the expected one is left out
(counted, never shown), never guessed.

* **One query document per trip type**, the parameters as GraphQL ``variables``
  (``$params``); everything else is fixed in the document: one page (``paging {limit:
  PAGE_LIMIT, offset: 0}``, never a second page), ``sorting: VALUE_ASC``, ``grouping:
  NONE`` (detailed offers), ``currency: "CHF"``, ``brand: AS``, ``trip_class: Y``.
  The market is the configured one (accepted list of ``markets.py``), written into the
  document only after that check.
* **Fields asked for** are only those the normalization needs. ``gate`` and ``provider`` are
  read for the filters only and never leave the backend.
* **Envelope.** A non-empty ``errors`` list refuses the whole answer, also with HTTP 200
  and with partial ``data`` (``graphql_errors``); so does a missing or malformed
  ``data.prices``. The messages of ``errors`` are never read, logged or returned. An
  empty ``prices`` list is a normal answer (no data); a list of which not one record can
  be read is refused (``all_records_rejected``, as for ``month-matrix``): a changed or
  broken form is an error, never shown as "no data".
* **Nesting.** The nested lists of segments and legs are flattened in their order; a one-way
  record must then have exactly one segment, a round trip exactly two; each segment at least
  one leg.
* **Times of the flights** (``departure_at``, ``return_at``, the legs' times) are read as
  ISO-8601 strings with an offset (``Z`` or ``±HH:MM``) only; anything else (no offset, a
  number, another form) leaves the field missing and the record out (counted by field in
  ``GqlAnswer.rejected_by``). The offset is kept as sent.
* **``found_at``** is Unix time in seconds. Read only from a JSON integer (never a bool, a
  float or a string) in ``FOUND_AT_MIN..INT32_MAX``; ``0`` and anything earlier than
  2000-01-01 are not a time of a search and are treated as missing. A midnight UTC value is
  a valid time here (the midnight rule of the ``month-matrix`` estimates is not applied to
  GraphQL). ``found_at`` is never replaced by another time.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Literal

from app.modules.flights.markets import ACCEPTED_MARKETS, is_accepted_market

GRAPHQL_URL: Final = "https://api.travelpayouts.com/graphql/v1/query"
# One page, never more: no automatic pagination.
PAGE_LIMIT: Final = 30
IATA: Final = re.compile(r"[A-Z]{3}")
# Marketing/operating carrier designator (two letters or digits) and a flight number
# (1–4 digits, an optional letter): what a leg shows, else that part is left out.
CARRIER: Final = re.compile(r"[A-Z0-9]{2}")
FLIGHT_NUMBER: Final = re.compile(r"[0-9]{1,4}[A-Z]?")
ISO_INSTANT: Final = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})"
)
INT32_MAX: Final = 2**31 - 1  # the largest GraphQL Int
# 2000-01-01T00:00:00Z: a sanity floor; anything earlier is not a time of a cached search.
FOUND_AT_MIN: Final = 946_684_800
MAX_TEXT: Final = 64
MAX_PRICES: Final = 100  # more records than a page can hold: the answer is refused
MAX_SEGMENTS: Final = 4
MAX_LEGS: Final = 8  # per direction

TripType = Literal["one_way", "round_trip"]
PlaceType = Literal["AIRPORT", "CITY"]
Provider = Literal["ORGANIC", "EXTERNAL", "PREDICTED"]
PROVIDERS: Final[frozenset[str]] = frozenset({"ORGANIC", "EXTERNAL", "PREDICTED"})


class ObservationsQueryError(ValueError):
    """Invalid query; ``reason`` is a fixed code, the input is never echoed."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class GraphqlFormatError(ValueError):
    """The answer cannot be used as a whole; ``reason`` is a fixed code. For
    ``all_records_rejected``, ``rejected_by`` says why (as ``GqlAnswer.rejected_by``)."""

    def __init__(self, reason: str, rejected_by: tuple[tuple[str, int], ...] = ()) -> None:
        super().__init__(reason)
        self.reason = reason
        self.rejected_by = rejected_by


@dataclass(frozen=True, slots=True)
class ObservationsQuery:
    """One search: a route, a departure day and, for a round trip, a return day.

    ``origin_type``/``destination_type`` come from the places catalog (an airport or a
    city code), never from the user."""

    origin: str
    origin_type: PlaceType
    destination: str
    destination_type: PlaceType
    depart_date: date
    return_date: date | None = None

    def __post_init__(self) -> None:
        for code in (self.origin, self.destination):
            if not isinstance(code, str) or IATA.fullmatch(code) is None:
                raise ObservationsQueryError("invalid_route")
        if self.origin == self.destination:
            raise ObservationsQueryError("same_route")
        if self.origin_type not in ("AIRPORT", "CITY") or self.destination_type not in (
            "AIRPORT",
            "CITY",
        ):
            raise ObservationsQueryError("invalid_place_type")
        if type(self.depart_date) is not date:
            raise ObservationsQueryError("invalid_depart_date")
        if self.return_date is not None and (
            type(self.return_date) is not date or self.return_date < self.depart_date
        ):
            raise ObservationsQueryError("invalid_return_date")

    @property
    def trip_type(self) -> TripType:
        return "one_way" if self.return_date is None else "round_trip"

    def variables(self) -> dict[str, Any]:
        """The ``$params`` variable: exact days (``*_min`` = ``*_max``)."""
        day = self.depart_date.isoformat()
        params: dict[str, Any] = {
            "origin": self.origin,
            "origin_type": self.origin_type,
            "destination": self.destination,
            "destination_type": self.destination_type,
            "trip_class": "Y",
            "depart_date_min": day,
            "depart_date_max": day,
        }
        if self.return_date is not None:
            back = self.return_date.isoformat()
            params["return_date_min"] = back
            params["return_date_max"] = back
        return {"params": params}


_PRICE_FIELDS: Final = """
    departure_at return_at value currency found_at provider gate trip_class
    origin_airport_iata origin_city_iata destination_airport_iata destination_city_iata
    baggage_code with_baggage
    segments {
      departure_at arrival_at
      flight_legs {
        origin destination departure_at arrival_at flight_number operating_carrier
      }
    }
"""

_OPERATIONS: Final[dict[TripType, tuple[str, str]]] = {
    "one_way": ("prices_one_way", "ParamsOneWay"),
    "round_trip": ("prices_round_trip", "ParamsRoundTrip"),
}


def query_document(trip_type: TripType, market: str) -> str:
    """The GraphQL document; ``market`` must be an accepted value (checked here)."""
    if trip_type not in _OPERATIONS:
        raise ObservationsQueryError("invalid_trip_type")
    if not is_accepted_market(market, ACCEPTED_MARKETS):
        raise ObservationsQueryError("invalid_market")
    field, params_type = _OPERATIONS[trip_type]
    return (
        f"query Observations($params: {params_type}!) {{\n"
        f"  prices: {field}(\n"
        f"    params: $params\n"
        f"    paging: {{ limit: {PAGE_LIMIT}, offset: 0 }}\n"
        f"    sorting: VALUE_ASC\n"
        f"    grouping: NONE\n"
        f'    currency: "CHF"\n'
        f"    market: {json.dumps(market)}\n"
        f"    brand: AS\n"
        f"  ) {{{_PRICE_FIELDS}  }}\n"
        f"}}\n"
    )


# --- Reading ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GqlLeg:
    origin: str
    destination: str
    departure_at: datetime
    arrival_at: datetime
    carrier: str | None
    flight_number: str | None


@dataclass(frozen=True, slots=True)
class GqlPrice:
    """One record as read (types checked, meaning not yet: see ``graphql_normalize``)."""

    departure_at: datetime
    return_at: datetime | None
    value: Decimal
    currency: str
    found_at: datetime | None  # UTC; missing or not a valid Int! Unix time → None
    provider: str | None
    gate: str | None
    trip_class: str | None
    origin_airport: str | None
    origin_city: str | None
    destination_airport: str | None
    destination_city: str | None
    baggage_code: str | None
    with_baggage: bool | None
    directions: tuple[tuple[GqlLeg, ...], ...]  # one per flattened segment


@dataclass(frozen=True, slots=True)
class GqlAnswer:
    prices: tuple[GqlPrice, ...]
    received_records: int
    rejected_records: int
    # Why records were left unread: (field, count) pairs, field names only (no values).
    rejected_by: tuple[tuple[str, int], ...] = ()


def parse_answer(decoded: object) -> GqlAnswer:
    """The decoded JSON body → the readable records, or ``GraphqlFormatError``."""
    if not isinstance(decoded, dict):
        raise GraphqlFormatError("not_an_object")
    errors = decoded.get("errors")
    if errors is not None and errors != []:
        raise GraphqlFormatError("graphql_errors")  # also next to partial data
    data = decoded.get("data")
    if not isinstance(data, dict):
        raise GraphqlFormatError("no_data")
    prices = data.get("prices")
    if not isinstance(prices, list):
        raise GraphqlFormatError("no_prices")
    if len(prices) > MAX_PRICES:
        raise GraphqlFormatError("too_many_records")
    accepted: list[GqlPrice] = []
    rejected: dict[str, int] = {}
    for raw in prices:
        price = _read_price(raw)
        if isinstance(price, str):
            rejected[price] = rejected.get(price, 0) + 1
        else:
            accepted.append(price)
    if rejected and not accepted:
        # Records were sent and none could be read: a broken answer, never "no data".
        raise GraphqlFormatError("all_records_rejected", tuple(sorted(rejected.items())))
    return GqlAnswer(
        tuple(accepted),
        len(prices),
        len(prices) - len(accepted),
        tuple(sorted(rejected.items())),
    )


def parse_price(raw: object) -> GqlPrice | None:
    """One ``Price`` record, or ``None`` when a required part is missing or malformed."""
    price = _read_price(raw)
    return None if isinstance(price, str) else price


def _read_price(raw: object) -> GqlPrice | str:
    """One ``Price`` record, or the name of the first required part that is unreadable."""
    if not isinstance(raw, dict):
        return "record"
    departure_at = parse_instant(raw.get("departure_at"))
    if departure_at is None:
        return "departure_at"
    value = _value(raw.get("value"))
    if value is None:
        return "value"
    currency = _text(raw.get("currency"))
    if currency is None:
        return "currency"
    directions = _directions(raw.get("segments"))
    if directions is None:
        return "segments"
    return_raw = raw.get("return_at")
    return_at = parse_instant(return_raw)
    if return_at is None and return_raw not in (None, ""):
        return "return_at"  # a return time in an unknown form: not guessed
    return GqlPrice(
        departure_at=departure_at,
        return_at=return_at,
        value=value,
        currency=currency,
        found_at=parse_found_at(raw.get("found_at")),
        provider=_text(raw.get("provider")),
        gate=_text(raw.get("gate")),
        trip_class=_text(raw.get("trip_class")),
        origin_airport=_code(raw.get("origin_airport_iata")),
        origin_city=_code(raw.get("origin_city_iata")),
        destination_airport=_code(raw.get("destination_airport_iata")),
        destination_city=_code(raw.get("destination_city_iata")),
        baggage_code=_text(raw.get("baggage_code")),
        with_baggage=raw.get("with_baggage") if type(raw.get("with_baggage")) is bool else None,
        directions=directions,
    )


def parse_found_at(value: object) -> datetime | None:
    """``found_at`` (``Int!``, Unix seconds) → an aware UTC ``datetime``; ``None`` for
    anything else: not a JSON integer (a bool, a float, a string), ``0``, earlier than
    ``FOUND_AT_MIN`` or above ``INT32_MAX``. Midnight UTC is a valid time."""
    if type(value) is not int or not FOUND_AT_MIN <= value <= INT32_MAX:
        return None
    return datetime.fromtimestamp(value, UTC)


def parse_instant(value: object) -> datetime | None:
    """An ISO-8601 date-time with ``Z`` or ``±HH:MM`` → an aware ``datetime`` (its own
    offset kept); anything else → ``None``. Numbers are never read as timestamps."""
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        return None
    if ISO_INSTANT.fullmatch(value) is None:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None or moment.utcoffset() is None:  # pragma: no cover - regex
        return None
    return moment


def _text(value: object) -> str | None:
    """A non-empty string of at most ``MAX_TEXT`` characters (stripped), else ``None``."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > MAX_TEXT:
        return None
    return value


def _code(value: object) -> str | None:
    return value if isinstance(value, str) and IATA.fullmatch(value) else None


def _value(value: object) -> Decimal | None:
    """A JSON number (int or finite float, never a bool or a string) above zero."""
    if type(value) is int:
        amount = Decimal(value)
    elif type(value) is float and math.isfinite(value):
        try:
            amount = Decimal(repr(value))
        except InvalidOperation:  # pragma: no cover - repr of a finite float
            return None
    else:
        return None
    return amount if amount > 0 else None


def _flatten(value: object, limit: int) -> list[object] | None:
    """``[[X]]`` (or ``[X]``) → the X in order; ``None`` for any other shape."""
    if not isinstance(value, list):
        return None
    items: list[object] = []
    for entry in value:
        if isinstance(entry, list):
            items.extend(entry)
        elif isinstance(entry, dict):
            items.append(entry)
        else:
            return None
        if len(items) > limit:
            return None
    return items


def _directions(value: object) -> tuple[tuple[GqlLeg, ...], ...] | None:
    segments = _flatten(value, MAX_SEGMENTS)
    if not segments:
        return None
    directions: list[tuple[GqlLeg, ...]] = []
    for segment in segments:
        if not isinstance(segment, dict):
            return None
        raw_legs = _flatten(segment.get("flight_legs"), MAX_LEGS)
        if not raw_legs:
            return None
        legs: list[GqlLeg] = []
        for raw_leg in raw_legs:
            leg = _leg(raw_leg)
            if leg is None:
                return None
            legs.append(leg)
        directions.append(tuple(legs))
    return tuple(directions)


def _leg(raw: object) -> GqlLeg | None:
    if not isinstance(raw, dict):
        return None
    origin, destination = _code(raw.get("origin")), _code(raw.get("destination"))
    departure_at = parse_instant(raw.get("departure_at"))
    arrival_at = parse_instant(raw.get("arrival_at"))
    if origin is None or destination is None or departure_at is None or arrival_at is None:
        return None
    carrier = raw.get("operating_carrier")
    number = raw.get("flight_number")
    return GqlLeg(
        origin=origin,
        destination=destination,
        departure_at=departure_at,
        arrival_at=arrival_at,
        carrier=carrier if isinstance(carrier, str) and CARRIER.fullmatch(carrier) else None,
        flight_number=_flight_number(number),
    )


def _flight_number(value: object) -> str | None:
    """``"318"`` or ``318`` → ``"318"``; anything else (a carrier prefix included) → ``None``."""
    if type(value) is int and 0 < value < 10_000:
        return str(value)
    if isinstance(value, str) and FLIGHT_NUMBER.fullmatch(value):
        return value
    return None
