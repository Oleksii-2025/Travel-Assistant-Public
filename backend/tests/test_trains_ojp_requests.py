"""OJP 2.0 request bodies: structure from the operator's examples, escaping,
UTC times and parameter checks. No network."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from xml.etree.ElementTree import Element

import pytest
from defusedxml.ElementTree import fromstring

from app.modules.trains.providers.ojp_requests import (
    MAX_RESULTS,
    MAX_TEXT,
    OjpRequestError,
    location_information_request,
    trip_request,
)

OJP = "{http://www.vdv.de/ojp}"
SIRI = "{http://www.siri.org.uk/siri}"
NOW = datetime(2026, 12, 8, 10, 30, 5, tzinfo=UTC)
REQUESTOR = "fake-requestor_test"


def lir(text: str = "Bern", **overrides: Any) -> bytes:
    params: dict[str, Any] = {
        "requestor_ref": REQUESTOR,
        "language": "de",
        "number_of_results": 10,
        "now": NOW,
        "message_id": "lir-1",
    }
    params.update(overrides)
    return location_information_request(text, **params)


def tr(**overrides: Any) -> bytes:
    params: dict[str, Any] = {
        "origin_ref": "8503000",
        "origin_name": "Zürich HB",
        "destination_ref": "ch:1:sloid:7000",
        "destination_name": "Bern",
        "departure": datetime(2026, 12, 9, 8, 0, tzinfo=timezone(timedelta(hours=1))),
        "requestor_ref": REQUESTOR,
        "language": "fr",
        "number_of_results": 5,
        "now": NOW,
        "message_id": "tr-1",
    }
    params.update(overrides)
    return trip_request(**params)


def service_request(body: bytes) -> Element:
    assert body.startswith(b'<?xml version="1.0" encoding="UTF-8"?>')
    root = fromstring(body)
    assert root.tag == f"{OJP}OJP"
    assert root.get("version") == "2.0"
    request = root.find(f"{OJP}OJPRequest/{SIRI}ServiceRequest")
    assert request is not None
    return request


def text_of(element: Element, path: str) -> str | None:
    found = element.find(path)
    assert found is not None, path
    return found.text


def test_location_information_request_structure() -> None:
    request = service_request(lir())
    assert text_of(request, f"{SIRI}ServiceRequestContext/{SIRI}Language") == "de"
    assert text_of(request, f"{SIRI}RequestTimestamp") == "2026-12-08T10:30:05Z"
    assert text_of(request, f"{SIRI}RequestorRef") == REQUESTOR
    lir_element = request.find(f"{OJP}OJPLocationInformationRequest")
    assert lir_element is not None
    assert text_of(lir_element, f"{SIRI}RequestTimestamp") == "2026-12-08T10:30:05Z"
    assert text_of(lir_element, f"{SIRI}MessageIdentifier") == "lir-1"
    assert text_of(lir_element, f"{OJP}InitialInput/{OJP}Name") == "Bern"
    assert text_of(lir_element, f"{OJP}Restrictions/{OJP}Type") == "stop"
    assert text_of(lir_element, f"{OJP}Restrictions/{OJP}NumberOfResults") == "10"


def test_trip_request_structure() -> None:
    request = service_request(tr())
    assert text_of(request, f"{SIRI}ServiceRequestContext/{SIRI}Language") == "fr"
    trip = request.find(f"{OJP}OJPTripRequest")
    assert trip is not None
    assert text_of(trip, f"{SIRI}MessageIdentifier") == "tr-1"
    origin = f"{OJP}Origin/{OJP}PlaceRef/"
    assert text_of(trip, f"{origin}{OJP}StopPlaceRef") == "8503000"
    assert text_of(trip, f"{origin}{OJP}Name/{OJP}Text") == "Zürich HB"
    # 08:00 at UTC+1 is sent as 07:00 UTC with a "Z".
    assert text_of(trip, f"{OJP}Origin/{OJP}DepArrTime") == "2026-12-09T07:00:00Z"
    destination = f"{OJP}Destination/{OJP}PlaceRef/"
    assert text_of(trip, f"{destination}{OJP}StopPlaceRef") == "ch:1:sloid:7000"
    assert text_of(trip, f"{destination}{OJP}Name/{OJP}Text") == "Bern"
    params = f"{OJP}Params/"
    assert text_of(trip, f"{params}{OJP}NumberOfResults") == "5"
    assert text_of(trip, f"{params}{OJP}IncludeIntermediateStops") == "true"
    assert text_of(trip, f"{params}{OJP}IncludeTrackSections") == "false"
    assert text_of(trip, f"{params}{OJP}IncludeLegProjection") == "false"
    # Not built yet: no checked example (see the module docstring).
    assert trip.find(f".//{OJP}UseRealtimeData") is None


def test_trip_params_follow_xsd_sequence_order() -> None:
    # OJP 2.0 XSD, TripParamStructure: BaseTripPolicyGroup → BaseTripContentFilterGroup →
    # TripContentFilterGroup; xs:sequence makes the order significant.
    params = service_request(tr()).find(f"{OJP}OJPTripRequest/{OJP}Params")
    assert params is not None
    assert [child.tag.removeprefix(OJP) for child in params] == [
        "NumberOfResults",
        "IncludeTrackSections",
        "IncludeLegProjection",
        "IncludeIntermediateStops",
    ]


def test_message_identifier_is_random_by_default() -> None:
    first = service_request(lir(message_id=None))
    second = service_request(lir(message_id=None))
    path = f"{OJP}OJPLocationInformationRequest/{SIRI}MessageIdentifier"
    first_id, second_id = text_of(first, path), text_of(second, path)
    assert first_id and second_id and first_id != second_id
    assert len(first_id) == 32 and first_id.isalnum()


@pytest.mark.parametrize("text", ['A & B <x> "q"', "</Name><Injected/>", "]]>"])
def test_text_is_escaped(text: str) -> None:
    request = service_request(lir(text))
    path = f"{OJP}OJPLocationInformationRequest/{OJP}InitialInput/{OJP}Name"
    assert text_of(request, path) == text
    assert request.find(f".//{OJP}Injected") is None


def test_identifiers_and_names_are_escaped() -> None:
    request = service_request(tr(origin_ref="a&b<c>", destination_name='"Bern" & <Co>'))
    trip = f"{OJP}OJPTripRequest/"
    assert text_of(request, f"{trip}{OJP}Origin/{OJP}PlaceRef/{OJP}StopPlaceRef") == "a&b<c>"
    name = f"{trip}{OJP}Destination/{OJP}PlaceRef/{OJP}Name/{OJP}Text"
    assert text_of(request, name) == '"Bern" & <Co>'


def test_text_is_stripped() -> None:
    request = service_request(lir("  Bern  "))
    path = f"{OJP}OJPLocationInformationRequest/{OJP}InitialInput/{OJP}Name"
    assert text_of(request, path) == "Bern"


@pytest.mark.parametrize(
    "text",
    ["", "   ", "x" * (MAX_TEXT + 1), "Be\x00rn", "Be\nrn", "Be\x7frn", "Be\ud800rn", "￾"],
)
def test_invalid_text_is_rejected_without_echo(text: str) -> None:
    with pytest.raises(OjpRequestError) as caught:
        lir(text)
    if text.strip():
        assert text.strip() not in str(caught.value)


def test_text_of_max_length_is_accepted() -> None:
    lir("x" * MAX_TEXT)


def test_non_string_text_is_rejected() -> None:
    with pytest.raises(OjpRequestError):
        lir(123)


@pytest.mark.parametrize("language", ["ru", "DE", "", "de-CH", "en\n"])
def test_unsupported_language_is_rejected(language: str) -> None:
    with pytest.raises(OjpRequestError):
        lir(language=language)
    with pytest.raises(OjpRequestError):
        tr(language=language)


@pytest.mark.parametrize("language", ["de", "fr", "it", "en"])
def test_supported_languages(language: str) -> None:
    request = service_request(lir(language=language))
    assert text_of(request, f"{SIRI}ServiceRequestContext/{SIRI}Language") == language


@pytest.mark.parametrize("count", [0, -1, MAX_RESULTS + 1, True, 5.0, "5"])
def test_number_of_results_out_of_range_is_rejected(count: object) -> None:
    with pytest.raises(OjpRequestError):
        lir(number_of_results=count)
    with pytest.raises(OjpRequestError):
        tr(number_of_results=count)


@pytest.mark.parametrize("count", [1, MAX_RESULTS])
def test_number_of_results_bounds(count: int) -> None:
    lir(number_of_results=count)
    tr(number_of_results=count)


@pytest.mark.parametrize("field", ["now", "departure"])
def test_naive_times_are_rejected(field: str) -> None:
    with pytest.raises(OjpRequestError):
        tr(**{field: datetime(2026, 12, 9, 8, 0)})


def test_non_datetime_time_is_rejected() -> None:
    with pytest.raises(OjpRequestError):
        tr(departure="2026-12-09T08:00:00Z")


@pytest.mark.parametrize("field", ["origin_ref", "destination_ref", "origin_name"])
def test_empty_place_values_are_rejected(field: str) -> None:
    with pytest.raises(OjpRequestError):
        tr(**{field: " "})


def test_requestor_ref_is_escaped_and_checked() -> None:
    with pytest.raises(OjpRequestError):
        lir(requestor_ref="")
    request = service_request(lir(requestor_ref="a<b>_test"))
    assert text_of(request, f"{SIRI}RequestorRef") == "a<b>_test"
