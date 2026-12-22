"""Travelpayouts GraphQL records → observations for the Mini App.

Every record read by ``graphql_schemas.parse_answer`` passes these steps in order; the
first one it fails leaves it out and is counted (``ObservationCounts``; counts only are
logged, never a record):

1. ``provider``: only ``ORGANIC`` and ``EXTERNAL``. Anything else, or a missing one, is left
   out.
2. ``gate`` must be non-empty (invisible format characters do not count, as in
   ``normalize.py``): the rule of the estimates, never weakened here. The value
   is used for this check only.
3. ``currency`` must be CHF; ``value`` at most ``MAX_VALUE``; ``trip_class`` exactly ``Y``.
4. Route: an airport code must be the record's ``*_airport_iata`` (or its known alias,
   ``route_codes.py``: BSL ↔ EAP); a city code its ``*_city_iata``, and the places catalog
   must link the record's airport to that city (``city_of``).
5. Shape: one direction for one way, two for a round trip (flattened ``segments``); in
   each direction every leg ends after it starts, the next leg starts no earlier than the
   previous one ends and from the airport it ended at — or from another airport the
   catalog links to the same city (a change of airport); the outbound runs from the
   record's origin airport to its destination airport; the return starts after the
   outbound ends. The return route is read from its legs, the only place it
   is sent: it starts where the outbound ended and ends where the outbound started. For a
   side asked for as an airport that is the same airport (or its alias); for a side asked
   for as a city, also another airport the catalog links to that city. An airport the
   catalog does not know is never taken as part of a city.
6. Days: the first outbound leg is on the departure day and the first return leg on the
   return day, each in its own offset (the airport's time as sent). The record's
   ``departure_at`` / ``return_at`` must agree: on that same day in its own offset, or
   exactly the same instant as that leg. The second form is needed because the offset of
   ``return_at`` is not always the airport's (for example ``+01:00`` for a January departure
   from London), so its calendar day may differ while the moment is the same. A one-way
   record has no ``return_at``.
7. ``found_at`` (``Int!`` Unix seconds, read by ``graphql_schemas.parse_found_at``): missing
   or invalid → left out (never replaced by another time); later than ``now`` (even by a
   second: the provider's clock is not trusted ahead of ours) → left out; older than T2 →
   ``expired`` (only counted: it makes the answer ``stale``). The classes are those of
   ``freshness.py`` (T1 24 h, T2 72 h, the same bounds) WITHOUT its midnight rule: that rule
   belongs to the ``month-matrix`` estimates only; a GraphQL Unix time at 00:00:00 UTC is an
   ordinary time, and gate-less records are already out.
8. Duplicates (the same legs at the same times) → the first one (lowest ``value``) kept.
9. At most ``MAX_SHOWN`` observations (the lowest ``value`` first) are returned; the
   others are only counted (``not_shown_records``).

Reading rules:

* ``value`` of a round trip is the price of the whole trip: one amount, never divided.
* ``number_of_changes`` is not used: stops and airport changes come from the legs
  themselves (``Connection.airport_change`` when a leg starts at another airport than the
  previous one ended).
* Baggage: ``included`` only with ``with_baggage`` true and a non-empty ``baggage_code``;
  anything else is ``unknown`` ("not specified"), never "no baggage".
* ``trip_duration`` and ``duration`` are not asked for; a direction's duration is the
  time between its first departure and its last arrival (absolute instants).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, fields
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Final, Literal

from app.modules.flights.freshness import T1, T2, Freshness, ShownFreshness
from app.modules.flights.graphql_schemas import (
    GqlAnswer,
    GqlLeg,
    GqlPrice,
    ObservationsQuery,
)
from app.modules.flights.normalize import INVISIBLE_FORMAT_CHARS
from app.modules.flights.route_codes import is_alias
from app.modules.flights.schemas import MAX_VALUE

Baggage = Literal["included", "unknown"]
Status = Literal["found", "no_data", "stale"]
OBSERVED_PROVIDERS: Final[frozenset[str]] = frozenset({"ORGANIC", "EXTERNAL"})
MINUTE: Final = timedelta(minutes=1)
MAX_SHOWN: Final = 10  # observations of one answer, of a page of 30 records
# The city the places catalog links an airport to, or None (``PlacesService.airport_city``).
CityOf = Callable[[str], str | None]


def no_city(_: str) -> str | None:
    """No confirmed city for any airport: the strict default."""
    return None


@dataclass(frozen=True, slots=True)
class Connection:
    """A change between two legs of one direction."""

    arrival_airport: str
    departure_airport: str
    minutes: int
    airport_change: bool


@dataclass(frozen=True, slots=True)
class Direction:
    legs: tuple[GqlLeg, ...]
    connections: tuple[Connection, ...]
    duration_minutes: int

    @property
    def departure_at(self) -> datetime:
        return self.legs[0].departure_at

    @property
    def arrival_at(self) -> datetime:
        return self.legs[-1].arrival_at


@dataclass(frozen=True, slots=True)
class Observation:
    """One cached observation: ``amount`` is the price of the whole trip (CHF)."""

    amount: Decimal | None
    found_at: datetime | None
    freshness: ShownFreshness | None
    baggage: Baggage
    outbound: Direction
    inbound: Direction | None


@dataclass(slots=True)
class ObservationCounts:
    received_records: int = 0
    unreadable_records: int = 0
    predicted_records: int = 0
    unknown_provider_records: int = 0
    missing_gate_records: int = 0
    currency_records: int = 0
    value_out_of_range_records: int = 0
    trip_class_records: int = 0
    route_mismatch_records: int = 0
    shape_records: int = 0
    return_route_records: int = 0
    date_mismatch_records: int = 0
    missing_found_at_records: int = 0
    future_found_at_records: int = 0
    expired_records: int = 0
    duplicate_records: int = 0
    not_shown_records: int = 0
    accepted_records: int = 0

    def as_dict(self) -> dict[str, int]:
        return {item.name: getattr(self, item.name) for item in fields(self)}


@dataclass(frozen=True, slots=True)
class ObservationResult:
    query: ObservationsQuery
    status: Status
    observations: tuple[Observation, ...]
    counts: ObservationCounts = field(compare=False)


def observation_freshness(found_at: object, now: object) -> Freshness:
    """The class of a GraphQL observation: ``freshness.classify_freshness`` without its
    midnight rule (see step 7). Both must be aware; the age is exact, in UTC."""
    found, seen = _aware(found_at), _aware(now)
    if found is None or seen is None:
        return "unknown"
    age = seen.astimezone(UTC) - found.astimezone(UTC)
    if age < timedelta(0):
        return "future"
    if age <= T1:
        return "t1"
    if age <= T2:
        return "t2"
    return "expired"


def _aware(value: object) -> datetime | None:
    if type(value) is not datetime or value.utcoffset() is None:
        return None
    return value


def normalize_observations(
    answer: GqlAnswer, query: ObservationsQuery, now: datetime, city_of: CityOf = no_city
) -> ObservationResult:
    """The accepted observations of ``answer`` for ``query``, seen at ``now`` (aware).
    ``city_of``: the catalog's city of an airport; without it no two airports are linked."""
    counts = ObservationCounts(
        received_records=answer.received_records, unreadable_records=answer.rejected_records
    )
    kept: list[Observation] = []
    seen: set[tuple[object, ...]] = set()
    for price in sorted(answer.prices, key=lambda item: item.value):  # stable: ties keep order
        step = _left_out(price, query, city_of)
        if step is not None:
            setattr(counts, step, getattr(counts, step) + 1)
            continue
        freshness = observation_freshness(price.found_at, now)
        if freshness in ("t1", "t2"):
            shown: ShownFreshness = "t1" if freshness == "t1" else "t2"
        elif freshness == "expired":
            counts.expired_records += 1
            continue
        elif freshness == "future":
            counts.future_found_at_records += 1
            continue
        else:  # missing, invalid or not comparable
            counts.missing_found_at_records += 1
            continue
        outbound = _direction(price.directions[0])
        inbound = _direction(price.directions[1]) if len(price.directions) == 2 else None
        key = _itinerary_key(price)
        if key in seen:
            counts.duplicate_records += 1
            continue
        seen.add(key)
        if len(kept) == MAX_SHOWN:
            counts.not_shown_records += 1
            continue
        kept.append(
            Observation(
                amount=price.value,
                found_at=price.found_at,
                freshness=shown,
                baggage=_baggage(price),
                outbound=outbound,
                inbound=inbound,
            )
        )
    counts.accepted_records = len(kept)
    if kept:
        status: Status = "found"
    elif counts.expired_records:
        status = "stale"
    else:
        status = "no_data"
    return ObservationResult(query, status, tuple(kept), counts)


