"""Parser of OJP 2.0 responses.

Sources of the structure (no element is invented):

* the OJP 2.0 XSD, VDVde/OJP tag ``v2.0`` / branch ``release/2.0`` (``OJP.xsd``,
  ``OJP/OJP_Trips.xsd``, ``OJP/OJP_JourneySupport.xsd``, ``OJP/OJP_Common.xsd``,
  ``OJP/OJP_RequestSupport.xsd``), read 2026-12-08;
* real Swiss OJP 2.0 responses from openTdataCH/ojp-js (MIT), kept unchanged in
  ``tests/fixtures/ojp`` (see its README for source, commit and license).

Document: root ``OJP`` in ``http://www.vdv.de/ojp`` with ``version="2.0"`` →
``OJPResponse`` → ``siri:ServiceDelivery`` → exactly one ``OJPLocationInformationDelivery``
or ``OJPTripDelivery``. SIRI elements (``StopPointRef``, ``LineRef``, ``Status``,
``Longitude`` …) are in ``http://www.siri.org.uk/siri``.

Safety: input must be ``bytes`` of at most ``MAX_RESPONSE_BYTES``; it is parsed with
``defusedxml`` with DTDs, entity declarations and external references forbidden — OJP
responses need none of them, so any of them is refused before anything is read.

Errors:

* ``OjpParseError`` — the document itself is unusable (too large, not XML, forbidden XML,
  not an OJP 2.0 response of the expected kind); a fixed reason, never input data;
* ``OjpServiceError`` — the delivery says ``siri:Status`` = false; carries only the problem
  codes (values of ``*ProblemType`` elements in ``ErrorCondition``, e.g.
  ``OJPGENERIC_OTHER``), never free text. Which codes mean "nothing found" is **not
  decided here**: the official examples are not uniform and the Swiss service has not been
  checked yet;
* a delivery with ``Status`` true (or absent) is a result even when it carries
  ``ErrorCondition`` codes (the OJP examples show non-fatal problems this way); the codes
  are returned in ``problem_codes``;
* no ``TripResult`` / ``PlaceResult`` at all is an empty result (``TripResult`` has
  ``minOccurs="0"`` in the XSD).

Item by item: a ``PlaceResult`` or ``TripResult`` whose required data is missing or invalid
(e.g. a time without a time zone, an unknown boolean, a leg with no leg type) is left out
and counted in ``skipped``; the rest of the response is still used. A ``ContinuousLeg`` is
kept as an ``UnsupportedLeg``.

Pure: no I/O, no logging.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final
from xml.etree.ElementTree import Element, ParseError

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring

from app.modules.trains.models import (
    ZURICH,
    Leg,
    PlaceRef,
    ServiceTime,
    Station,
    StationSearchResult,
    StopCall,
    TimedLeg,
    TrainConnection,
    TransferLeg,
    TripSearchResult,
    UnsupportedLeg,
)

OJP_NS: Final = "http://www.vdv.de/ojp"
SIRI_NS: Final = "http://www.siri.org.uk/siri"
OJP_VERSION: Final = "2.0"
# Provisional bound (the copied trip
# response is 74 KB with shortened leg tracks).
MAX_RESPONSE_BYTES: Final = 4 * 1024 * 1024
MAX_REF_LENGTH: Final = 256  # identifiers are opaque, but not unbounded
MAX_TEXT_LENGTH: Final = 512

_NS: Final = {"o": OJP_NS, "s": SIRI_NS}
_LOCATION_DELIVERY: Final = "OJPLocationInformationDelivery"
_TRIP_DELIVERY: Final = "OJPTripDelivery"
_LEG_TYPES: Final = ("TimedLeg", "TransferLeg", "ContinuousLeg")
_PROBLEM_CODE: Final = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_DATETIME: Final = re.compile(
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})"
)
# xs:duration without years and months (their length in days is not fixed).
_DURATION: Final = re.compile(
    r"P(?:(\d{1,4})D)?(?:T(?:(\d{1,4})H)?(?:(\d{1,6})M)?(?:(\d{1,7})(?:\.(\d{1,9}))?S)?)?"
)
_TRUE: Final = frozenset({"true", "1"})
_FALSE: Final = frozenset({"false", "0"})


class OjpParseErrorReason(StrEnum):
    NOT_BYTES = "not_bytes"
    TOO_LARGE = "too_large"
    FORBIDDEN_XML = "forbidden_xml"  # DTD, entity declaration or external reference
    MALFORMED_XML = "malformed_xml"
    UNEXPECTED_DOCUMENT = "unexpected_document"  # not an OJP 2.0 response of this kind


class OjpParseError(Exception):
    """The response cannot be used. A fixed message per reason, never input data."""

    def __init__(self, reason: OjpParseErrorReason) -> None:
        self.reason = reason
        super().__init__(f"OJP response rejected: {reason}")


class OjpServiceError(Exception):
    """The OJP delivery reported failure (``siri:Status`` false)."""

    def __init__(self, problem_codes: tuple[str, ...]) -> None:
        self.problem_codes = problem_codes
        super().__init__("OJP reported an error: " + (", ".join(problem_codes) or "no code"))


class _Invalid(Exception):
    """One result item is unusable; it is skipped (internal)."""


# --- public entry points ------------------------------------------------------------------


def parse_location_information(data: bytes) -> StationSearchResult:
    """Stations of an ``OJPLocationInformationDelivery`` (response to a LIR)."""
    delivery = _delivery(data, _LOCATION_DELIVERY)
    problems = _problem_codes(delivery)
    stations: list[Station] = []
    other_places = 0
    skipped = 0
    for result in delivery.findall("o:PlaceResult", _NS):
        place = result.find("o:Place", _NS)
        if place is not None and place.find("o:StopPlace", _NS) is None:
            other_places += 1
            continue
        try:
            stations.append(_station(place))
        except _Invalid:
            skipped += 1
    return StationSearchResult(tuple(stations), other_places, skipped, problems)


def parse_trip(data: bytes) -> TripSearchResult:
    """Connections of an ``OJPTripDelivery`` (response to a TripRequest)."""
    delivery = _delivery(data, _TRIP_DELIVERY)
    problems = list(_problem_codes(delivery))
    connections: list[TrainConnection] = []
    skipped = 0
    for result in delivery.findall("o:TripResult", _NS):
        problems.extend(_problem_codes(result))
        try:
            connections.append(_connection(result.find("o:Trip", _NS)))
        except _Invalid:
            skipped += 1
    return TripSearchResult(tuple(connections), skipped, tuple(dict.fromkeys(problems)))


# --- document ---------------------------------------------------------------------------------


def _delivery(data: bytes, delivery_name: str) -> Element:
    if not isinstance(data, bytes | bytearray):
        raise OjpParseError(OjpParseErrorReason.NOT_BYTES)
    if len(data) > MAX_RESPONSE_BYTES:
        raise OjpParseError(OjpParseErrorReason.TOO_LARGE)
    try:
        root = fromstring(bytes(data), forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException:
        raise OjpParseError(OjpParseErrorReason.FORBIDDEN_XML) from None
    except (ParseError, ValueError, LookupError):  # e.g. an unknown encoding declaration
        raise OjpParseError(OjpParseErrorReason.MALFORMED_XML) from None

    if root.tag != f"{{{OJP_NS}}}OJP" or root.get("version") != OJP_VERSION:
        raise OjpParseError(OjpParseErrorReason.UNEXPECTED_DOCUMENT)
    responses = root.findall("o:OJPResponse", _NS)
    if len(responses) != 1:
        raise OjpParseError(OjpParseErrorReason.UNEXPECTED_DOCUMENT)
    services = responses[0].findall("s:ServiceDelivery", _NS)
    if len(services) != 1:
        raise OjpParseError(OjpParseErrorReason.UNEXPECTED_DOCUMENT)
    service = services[0]
    if _status_is_false(service):
        raise OjpServiceError(_problem_codes(service))
    deliveries = service.findall(f"o:{delivery_name}", _NS)
    if len(deliveries) != 1:
        raise OjpParseError(OjpParseErrorReason.UNEXPECTED_DOCUMENT)
    delivery = deliveries[0]
    if _status_is_false(delivery):
        raise OjpServiceError(_problem_codes(delivery))
    return delivery


def _status_is_false(element: Element) -> bool:
    status = element.find("s:Status", _NS)
    if status is None:
        return False
    value = (status.text or "").strip()
    if value in _TRUE:
        return False
    if value in _FALSE:
        return True
    raise OjpParseError(OjpParseErrorReason.UNEXPECTED_DOCUMENT)


def _problem_codes(element: Element) -> tuple[str, ...]:
    """``*ProblemType`` values of the ``ErrorCondition`` children (OJP or SIRI namespace).

    Only code-shaped values are returned; free text (``ErrorText``, ``Details``) never is.
    """
    codes: list[str] = []
    conditions = element.findall("o:ErrorCondition", _NS) + element.findall("s:ErrorCondition", _NS)
    for condition in conditions:
        for node in condition.iter():
            if _local(node.tag).endswith("ProblemType"):
                value = (node.text or "").strip()
                codes.append(value if _PROBLEM_CODE.fullmatch(value) else "UNRECOGNIZED")
    return tuple(dict.fromkeys(codes))


# --- stations ---------------------------------------------------------------------------------


def _station(place: Element | None) -> Station:
    if place is None:
        raise _Invalid
    stop = _required(place.find("o:StopPlace", _NS))
    latitude, longitude = _position(place.find("o:GeoPosition", _NS))
    modes = tuple(
        mode
        for mode in (_optional_text(m, "o:PtMode") for m in place.findall("o:Mode", _NS))
        if mode is not None
    )
    return Station(
        stop_place_ref=_ref(stop, "o:StopPlaceRef"),
        name=_international_text(stop, "o:StopPlaceName"),
        display_name=_optional_international_text(place, "o:Name"),
        latitude=latitude,
        longitude=longitude,
        modes=modes,
    )


def _position(element: Element | None) -> tuple[float | None, float | None]:
    if element is None:
        return None, None
    latitude = _float(element, "s:Latitude")
    longitude = _float(element, "s:Longitude")
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise _Invalid
    return latitude, longitude


def _float(parent: Element, path: str) -> float:
    try:
        value = float(_text(parent, path))
    except ValueError:
        raise _Invalid from None
    if not math.isfinite(value):
        raise _Invalid
    return value


# --- trips ------------------------------------------------------------------------------------


def _connection(trip: Element | None) -> TrainConnection:
    if trip is None:
        raise _Invalid
    start_time = _datetime(_text(trip, "o:StartTime"))
    end_time = _datetime(_text(trip, "o:EndTime"))
    if end_time < start_time:
        raise _Invalid
    legs = tuple(_leg(leg) for leg in trip.findall("o:Leg", _NS))
    if not legs:
        raise _Invalid
    return TrainConnection(
        trip_id=_ref(trip, "o:Id"),
        start_time=start_time,
        end_time=end_time,
        duration=_duration(_text(trip, "o:Duration")),
        transfers=_non_negative_int(_text(trip, "o:Transfers")),
        legs=legs,
        cancelled=_flag(trip, "o:Cancelled"),
        infeasible=_flag(trip, "o:Infeasible"),
        delayed=_flag(trip, "o:Delayed"),
        deviation=_flag(trip, "o:Deviation"),
        unplanned=_flag(trip, "o:Unplanned"),
    )


def _leg(leg: Element) -> Leg:
    leg_id = _ref(leg, "o:Id")
    duration = _optional(leg, "o:Duration", _duration)
    present = [(name, leg.find(f"o:{name}", _NS)) for name in _LEG_TYPES]
    found = [(name, element) for name, element in present if element is not None]
    if len(found) != 1:
        raise _Invalid
    name, element = found[0]
    if name == "TimedLeg":
        return _timed_leg(element, leg_id, duration)
    if name == "TransferLeg":
        return _transfer_leg(element, leg_id)
    return UnsupportedLeg(kind="unsupported", leg_id=leg_id, leg_type=name, duration=duration)


def _timed_leg(element: Element, leg_id: str, duration: timedelta | None) -> TimedLeg:
    service = _required(element.find("o:Service", _NS))
    mode = service.find("o:Mode", _NS)
    return TimedLeg(
        kind="timed",
        leg_id=leg_id,
        duration=duration,
        board=_call(element.find("o:LegBoard", _NS), arrival=False, departure=True),
        intermediate=tuple(
            _call(call, arrival=True, departure=True)
            for call in element.findall("o:LegIntermediate", _NS)
        ),
        alight=_call(element.find("o:LegAlight", _NS), arrival=True, departure=False),
        mode=None if mode is None else _optional_text(mode, "o:PtMode"),
        submode=None if mode is None else _submode(mode),
        service_name=_international_text(service, "o:PublishedServiceName"),
        train_number=_optional_text(service, "o:TrainNumber"),
        line_ref=_optional_text(service, "s:LineRef"),
        journey_ref=_ref(service, "o:JourneyRef"),
        operating_day=_ref(service, "o:OperatingDayRef"),
        destination=_optional_international_text(service, "o:DestinationText"),
        cancelled=_flag(service, "o:Cancelled"),
        unplanned=_flag(service, "o:Unplanned"),
        deviation=_flag(service, "o:Deviation"),
    )


def _call(element: Element | None, *, arrival: bool, departure: bool) -> StopCall:
    """LegBoard needs a departure, LegAlight an arrival, LegIntermediate both (XSD)."""
    call = _required(element)
    arrival_time = _service_time(call.find("o:ServiceArrival", _NS))
    departure_time = _service_time(call.find("o:ServiceDeparture", _NS))
    if (arrival and arrival_time is None) or (departure and departure_time is None):
        raise _Invalid
    return StopCall(
        stop_point_ref=_ref(call, "s:StopPointRef"),
        name=_international_text(call, "o:StopPointName"),
        planned_quay=_optional_international_text(call, "o:PlannedQuay"),
        estimated_quay=_optional_international_text(call, "o:EstimatedQuay"),
        arrival=arrival_time if arrival else None,
        departure=departure_time if departure else None,
        not_serviced=_flag(call, "o:NotServicedStop"),
    )


def _service_time(element: Element | None) -> ServiceTime | None:
    if element is None:
        return None
    return ServiceTime(
        timetabled=_datetime(_text(element, "o:TimetabledTime")),
        estimated=_optional(element, "o:EstimatedTime", _datetime),
    )


def _submode(mode: Element) -> str | None:
    for child in mode:
        if child.tag.startswith(f"{{{SIRI_NS}}}") and _local(child.tag).endswith("Submode"):
            return _bounded((child.text or "").strip(), MAX_TEXT_LENGTH) or None
    return None


def _transfer_leg(element: Element, leg_id: str) -> TransferLeg:
    transfer_types = tuple(
        _bounded((node.text or "").strip(), MAX_TEXT_LENGTH)
        for node in element.findall("o:TransferType", _NS)
    )
    if not transfer_types or not all(transfer_types):
        raise _Invalid
    return TransferLeg(
        kind="transfer",
        leg_id=leg_id,
        transfer_types=transfer_types,
        start=_place_ref(element.find("o:LegStart", _NS)),
        end=_place_ref(element.find("o:LegEnd", _NS)),
        duration=_duration(_text(element, "o:Duration")),
        walk_duration=_optional(element, "o:WalkDuration", _duration),
    )


def _place_ref(element: Element | None) -> PlaceRef:
    place = _required(element)
    return PlaceRef(
        stop_point_ref=_optional_ref(place, "s:StopPointRef"),
        stop_place_ref=_optional_ref(place, "o:StopPlaceRef"),
        name=_optional_international_text(place, "o:Name"),
    )


# --- values -----------------------------------------------------------------------------------


def _datetime(value: str) -> datetime:
    """xs:dateTime with an explicit offset (``Z`` or ``±hh:mm``) → aware Europe/Zurich."""
    match = _DATETIME.fullmatch(value)
    if match is None:
        raise _Invalid  # also every time without a time zone
    base, fraction, offset = match.groups()
    text = base + (f".{fraction[:6].ljust(6, '0')}" if fraction else "")
    text += "+00:00" if offset == "Z" else offset
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise _Invalid from None
    if parsed.tzinfo is None:  # pragma: no cover - the pattern always has an offset
        raise _Invalid
    return parsed.astimezone(ZURICH)


def _duration(value: str) -> timedelta:
    match = _DURATION.fullmatch(value)
    if match is None or value in {"P", "PT"} or value.endswith("T"):
        raise _Invalid
    days, hours, minutes, seconds, fraction = match.groups()
    total = timedelta(
        days=int(days or 0),
        hours=int(hours or 0),
        minutes=int(minutes or 0),
        seconds=int(seconds or 0),
        microseconds=int(fraction[:6].ljust(6, "0")) if fraction else 0,
    )
    return total


def _non_negative_int(value: str) -> int:
    if not value.isascii() or not value.isdigit() or len(value) > 4:
        raise _Invalid
    return int(value)


def _flag(parent: Element, path: str) -> bool:
    """xs:boolean element, ``False`` when absent (the OJP 2.0 default)."""
    node = parent.find(path, _NS)
    if node is None:
        return False
    value = (node.text or "").strip()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise _Invalid


# --- text helpers ------------------------------------------------------------------------------


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _required(element: Element | None) -> Element:
    if element is None:
        raise _Invalid
    return element


def _bounded(value: str, limit: int) -> str:
    if len(value) > limit or any(ord(char) < 32 for char in value):
        raise _Invalid
    return value


def _text(parent: Element, path: str) -> str:
    node = parent.find(path, _NS)
    value = "" if node is None else (node.text or "").strip()
    if not value:
        raise _Invalid
    return _bounded(value, MAX_TEXT_LENGTH)


def _optional_text(parent: Element, path: str) -> str | None:
    node = parent.find(path, _NS)
    value = "" if node is None else (node.text or "").strip()
    return _bounded(value, MAX_TEXT_LENGTH) if value else None


def _ref(parent: Element, path: str) -> str:
    """An identifier: an opaque, non-empty, bounded string."""
    return _bounded(_text(parent, path), MAX_REF_LENGTH)


def _optional_ref(parent: Element, path: str) -> str | None:
    value = _optional_text(parent, path)
    return None if value is None else _bounded(value, MAX_REF_LENGTH)


def _international_text(parent: Element, path: str) -> str:
    value = _optional_international_text(parent, path)
    if value is None:
        raise _Invalid
    return value


def _optional_international_text(parent: Element, path: str) -> str | None:
    """InternationalTextStructure: the first non-empty ``Text`` (one language per request)."""
    node = parent.find(path, _NS)
    if node is None:
        return None
    for text in node.findall("o:Text", _NS):
        value = " ".join((text.text or "").split())
        if value:
            return _bounded(value, MAX_TEXT_LENGTH)
    return None


def _optional[T](parent: Element, path: str, convert: Callable[[str], T]) -> T | None:
    node = parent.find(path, _NS)
    if node is None:
        return None
    value = (node.text or "").strip()
    if not value:
        raise _Invalid
    return convert(value)
