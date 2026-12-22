"""Normalization of one ``month-matrix`` result for a chosen day.

A pure function: no HTTP, no settings, no environment, no logging; the input DTOs are not
changed (they are frozen). Project decisions applied in this order:

1. **Mode.** Only economy and one-way are supported. ``business`` → ``unsupported_cabin``;
   a round trip → ``unsupported_trip_type`` (the cabin is checked first). No record is
   examined and no estimate is returned: ``trip_duration`` never stands for a return
   date.
2. **Records.** Only the records that passed the parser's validation
   (``answer.records``); unreadable ones are already counted in ``rejected_records``.
2a. **Gate.** A record whose ``gate`` is missing, ``null``, empty, or has nothing left once
    whitespace and the invisible format characters of ``INVISIBLE_FORMAT_CHARS`` are
    disregarded, is left out — after the mode check (step 1) and before every later step
    (route, month, cabin, date window, duplicates) — and counted in
    ``missing_gate_records``: the project shows only records that name a seller. A non-empty
    ``gate`` only passes this check: it does not prove that an offer exists or can be
    bought, and its value is neither interpreted nor compared with a list: text such as
    ``"null"``, ``"None"``, ``"-"`` or ``"0"`` is a non-empty gate. The value itself is
    never changed. Every consumer gets the same rule, because ``FlightsService.estimate`` is
    the one way to an estimate.
3. **Route.** The expected origin and destination come from the *request*
   (``result.query``), never from the answer. A record is kept only if its ``origin`` and
   ``destination`` are exactly those codes, or, for each side alone, an alternative code
   approved for the requested one in ``route_codes.ROUTE_CODE_ALIASES``
   (only ``EAP`` for a requested ``BSL``, one physical airport); anything else, a missing
   code included, is counted in ``route_mismatch_records``. Not equivalent: ``MLH`` and
   ``BSL``, a city and its airports (``PAR`` and ``CDG``), ``ROM`` or ``CIA`` and ``FCO``.
   A record kept through an alternative code is also counted in ``alias_route_records``
   (a part of the records of the route, not a separate outcome) and goes through every
   later step like any other. Codes are never rewritten.
4. **Month.** The requested month comes from the request (``result.query.month``). A record
   of the right route whose ``depart_date`` is in another month is counted in
   ``out_of_month_records`` and used nowhere.
4a. **Cabin of the record.** Only ``trip_class == 0`` is used for the supported (economy)
    mode; 1, 2, any other value and a missing value (``None``) are counted in
    ``unsupported_trip_class_records`` and used nowhere. A ``trip_class`` of the wrong type
    never gets here: the record is unreadable (``rejected_records``). ``trip_class`` stays
    out of the normalized result.
4b. **Date window.** A record of another day than the chosen one is
   used only if its ``depart_date`` is in the search window ``[today, today + 365 days]``,
   both included, where ``today`` is the caller's reference day in Europe/Zurich (the
   router passes the one day it also checks ``selected_date`` against). A past day, or
   one beyond the horizon, is counted in ``outside_date_window_records`` and used
   nowhere. Records of the chosen day are not filtered here: the window of
   ``selected_date`` itself is the router's check (422).
5. **Duplicates.** The remaining records are grouped by ``depart_date``. A date with more
   than one record is ambiguous: none of its records is used (no first/last pick, no
   average, no ordering by ``found_at``) and all of them are counted in
   ``duplicate_date_records``. Records without a ``gate``, of another route, month or cabin,
   or outside the date window, were removed before, so they never make a date ambiguous.
6. **Chosen day.** An estimate for the chosen day exists only for a record whose
   ``depart_date`` equals it exactly; otherwise ``selected`` is ``None`` (no estimate for
   that day) — another day's figure never takes its place.
7. **Other days.** Every other unambiguous date of the requested month, each with its own date,
   sorted by date only.
8. **Counts.** For a supported mode:
   ``received = rejected + missing_gate + route_mismatch + out_of_month + unsupported_trip_class +
   outside_date_window + duplicate_date + accepted``, and
   ``0 <= alias_route <= received - rejected - missing_gate - route_mismatch``.

What an estimate is not: ``amount`` is the provider's number as sent (``Decimal``, CHF), a
cached estimate (``price_kind = "cached_estimate"``), never multiplied or converted. It is
meant for one adult in economy and the whole route; it is not a guaranteed final price, and
baggage and seller extras may not be included. A cached observation, not a confirmed current
offer, and it says nothing about availability. Whether an amount leaves the service at all
is decided by ``FlightsService.estimate`` (FLIGHT_AMOUNTS_POLICY). ``found_at`` is kept on
each day exactly as parsed: the instant of the search that last updated the cached record,
never replaced by the answer's ``received_at``, the cache time or the time of this
normalization; ``FlightsService`` classifies it (``freshness.py``) and drops it with any
amount it hides. ``actual``, ``gate`` and the raw records are left out of this result: they
stay in the lower-level ``MonthMatrixRecord`` only. No extra request is ever made for a
neighbouring month.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Final, Literal

from app.modules.flights.freshness import ShownFreshness
from app.modules.flights.route_codes import is_alias
from app.modules.flights.schemas import Currency, MonthMatrixRecord, MonthMatrixResult

Cabin = Literal["economy", "business"]  # the Mini App's values (features/flights/searchForm)
CABINS: Final[tuple[Cabin, ...]] = ("economy", "business")
UnsupportedReason = Literal["unsupported_cabin", "unsupported_trip_type"]
PriceKind = Literal["cached_estimate"]
PRICE_KIND: Final[PriceKind] = "cached_estimate"
# month-matrix documentation: trip_class 0 — economy, 1 — business, 2 — first.
ECONOMY_TRIP_CLASS: Final = 0
# The search window: from today to today + 365 days, both included, in Europe/Zurich (the
# Mini App's horizon, features/flights/dates.ts). The one rule for the chosen day (router)
# and the other days (step 4b).
MAX_DAYS_AHEAD: Final = 365
# Invisible format characters disregarded, besides whitespace (``str.isspace``), when
# deciding whether a ``gate`` is empty (step 2a). An explicit, closed list:
# U+200B zero width space, U+200C zero width non-joiner, U+200D zero width joiner,
# U+2060 word joiner, U+FEFF zero width no-break space (BOM). Used only for the check;
# no character is removed from any value.
INVISIBLE_FORMAT_CHARS: Final = frozenset("\u200b\u200c\u200d\u2060\ufeff")


def in_date_window(day: date, today: date) -> bool:
    """``today <= day <= today + 365 days`` (``today``: the reference day in Zurich)."""
    return today <= day <= today + timedelta(days=MAX_DAYS_AHEAD)


@dataclass(frozen=True, slots=True)
class DayEstimate:
    """The cached estimate of one departure day (no ``actual`` or ``gate``)."""

    depart_date: date
    # As sent by the provider: never multiplied, rounded or converted. None only once
    # FlightsService.estimate has hidden it (FLIGHT_AMOUNTS_POLICY; T1/T2);
    # the normalization itself always sets it.
    amount: Decimal | None
    number_of_changes: int | None  # as sent; None when the answer did not give it
    # The record's found_at as parsed (aware UTC) or None when the answer had none.
    # Kept by the service only next to an amount it shows; else None.
    found_at: datetime | None = None
    # Set by FlightsService only next to a shown amount: "t1" or "t2"; else None.
    freshness: ShownFreshness | None = None


@dataclass(frozen=True, slots=True)
class EstimateCounts:
    """How the records of one answer were used. With a supported mode,
    ``received = rejected + missing_gate + route_mismatch + out_of_month + unsupported_trip_class +
    outside_date_window + duplicate_date + accepted``; ``alias_route`` is a part of the
    records of the route (not a term of that sum); with an unsupported one nothing is
    examined and every count is 0. Internal only: never part of the API answer."""

    received_records: int
    rejected_records: int  # unreadable
    missing_gate_records: int  # readable, but gate missing, null, empty or blank
    route_mismatch_records: int  # readable, but another origin or destination
    # Of the records of the route: kept through an approved alternative code.
    alias_route_records: int
    out_of_month_records: int  # right route, but depart_date outside the requested month
    unsupported_trip_class_records: int  # right route and month, trip_class not 0 (economy)
    outside_date_window_records: int  # economy, another day than the chosen one, out of window
    duplicate_date_records: int  # readable, right route, but their date is ambiguous
    accepted_records: int  # in ``selected`` or ``other_dates``


NO_COUNTS: Final = EstimateCounts(0, 0, 0, 0, 0, 0, 0, 0, 0, 0)


@dataclass(frozen=True, slots=True)
class FlightEstimate:
    """The normalized answer for a chosen departure day."""

    selected_date: date
    currency: Currency
    price_kind: PriceKind
    selected: DayEstimate | None  # only an exact date match; None = no estimate for that day
    other_dates: tuple[DayEstimate, ...]  # other days of the answer, each with its own date
    unsupported_reason: UnsupportedReason | None  # set → no estimate at all
    counts: EstimateCounts


def unsupported_reason(cabin: Cabin, one_way: bool) -> UnsupportedReason | None:
    """Why this mode gets no estimate, or ``None`` (checked before any record)."""
    if cabin not in CABINS:
        raise ValueError("unknown cabin")
    if type(one_way) is not bool:
        raise ValueError("one_way must be a bool")
    if cabin != "economy":
        return "unsupported_cabin"
    if not one_way:
        return "unsupported_trip_type"
    return None


def unsupported_estimate(
    selected_date: date, reason: UnsupportedReason, currency: Currency = "CHF"
) -> FlightEstimate:
    """The answer for an unsupported mode: no figures, the reason only."""
    return FlightEstimate(
        selected_date=selected_date,
        currency=currency,
        price_kind=PRICE_KIND,
        selected=None,
        other_dates=(),
        unsupported_reason=reason,
        counts=NO_COUNTS,
    )


def normalize_month_matrix(
    result: MonthMatrixResult,
    selected_date: date,
    cabin: Cabin,
    one_way: bool,
    *,
    today: date,
) -> FlightEstimate:
    """``result`` for the day ``selected_date`` (in the requested month), in the order of
    the module notes; ``today`` is the reference day in Europe/Zurich of the date window
    (step 4b). Raises ``ValueError`` (fixed text) on arguments that do not match the
    request: a day outside the requested month, or a round-trip request."""
    if type(selected_date) is not date:
        raise ValueError("selected_date must be a date")
    if type(today) is not date:
        raise ValueError("today must be a date")
    query, answer = result.query, result.answer

    # 1. Mode, before any record.
    reason = unsupported_reason(cabin, one_way)
    if reason is not None:
        return unsupported_estimate(selected_date, reason, answer.currency)
    if not query.one_way:
        raise ValueError("the request was not one-way")
    if (selected_date.year, selected_date.month) != (query.month.year, query.month.month):
        raise ValueError("selected_date is outside the requested month")

    # 2.-2a. Readable records (answer.records) with a gate only, before the
    # route, month, cabin, window and duplicate steps.
    with_gate = [r for r in answer.records if has_gate(r)]
    missing_gate = len(answer.records) - len(with_gate)

    # 3. Records of the requested route (codes from the request, compared as is), or of an
    # approved alternative code of a requested airport (route_codes).
    on_route: list[MonthMatrixRecord] = []
    route_mismatch = 0
    alias_route = 0
    for record in with_gate:
        origin_exact = record.origin == query.origin
        destination_exact = record.destination == query.destination
        origin_ok = origin_exact or is_alias(query.origin, record.origin)
        destination_ok = destination_exact or is_alias(query.destination, record.destination)
        if origin_ok and destination_ok:
            on_route.append(record)
            if not (origin_exact and destination_exact):
                alias_route += 1
        else:
            route_mismatch += 1

    # 4. The requested month (from the request), before any grouping.
    month = (query.month.year, query.month.month)
    in_month = [r for r in on_route if (r.depart_date.year, r.depart_date.month) == month]
    out_of_month = len(on_route) - len(in_month)

    # 4a. Economy records only (trip_class 0 by the documentation), before any grouping.
    economy = [r for r in in_month if _is_economy(r)]
    unsupported_trip_class = len(in_month) - len(economy)

    # 4b. Other days only inside the window [today, today + 365 days] (Europe/Zurich).
    in_window = [
        r for r in economy if r.depart_date == selected_date or in_date_window(r.depart_date, today)
    ]
    outside_date_window = len(economy) - len(in_window)

    # 5. One record per date; every record of an ambiguous date is left out.
    by_date: defaultdict[date, list[MonthMatrixRecord]] = defaultdict(list)
    for record in in_window:
        by_date[record.depart_date].append(record)
    duplicates = sum(len(group) for group in by_date.values() if len(group) > 1)
    single = {day: group[0] for day, group in by_date.items() if len(group) == 1}

    # 6.-7. The exact day, then the other days by date (never by found_at or price).
    selected = _day(single[selected_date]) if selected_date in single else None
    other_dates = tuple(_day(single[day]) for day in sorted(single) if day != selected_date)

    # 8. Counts.
    counts = EstimateCounts(
        received_records=answer.received_records,
        rejected_records=answer.rejected_records,
        missing_gate_records=missing_gate,
        route_mismatch_records=route_mismatch,
        alias_route_records=alias_route,
        out_of_month_records=out_of_month,
        unsupported_trip_class_records=unsupported_trip_class,
        outside_date_window_records=outside_date_window,
        duplicate_date_records=duplicates,
        accepted_records=len(single),
    )
    return FlightEstimate(
        selected_date=selected_date,
        currency=answer.currency,
        price_kind=PRICE_KIND,
        selected=selected,
        other_dates=other_dates,
        unsupported_reason=None,
        counts=counts,
    )


def has_gate(record: MonthMatrixRecord) -> bool:
    """``gate`` is a string with at least one character that is neither whitespace nor in
    ``INVISIBLE_FORMAT_CHARS`` (step 2a). A missing or ``null`` gate is ``None`` after
    parsing; a gate of another type never gets here (the record is unreadable).
    Only presence is checked, the value is not changed: a non-empty gate proves
    nothing about an offer."""
    gate = record.gate
    if not isinstance(gate, str):
        return False
    return any(not char.isspace() and char not in INVISIBLE_FORMAT_CHARS for char in gate)


def _is_economy(record: MonthMatrixRecord) -> bool:
    """Exactly the int 0 (a bool is never taken for a number)."""
    return type(record.trip_class) is int and record.trip_class == ECONOMY_TRIP_CLASS


def _day(record: MonthMatrixRecord) -> DayEstimate:
    return DayEstimate(
        depart_date=record.depart_date,
        amount=record.value,
        number_of_changes=record.number_of_changes,
        found_at=record.found_at,
    )