# --- steps --------------------------------------------------------------------------------


def _left_out(price: GqlPrice, query: ObservationsQuery, city_of: CityOf) -> str | None:
    """The count of the first step ``price`` fails, or ``None`` if it passes 1–6."""
    if price.provider == "PREDICTED":
        return "predicted_records"
    if price.provider not in OBSERVED_PROVIDERS:
        return "unknown_provider_records"
    if not _has_gate(price.gate):
        return "missing_gate_records"
    if price.currency.upper() != "CHF":
        return "currency_records"
    if price.value > MAX_VALUE:
        return "value_out_of_range_records"
    if price.trip_class != "Y":
        return "trip_class_records"
    if not (
        _matches(query.origin, query.origin_type, price.origin_airport, price.origin_city, city_of)
        and _matches(
            query.destination,
            query.destination_type,
            price.destination_airport,
            price.destination_city,
            city_of,
        )
    ):
        return "route_mismatch_records"
    if not _shape_ok(price, query, city_of):
        return "shape_records"
    if not _return_ok(price, query, city_of):
        return "return_route_records"
    if not _days_ok(price, query):
        return "date_mismatch_records"
    return None


def _has_gate(gate: str | None) -> bool:
    if gate is None:
        return False
    return any(not char.isspace() and char not in INVISIBLE_FORMAT_CHARS for char in gate)


