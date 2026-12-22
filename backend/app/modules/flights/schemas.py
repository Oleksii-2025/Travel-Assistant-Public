"""Request and response DTOs of ``GET /v2/prices/month-matrix``.

**Request** — ``MonthMatrixQuery``: only parameters documented for this method. Every
required value is given explicitly; nothing is filled in by default. ``market`` is not part
of the query: one client is built for exactly one market (``client.py``).

**Response** — ``parse_month_matrix`` turns the decoded JSON into ``MonthMatrixRecord``
values, field by field, without guessing:

* Fields are kept as Travelpayouts sent them, typed. ``value`` is the number in the answer,
  for one adult and the whole route, one way or return as ``one_way`` asks. It is a cached
  figure, never called a ticket price, a guaranteed or a final amount. ``actual`` is kept
  but says nothing about freshness. ``trip_class`` is kept as a number and is not mapped to
  a cabin. ``gate`` is kept as sent.
* ``found_at`` is the instant written in the answer, as an aware UTC ``datetime``. A value
  of exactly ``T00:00:00Z`` is kept as such (``found_at_is_midnight_utc``); it is neither
  shifted nor treated as a confirmed time of finding.
* Absent or ``null`` optional fields are ``None``. ``return_date`` is ``None`` also for the
  empty string, as one-way answers may carry it.
* A record has no currency of its own: the currency is the top-level field of the answer,
  which must match the requested one (else the whole answer is refused).
* Unknown extra fields (``distance``, ``duration``, ``show_to_affiliates``, ...) are ignored.
* A record that cannot be read (no valid ``depart_date`` or ``value``, or a field of the
  wrong type) is left out and counted in ``rejected_records``; so is a record whose
  ``value`` is outside ``0 < value <= MAX_VALUE`` (project rule: one record,
  strictly above 0 and at most 10 000 CHF, both checked as ``Decimal``); an answer whose
  top level is wrong is refused as a whole (``MonthMatrixFormatError``).
* Three outcomes: an empty ``data`` list is a normal answer without records;
  some readable records give a partial answer (``received_records`` entries were sent,
  ``rejected_records`` of them left out); ``data`` with entries none of which can be read
  is refused as a whole (``all_records_rejected``), never returned as an empty answer that
  could pass for "no data". ``data`` missing or not a list is a top-level error.

Messages and reasons are fixed codes: they never contain values from the answer.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any, Final, Literal

IATA: Final = re.compile(r"[A-Z]{3}")
ISO_DATE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")
MAX_LIMIT: Final = 31  # a month has at most 31 days (documentation: use 31 for such months)
MAX_TRIP_DURATION: Final = 52  # weeks; our own bound, not a documented limit
# Highest accepted ``value`` of one record, included (project rule; the
# currency is the requested one, CHF). Not a documented limit of Travelpayouts.
MAX_VALUE: Final = Decimal(10_000)

Currency = Literal["CHF"]
# The value sent in the query and expected back in the answer's top-level "currency".
API_CURRENCY: Final[dict[str, str]] = {"CHF": "chf"}


class MonthMatrixQueryError(ValueError):
    """Invalid query; ``reason`` is a fixed code, the input is never echoed."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class MonthMatrixFormatError(ValueError):
    """The answer cannot be used as a whole; ``reason`` is a fixed code. For
    ``all_records_rejected``, ``rejected_records`` is how many entries were left out (a
    count only: never their content)."""

    def __init__(self, reason: str, *, rejected_records: int = 0) -> None:
        super().__init__(reason)
        self.rejected_records = rejected_records
        self.reason = reason


@dataclass(frozen=True, slots=True)
class MonthMatrixQuery:
    """One ``month-matrix`` request (without ``market``, which belongs to the client)."""

    origin: str
    destination: str
    month: date  # the first day of the month
    currency: Currency
    one_way: bool
    limit: int
    trip_duration: int | None = None  # weeks; sent only when given
    show_to_affiliates: bool | None = None  # sent only when given

    def __post_init__(self) -> None:
        for code in (self.origin, self.destination):
            if not isinstance(code, str) or IATA.fullmatch(code) is None:
                raise MonthMatrixQueryError("invalid_iata")
        if self.origin == self.destination:
            raise MonthMatrixQueryError("same_place")
        if type(self.month) is not date or self.month.day != 1:
            raise MonthMatrixQueryError("invalid_month")
        if self.currency not in API_CURRENCY:
            raise MonthMatrixQueryError("invalid_currency")
        if type(self.one_way) is not bool:
            raise MonthMatrixQueryError("invalid_one_way")
        if type(self.limit) is not int or not 1 <= self.limit <= MAX_LIMIT:
            raise MonthMatrixQueryError("invalid_limit")
        if self.trip_duration is not None and (
            type(self.trip_duration) is not int or not 1 <= self.trip_duration <= MAX_TRIP_DURATION
        ):
            raise MonthMatrixQueryError("invalid_trip_duration")
        if self.show_to_affiliates is not None and type(self.show_to_affiliates) is not bool:
            raise MonthMatrixQueryError("invalid_show_to_affiliates")

    @classmethod
    def month_of(cls, value: str) -> date:
        """``YYYY-MM-DD`` text of the first day of a month → ``date`` (else an error)."""
        if not isinstance(value, str) or ISO_DATE.fullmatch(value) is None:
            raise MonthMatrixQueryError("invalid_month")
        try:
            day = date.fromisoformat(value)
        except ValueError:
            raise MonthMatrixQueryError("invalid_month") from None
        if day.day != 1:
            raise MonthMatrixQueryError("invalid_month")
        return day

    def params(self, market: str) -> list[tuple[str, str]]:
        """Query parameters in a fixed order. Never contains a token."""
        params = [
            ("origin", self.origin),
            ("destination", self.destination),
            ("month", self.month.isoformat()),
            ("currency", API_CURRENCY[self.currency]),
            ("market", market),
            ("one_way", "true" if self.one_way else "false"),
            ("limit", str(self.limit)),
        ]
        if self.trip_duration is not None:
            params.append(("trip_duration", str(self.trip_duration)))
        if self.show_to_affiliates is not None:
            params.append(("show_to_affiliates", "true" if self.show_to_affiliates else "false"))
        return params


