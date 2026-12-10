"""Bodies of OJP 2.0 requests.

Only elements shown in the operator's OJP 2.0 request examples are used (opentransportdata
cookbook pages "OJPLocationInformationRequest 2.0" and "OJPTripRequest 2.0", read
2026-12-08; same structure as VDVde/OJP ``release/2.0`` ``examples/functions``):

* LIR: ``siri:ServiceRequest`` (``siri:ServiceRequestContext/siri:Language``,
  ``siri:RequestTimestamp``, ``siri:RequestorRef``) → ``OJPLocationInformationRequest``
  (``siri:RequestTimestamp``, ``siri:MessageIdentifier``, ``InitialInput/Name``,
  ``Restrictions/Type`` = ``stop``, ``Restrictions/NumberOfResults``);
* TR: ``OJPTripRequest`` with ``Origin/PlaceRef`` (``StopPlaceRef`` + ``Name/Text``) and
  ``Origin/DepArrTime``, ``Destination/PlaceRef``, ``Params`` (``NumberOfResults``,
  ``IncludeIntermediateStops``, ``IncludeTrackSections`` and ``IncludeLegProjection``
  set to false to keep answers small).

Not built yet, because no checked example shows it: a search by **arrival** time (the
``arrival`` parameter) and ``UseRealtimeData`` (the service default is used).

Times are sent in UTC with seconds and ``Z`` (the cookbook: a DateTime without a proper
ISO 8601 form is taken as local time). Every text value is XML-escaped; identifiers are
passed through as opaque strings.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Final
from xml.sax.saxutils import escape

from app.modules.trains.providers.ojp_parser import OJP_NS, OJP_VERSION, SIRI_NS

# Languages of the OJP texts; the interface language "ru" has no OJP equivalent here.
OJP_LANGUAGES: Final = frozenset({"de", "fr", "it", "en"})
MAX_RESULTS: Final = 20
MAX_TEXT: Final = 256


class OjpRequestError(ValueError):
    """Invalid request parameters (a programming error of the caller); no values echoed."""


def location_information_request(
    text: str,
    *,
    requestor_ref: str,
    language: str,
    number_of_results: int,
    now: datetime,
    message_id: str | None = None,
) -> bytes:
    """A LIR for stop places whose name matches ``text``."""
    body = (
        "<OJPLocationInformationRequest>"
        f"<siri:RequestTimestamp>{_utc(now)}</siri:RequestTimestamp>"
        f"<siri:MessageIdentifier>{_message_id(message_id)}</siri:MessageIdentifier>"
        f"<InitialInput><Name>{_text(text)}</Name></InitialInput>"
        "<Restrictions><Type>stop</Type>"
        f"<NumberOfResults>{_count(number_of_results)}</NumberOfResults>"
        "</Restrictions>"
        "</OJPLocationInformationRequest>"
    )
    return _envelope(body, requestor_ref=requestor_ref, language=language, now=now)


def trip_request(
    *,
    origin_ref: str,
    origin_name: str,
    destination_ref: str,
    destination_name: str,
    departure: datetime,
    requestor_ref: str,
    language: str,
    number_of_results: int,
    now: datetime,
    message_id: str | None = None,
) -> bytes:
    """A TR between two stop places (``StopPlaceRef`` from a LIR), leaving at ``departure``."""
    body = (
        "<OJPTripRequest>"
        f"<siri:RequestTimestamp>{_utc(now)}</siri:RequestTimestamp>"
        f"<siri:MessageIdentifier>{_message_id(message_id)}</siri:MessageIdentifier>"
        f"<Origin>{_place_ref(origin_ref, origin_name)}"
        f"<DepArrTime>{_utc(departure)}</DepArrTime></Origin>"
        f"<Destination>{_place_ref(destination_ref, destination_name)}</Destination>"
        "<Params>"
        # xs:sequence order of TripParamStructure (OJP 2.0 XSD): BaseTripPolicyGroup
        # (NumberOfResults), BaseTripContentFilterGroup (IncludeTrackSections,
        # IncludeLegProjection), then TripContentFilterGroup (IncludeIntermediateStops).
        f"<NumberOfResults>{_count(number_of_results)}</NumberOfResults>"
        "<IncludeTrackSections>false</IncludeTrackSections>"
        "<IncludeLegProjection>false</IncludeLegProjection>"
        "<IncludeIntermediateStops>true</IncludeIntermediateStops>"
        "</Params>"
        "</OJPTripRequest>"
    )
    return _envelope(body, requestor_ref=requestor_ref, language=language, now=now)


def _envelope(body: str, *, requestor_ref: str, language: str, now: datetime) -> bytes:
    if language not in OJP_LANGUAGES:
        raise OjpRequestError("unsupported OJP language")
    document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<OJP xmlns="{OJP_NS}" xmlns:siri="{SIRI_NS}" version="{OJP_VERSION}">'
        "<OJPRequest><siri:ServiceRequest>"
        "<siri:ServiceRequestContext>"
        f"<siri:Language>{language}</siri:Language>"
        "</siri:ServiceRequestContext>"
        f"<siri:RequestTimestamp>{_utc(now)}</siri:RequestTimestamp>"
        f"<siri:RequestorRef>{_text(requestor_ref)}</siri:RequestorRef>"
        f"{body}"
        "</siri:ServiceRequest></OJPRequest></OJP>"
    )
    return document.encode("utf-8")


def _place_ref(ref: str, name: str) -> str:
    return (
        f"<PlaceRef><StopPlaceRef>{_text(ref)}</StopPlaceRef>"
        f"<Name><Text>{_text(name)}</Text></Name></PlaceRef>"
    )


def _utc(moment: datetime) -> str:
    if not isinstance(moment, datetime) or moment.tzinfo is None or moment.utcoffset() is None:
        raise OjpRequestError("times must be timezone-aware")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(value: str) -> str:
    if not isinstance(value, str):
        raise OjpRequestError("text values must be strings")
    value = value.strip()
    if not value or len(value) > MAX_TEXT or any(_not_xml_text(c) for c in value):
        raise OjpRequestError("text value is empty, too long or has invalid characters")
    return escape(value, {'"': "&quot;"})


def _not_xml_text(char: str) -> bool:
    """Control characters, lone surrogates and U+FFFE/U+FFFF are not allowed in XML text."""
    code = ord(char)
    return code < 32 or code == 127 or 0xD800 <= code <= 0xDFFF or code in (0xFFFE, 0xFFFF)


def _count(value: int) -> int:
    if type(value) is not int or not 1 <= value <= MAX_RESULTS:
        raise OjpRequestError(f"number of results must be 1..{MAX_RESULTS}")
    return value


def _message_id(value: str | None) -> str:
    return _text(value) if value is not None else uuid.uuid4().hex