def _matches(code: str, kind: str, airport: str | None, city: str | None, city_of: CityOf) -> bool:
    if kind == "CITY":
        return city == code and airport is not None and city_of(airport) == code
    return airport == code or is_alias(code, airport)


def _same_airport(one: str, other: str) -> bool:
    return one == other or is_alias(one, other) or is_alias(other, one)


def _connects(arrival: str, departure: str, city_of: CityOf) -> bool:
    """The next leg leaves from the same airport or from a confirmed one of its city."""
    if _same_airport(arrival, departure):
        return True
    city = city_of(arrival)
    return city is not None and city_of(departure) == city


def _chain_ok(legs: tuple[GqlLeg, ...], city_of: CityOf) -> bool:
    for index, leg in enumerate(legs):
        if leg.arrival_at <= leg.departure_at:
            return False
        if index and leg.departure_at < legs[index - 1].arrival_at:
            return False
        if index and not _connects(legs[index - 1].destination, leg.origin, city_of):
            return False
    return True


def _shape_ok(price: GqlPrice, query: ObservationsQuery, city_of: CityOf) -> bool:
    expected = 1 if query.return_date is None else 2
    if len(price.directions) != expected:
        return False
    if not all(_chain_ok(legs, city_of) for legs in price.directions):
        return False
    outbound = price.directions[0]
    if price.origin_airport is None or price.destination_airport is None:
        return False
    if not _same_airport(outbound[0].origin, price.origin_airport):
        return False
    if not _same_airport(outbound[-1].destination, price.destination_airport):
        return False
    if expected == 2 and price.directions[1][0].departure_at < outbound[-1].arrival_at:
        return False
    return True


def _return_ok(price: GqlPrice, query: ObservationsQuery, city_of: CityOf) -> bool:
    """The return leaves from where the outbound ended and ends where it started (step 5)."""
    if query.return_date is None:
        return True
    outbound, inbound = price.directions
    return _is_side(
        inbound[0].origin,
        outbound[-1].destination,
        query.destination,
        query.destination_type,
        city_of,
    ) and _is_side(
        inbound[-1].destination, outbound[0].origin, query.origin, query.origin_type, city_of
    )


def _is_side(airport: str, outbound_airport: str, code: str, kind: str, city_of: CityOf) -> bool:
    if _same_airport(airport, outbound_airport):
        return True
    return kind == "CITY" and city_of(airport) == code


def _days_ok(price: GqlPrice, query: ObservationsQuery) -> bool:
    if not _starts_on(price.directions[0], price.departure_at, query.depart_date):
        return False
    if query.return_date is None:
        return price.return_at is None
    return price.return_at is not None and _starts_on(
        price.directions[1], price.return_at, query.return_date
    )


def _starts_on(legs: tuple[GqlLeg, ...], stated: datetime, day: date) -> bool:
    """The first leg leaves on ``day`` (always required) and the record's ``stated`` time
    agrees: the same day in its own offset, or the very same instant (step 6)."""
    first = legs[0].departure_at
    return _on_day(first, day) and (_on_day(stated, day) or stated == first)


def _on_day(moment: datetime, day: date) -> bool:
    """The local day of ``moment`` in its own offset (the time as sent)."""
    return moment.date() == day


def _direction(legs: tuple[GqlLeg, ...]) -> Direction:
    connections = tuple(
        Connection(
            arrival_airport=before.destination,
            departure_airport=after.origin,
            minutes=int((after.departure_at - before.arrival_at) // MINUTE),
            airport_change=not _same_airport(before.destination, after.origin),
        )
        for before, after in zip(legs, legs[1:], strict=False)
    )
    duration = int((legs[-1].arrival_at - legs[0].departure_at) // MINUTE)
    return Direction(legs=legs, connections=connections, duration_minutes=duration)


def _baggage(price: GqlPrice) -> Baggage:
    if price.with_baggage is True and price.baggage_code is not None:
        return "included"
    return "unknown"


def _itinerary_key(price: GqlPrice) -> tuple[object, ...]:
    return tuple(
        (
            leg.origin,
            leg.destination,
            leg.departure_at,
            leg.arrival_at,
            leg.carrier,
            leg.flight_number,
        )
        for legs in price.directions
        for leg in legs
    )