@dataclass(frozen=True, slots=True)
class MonthMatrixRecord:
    """One entry of ``data`` as sent (see the module notes for what is not assumed)."""

    depart_date: date
    # The number in the answer: one adult, economy, whole route per one_way; not a
    # guaranteed or final amount.
    value: Decimal
    origin: str | None
    destination: str | None
    return_date: date | None
    found_at: datetime | None  # aware, UTC, exactly the instant written in the answer
    actual: bool | None  # kept as sent; NOT a freshness flag
    trip_class: int | None  # kept as sent; not mapped to a cabin
    number_of_changes: int | None
    gate: str | None  # kept as sent ("" stays "")

    @property
    def found_at_is_midnight_utc(self) -> bool:
        """``found_at`` is exactly 00:00:00 UTC (never taken as a time of a search)."""
        return self.found_at is not None and self.found_at.time() == time(0, 0)


@dataclass(frozen=True, slots=True)
class MonthMatrixAnswer:
    """The usable part of one answer."""

    currency: Currency  # from the answer's top level, equal to the requested currency
    records: tuple[MonthMatrixRecord, ...]
    rejected_records: int  # entries of "data" that could not be read
    received_records: int  # entries of "data" as sent: len(records) + rejected_records


@dataclass(frozen=True, slots=True)
class MonthMatrixResult:
    """One answer, with the request context it belongs to (built by the client; defined
    here, without HTTP, so normalization can use it)."""

    query: MonthMatrixQuery
    market: str
    answer: MonthMatrixAnswer
    received_at: datetime  # when this server received the answer; not the age of a price


class _BadRecord(Exception):
    pass


def parse_month_matrix(body: object, *, currency: Currency) -> MonthMatrixAnswer:
    """Read a decoded ``month-matrix`` answer requested in ``currency``."""
    if not isinstance(body, dict):
        raise MonthMatrixFormatError("not_an_object")
    if body.get("success") is not True:
        raise MonthMatrixFormatError("success_false")
    data = body.get("data")
    if not isinstance(data, list):
        raise MonthMatrixFormatError("data_not_a_list")
    answer_currency = body.get("currency")
    if not isinstance(answer_currency, str):
        raise MonthMatrixFormatError("currency_missing")
    if answer_currency.lower() != API_CURRENCY[currency]:
        raise MonthMatrixFormatError("currency_mismatch")
    records: list[MonthMatrixRecord] = []
    rejected = 0
    for item in data:
        try:
            records.append(_record(item))
        except _BadRecord:
            rejected += 1
    if data and not records:  # entries were sent and none could be read: not "no data"
        raise MonthMatrixFormatError("all_records_rejected", rejected_records=rejected)
    return MonthMatrixAnswer(
        currency=currency,
        records=tuple(records),
        rejected_records=rejected,
        received_records=len(data),
    )


def _record(item: object) -> MonthMatrixRecord:
    if not isinstance(item, dict):
        raise _BadRecord
    depart_date = _date(item.get("depart_date"))
    if depart_date is None:
        raise _BadRecord
    return MonthMatrixRecord(
        depart_date=depart_date,
        value=_value(item.get("value")),
        origin=_optional(item, "origin", str),
        destination=_optional(item, "destination", str),
        return_date=_return_date(item.get("return_date")),
        found_at=_instant(item.get("found_at")),
        actual=_optional(item, "actual", bool),
        trip_class=_optional_int(item, "trip_class"),
        number_of_changes=_optional_int(item, "number_of_changes"),
        gate=_optional(item, "gate", str),
    )


def _date(value: object) -> date | None:
    if not isinstance(value, str) or ISO_DATE.fullmatch(value) is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _return_date(value: object) -> date | None:
    if value is None or value == "":
        return None
    parsed = _date(value)
    if parsed is None:
        raise _BadRecord
    return parsed


def _value(value: object) -> Decimal:
    """A JSON number (never a string or bool) in ``0 < value <= MAX_VALUE``, as ``Decimal``
    (a float through its shortest ``repr``, so ``10000.01`` stays ``10000.01``)."""
    if type(value) is int:
        amount = Decimal(value)
    elif type(value) is float and math.isfinite(value):
        amount = Decimal(str(value))
    else:
        raise _BadRecord
    if not 0 < amount <= MAX_VALUE:
        raise _BadRecord
    return amount


def _instant(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 40:
        raise _BadRecord
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _BadRecord from None
    if parsed.tzinfo is None:  # a time without a zone cannot be placed: never guessed
        raise _BadRecord
    try:
        return parsed.astimezone(UTC)
    except OverflowError:  # e.g. 9999-12-31T23:59:59-01:00: no UTC instant exists
        raise _BadRecord from None


def _optional[T](item: dict[str, Any], key: str, kind: type[T]) -> T | None:
    value = item.get(key)
    if value is None:
        return None
    if type(value) is not kind:
        raise _BadRecord
    return value


def _optional_int(item: dict[str, Any], key: str) -> int | None:
    value = item.get(key)
    if value is None:
        return None
    if type(value) is not int:  # bool is not accepted as a number
        raise _BadRecord
    return value
