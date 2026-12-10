"""Models and parser of OJP 2.0 responses, on local XML only.

The two real responses in ``tests/fixtures/ojp`` (openTdataCH/ojp-js, MIT, see its README)
are used unchanged. Other shapes (empty result, errors, broken items, dangerous XML) are
derived from them in the tests by removing elements or changing values; the elements used
all exist in the OJP 2.0 XSD (release/2.0) or in these responses.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.modules.trains import models
from app.modules.trains.models import ZURICH, TimedLeg, TransferLeg, UnsupportedLeg
from app.modules.trains.providers.ojp_parser import (
    MAX_RESPONSE_BYTES,
    OjpParseError,
    OjpParseErrorReason,
    OjpServiceError,
    parse_location_information,
    parse_trip,
)

FIXTURES = Path(__file__).parent / "fixtures" / "ojp"
LIR = (FIXTURES / "lir-response-be.xml").read_bytes()
TR = (FIXTURES / "tr-response-zh-be.xml").read_bytes()

R = OjpParseErrorReason


def zurich(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(ZURICH)


def replace_once(data: bytes, old: str, new: str) -> bytes:
    text = data.decode("utf-8")
    assert text.count(old) == 1, old
    return text.replace(old, new).encode("utf-8")


def remove_all(data: bytes, pattern: str) -> bytes:
    text, count = re.subn(pattern, "", data.decode("utf-8"), flags=re.S)
    assert count > 0, pattern
    return text.encode("utf-8")


def rejected(parse: object, data: object) -> R:
    with pytest.raises(OjpParseError) as excinfo:
        parse(data)  # type: ignore[operator]
    return excinfo.value.reason


# --- the fixtures themselves -----------------------------------------------------------------


def test_fixtures_are_the_unchanged_downloaded_files() -> None:
    readme = (FIXTURES / "README.md").read_text(encoding="utf-8")

    for name in ("lir-response-be.xml", "tr-response-zh-be.xml", "LICENSE-ojp-js.txt"):
        digest = hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest().upper()
        assert f"| `{name}` | `{digest}` |" in readme
    assert "2bd2c7bd451629bd0cc1053edbe3df504fac6745" in readme
    assert "MIT License" in (FIXTURES / "LICENSE-ojp-js.txt").read_text(encoding="utf-8")


def test_models_have_no_price_fare_or_availability_fields() -> None:
    forbidden = ("price", "fare", "seat", "availab", "occupancy", "currency", "chf")
    for model in (
        models.Station,
        models.StopCall,
        models.TimedLeg,
        models.TransferLeg,
        models.UnsupportedLeg,
        models.TrainConnection,
        models.TripSearchResult,
        models.StationSearchResult,
    ):
        for field in dataclasses.fields(model):
            assert not any(word in field.name.lower() for word in forbidden), field.name


# --- LocationInformationRequest --------------------------------------------------------------


def test_location_fixture_is_parsed() -> None:
    result = parse_location_information(LIR)

    assert len(result.stations) == 9
    assert result.other_places == 2  # Berndorf, Bernlohe: TopographicPlace, not stations
    assert result.skipped == 0
    assert result.problem_codes == ()
    bern = result.stations[0]
    assert bern.stop_place_ref == "8507000"
    assert bern.name == "Bern"
    assert bern.display_name == "Bern (Bern)"
    assert (bern.latitude, bern.longitude) == (46.94883, 7.43913)
    assert bern.modes == ("rail",)
    assert result.stations[1].name == "Bern, Wankdorf Center"
    assert result.stations[1].modes == ("tram", "bus")
    assert [s.name for s in result.stations][-1] == "Bern Europaplatz, Bahnhof"


def test_station_identifiers_are_opaque_strings() -> None:
    data = replace_once(
        LIR, "<StopPlaceRef>8507000</StopPlaceRef>", "<StopPlaceRef>ch:1:sloid:7000</StopPlaceRef>"
    )

    assert parse_location_information(data).stations[0].stop_place_ref == "ch:1:sloid:7000"


def test_empty_location_result() -> None:
    result = parse_location_information(remove_all(LIR, r"<PlaceResult>.*?</PlaceResult>"))

    assert result.stations == ()
    assert (result.other_places, result.skipped) == (0, 0)


def test_unreadable_stations_are_skipped_not_guessed() -> None:
    no_name = remove_all(
        LIR, r"<StopPlaceName>\s*<Text xml:lang=\"de\">Bern</Text>\s*</StopPlaceName>"
    )
    bad_position = replace_once(
        LIR, "<siri:Latitude>46.94883</siri:Latitude>", "<siri:Latitude>146.9</siri:Latitude>"
    )
    no_ref = replace_once(
        LIR, "<StopPlaceRef>8507000</StopPlaceRef>", "<StopPlaceRef> </StopPlaceRef>"
    )

    for data in (no_name, bad_position, no_ref):
        result = parse_location_information(data)
        assert result.skipped == 1
        assert len(result.stations) == 8
        assert result.stations[0].name == "Bern, Wankdorf Center"  # Bern itself was left out


def test_station_without_position_or_modes_is_kept() -> None:
    data = remove_all(LIR, r"<GeoPosition>.*?</GeoPosition>")
    data = remove_all(data, r"<Mode>.*?</Mode>")

    bern = parse_location_information(data).stations[0]

    assert (bern.latitude, bern.longitude, bern.modes) == (None, None, ())


# --- TripRequest -----------------------------------------------------------------------------


def test_trip_fixture_is_parsed() -> None:
    result = parse_trip(TR)

    assert len(result.connections) == 3
    assert result.skipped == 0
    assert result.problem_codes == ()


def test_direct_connection() -> None:
    trip = parse_trip(TR).connections[0]

    assert trip.trip_id == "ID-B696AD2E-AC84-41EC-9AC5-1532895F0A17"
    assert trip.start_time == zurich("2025-03-26T09:31:30+01:00")
    assert trip.end_time == zurich("2025-03-26T10:27:24+01:00")
    assert trip.duration == timedelta(minutes=55, seconds=54)
    assert trip.transfers == 0
    assert (trip.cancelled, trip.infeasible, trip.delayed, trip.deviation, trip.unplanned) == (
        False,
        False,
        False,
        False,
        False,
    )
    assert not trip.has_unsupported_legs
    (leg,) = trip.legs
    assert isinstance(leg, TimedLeg)
    assert leg.leg_id == "1"
    assert leg.mode == "rail"
    assert leg.submode == "interregionalRail"
    assert leg.service_name == "IC1"
    assert leg.train_number == "711"
    assert leg.line_ref == "ojp:91001:D"
    assert leg.journey_ref == "ch:1:sjyid:100001:711-001"
    assert leg.operating_day == "2025-03-26"
    assert leg.destination == "St. Gallen"
    assert leg.intermediate == ()
    assert leg.board.stop_point_ref == "ch:1:sloid:7000:4:8"
    assert leg.board.name == "Bern"
    assert (leg.board.planned_quay, leg.board.estimated_quay) == ("8", "8")
    assert leg.board.arrival is None
    assert leg.board.departure is not None
    assert leg.board.departure.timetabled == zurich("2025-03-26T09:31:00+01:00")
    assert leg.board.departure.estimated == zurich("2025-03-26T09:31:30+01:00")
    assert leg.alight.stop_point_ref == "ch:1:sloid:3000:501:33"
    assert leg.alight.name == "Zürich HB"
    assert leg.alight.planned_quay == "33"
    assert leg.alight.departure is None
    assert leg.alight.arrival is not None
    assert leg.alight.arrival.timetabled == zurich("2025-03-26T10:28:00+01:00")


def test_connection_with_a_walking_transfer() -> None:
    trip = parse_trip(TR).connections[1]

    assert trip.transfers == 1
    assert [leg.kind for leg in trip.legs] == ["timed", "transfer", "timed"]
    first, transfer, second = trip.legs
    assert isinstance(first, TimedLeg) and isinstance(second, TimedLeg)
    assert isinstance(transfer, TransferLeg)
    assert first.board.stop_point_ref == "ch:1:sloid:7000:6:12"
    (olten,) = first.intermediate
    assert olten.name == "Olten"
    assert olten.arrival is not None and olten.departure is not None
    assert olten.arrival.estimated == zurich("2025-03-26T10:00:30+01:00")
    assert olten.departure.timetabled == zurich("2025-03-26T10:02:00+01:00")
    assert transfer.transfer_types == ("walk",)
    assert transfer.start.stop_point_ref == transfer.end.stop_point_ref == "8502113"
    assert transfer.start.name == "Aarau"
    assert transfer.duration == timedelta(minutes=4)
    assert transfer.walk_duration is None
    assert first.service_name and second.service_name


def test_infeasible_trip_without_real_time_data_after_the_switch_to_summer_time() -> None:
    trip = parse_trip(TR).connections[2]

    assert trip.infeasible is True
    assert trip.start_time == zurich("2025-03-31T15:58:00+02:00")  # CEST after 30 March
    assert trip.start_time.utcoffset() == timedelta(hours=2)
    first = trip.legs[0]
    assert isinstance(first, TimedLeg)
    assert first.mode == "bus"
    assert first.submode == "localBus"
    assert first.service_name == "11"
    assert first.board.planned_quay is None  # absent in the response: not invented
    assert first.board.departure is not None
    assert first.board.departure.estimated is None


def test_winter_time_offset() -> None:
    trip = parse_trip(TR).connections[0]

    assert trip.start_time.tzinfo is ZURICH
    assert trip.start_time.utcoffset() == timedelta(hours=1)  # CET on 26 March 2025


def test_explicit_offsets_other_than_z_are_accepted() -> None:
    data = replace_once(
        TR,
        "<StartTime>2025-03-26T08:31:30Z</StartTime>",
        "<StartTime>2025-03-26T09:31:30.1234567+01:00</StartTime>",
    )

    trip = parse_trip(data).connections[0]

    assert trip.start_time == zurich("2025-03-26T09:31:30.123456+01:00")


def test_empty_trip_result() -> None:
    result = parse_trip(remove_all(TR, r"<TripResult>.*?</TripResult>"))

    assert result.connections == ()
    assert result.skipped == 0


# --- one broken trip does not break the others -----------------------------------------------

TRIP1_START = "<StartTime>2025-03-26T08:31:30Z</StartTime>"
TRIP1_BOARD_REF = (
    "<LegBoard>\n                  <siri:StopPointRef>ch:1:sloid:7000:4:8</siri:StopPointRef>"
)
TRIP1_LEG = "<TimedLeg>\n                " + TRIP1_BOARD_REF


@pytest.mark.parametrize(
    "new",
    [
        "<StartTime>2025-03-26T08:31:30</StartTime>",  # no time zone: never guessed
        "<StartTime>2025-03-26 08:31:30Z</StartTime>",
        "<StartTime>2025-02-30T08:31:30Z</StartTime>",
        "<StartTime>tomorrow</StartTime>",
        "<StartTime></StartTime>",
        "<StartTime>2025-03-26T08:31:30+1:00</StartTime>",
    ],
)
def test_trip_with_an_invalid_time_is_skipped(new: str) -> None:
    result = parse_trip(replace_once(TR, TRIP1_START, new))

    assert result.skipped == 1
    assert [t.trip_id for t in result.connections] == [
        "ID-CC56CACF-3E06-4137-B63F-5175B2C03316",
        "ID-2CA79DAE-08A9-4DCB-AC2B-F92253AF5B95",
    ]


def test_naive_time_inside_a_leg_skips_the_trip() -> None:
    data = replace_once(
        TR,
        "<TimetabledTime>2025-03-26T08:31:00Z</TimetabledTime>",
        "<TimetabledTime>2025-03-26T08:31:00</TimetabledTime>",
    )

    assert parse_trip(data).skipped == 1


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "<Duration>PT55M54S</Duration>\n            <StartTime>",
            "<Duration>P1Y</Duration>\n            <StartTime>",
        ),
        ("<Transfers>0</Transfers>", "<Transfers>-1</Transfers>"),
        ("<Transfers>0</Transfers>", "<Transfers>zero</Transfers>"),
        ("<Transfers>0</Transfers>", "<Transfers>0</Transfers><Infeasible>yes</Infeasible>"),
        (TRIP1_LEG, "<TransferLeg/>" + TRIP1_LEG),  # two leg types in one leg
        ('<Text xml:lang="en">IC1</Text>', '<Text xml:lang="en"> </Text>'),
        ("<JourneyRef>ch:1:sjyid:100001:711-001</JourneyRef>", ""),
        (TRIP1_BOARD_REF, "<LegBoard>\n"),
    ],
)
def test_trip_with_invalid_required_data_is_skipped(old: str, new: str) -> None:
    result = parse_trip(replace_once(TR, old, new))

    assert result.skipped == 1
    assert len(result.connections) == 2


def test_trip_ending_before_it_starts_is_skipped() -> None:
    data = replace_once(
        TR, "<EndTime>2025-03-26T09:27:24Z</EndTime>", "<EndTime>2025-03-26T08:00:00Z</EndTime>"
    )

    assert parse_trip(data).skipped == 1


def test_leg_without_a_leg_type_skips_the_trip() -> None:
    data = remove_all(TR, r"<TransferLeg>.*?</TransferLeg>")  # both transfers of the fixture

    result = parse_trip(data)

    assert result.skipped == 2
    assert len(result.connections) == 1


def test_trip_result_without_a_trip_is_skipped() -> None:
    data = replace_once(
        TR, "<Trip>\n            <Id>ID-B696AD2E", "<TripX>\n            <Id>ID-B696AD2E"
    )
    data = replace_once(
        data,
        "</Trip>\n        </TripResult>\n        <TripResult>\n          <Id>ID-CC56",
        "</TripX>\n        </TripResult>\n        <TripResult>\n          <Id>ID-CC56",
    )

    assert parse_trip(data).skipped == 1


def test_status_flags_are_passed_on() -> None:
    data = replace_once(
        TR,
        "<Transfers>0</Transfers>",
        "<Transfers>0</Transfers><Unplanned>1</Unplanned><Cancelled>true</Cancelled>"
        "<Deviation>false</Deviation><Delayed>true</Delayed>",
    )
    data = replace_once(
        data,
        "<TrainNumber>711</TrainNumber>",
        "<TrainNumber>711</TrainNumber><Cancelled>true</Cancelled>",
    )
    data = replace_once(
        data,
        "<Order>3</Order>\n                  <siri:ExpectedDepartureOccupancy>",
        "<Order>3</Order><NotServicedStop>true</NotServicedStop>\n                  "
        "<siri:ExpectedDepartureOccupancy>",
    )

    trip = parse_trip(data).connections[0]
    leg = trip.legs[0]

    assert (trip.unplanned, trip.cancelled, trip.deviation, trip.delayed) == (
        True,
        True,
        False,
        True,
    )
    assert isinstance(leg, TimedLeg)
    assert leg.cancelled is True
    assert leg.alight.not_serviced is True
    assert leg.board.not_serviced is False


# --- ContinuousLeg: not supported, never fatal -----------------------------------------------


def test_continuous_leg_is_kept_as_unsupported() -> None:
    data = remove_all(TR, r"<TransferLeg>.*?</TransferLeg>")
    # The leg body is not read for this type, so the element alone is enough here.
    data = replace_once(
        data,
        "<Duration>PT4M</Duration>\n              \n",
        "<Duration>PT4M</Duration>\n              <ContinuousLeg/>\n",
    )

    result = parse_trip(data)

    assert result.skipped == 1  # the other trip whose TransferLeg was removed
    trip = next(t for t in result.connections if t.transfers == 1 and not t.infeasible)
    assert trip.has_unsupported_legs
    leg = trip.legs[1]
    assert isinstance(leg, UnsupportedLeg)
    assert (leg.leg_type, leg.leg_id, leg.duration) == ("ContinuousLeg", "2", timedelta(minutes=4))


# --- provider errors -------------------------------------------------------------------------

TRIP_STATUS_ANCHOR = "<CalcTime>583</CalcTime>"


def test_delivery_status_false_is_a_service_error_with_codes_only() -> None:
    data = replace_once(
        TR,
        TRIP_STATUS_ANCHOR,
        "<siri:Status>false</siri:Status><ErrorCondition>"
        "<siri:ErrorText>secret free text 0042</siri:ErrorText>"
        "<OJPGenericProblemType>OJPGENERIC_OTHER</OJPGenericProblemType>"
        "</ErrorCondition>" + TRIP_STATUS_ANCHOR,
    )

    with pytest.raises(OjpServiceError) as excinfo:
        parse_trip(data)

    assert excinfo.value.problem_codes == ("OJPGENERIC_OTHER",)
    assert "secret free text 0042" not in str(excinfo.value)


def test_siri_error_condition_with_ojp_error_is_read() -> None:
    data = replace_once(
        LIR,
        "<CalcTime>2</CalcTime>",
        "<siri:Status>false</siri:Status><siri:ErrorCondition><OJPError>"
        "<siri:ErrorText>Error text</siri:ErrorText>"
        "<OJPGenericProblemType>OJPGENERIC_DATAFRAMEREFNOTAVAILABLE</OJPGenericProblemType>"
        "</OJPError></siri:ErrorCondition><CalcTime>2</CalcTime>",
    )

    with pytest.raises(OjpServiceError) as excinfo:
        parse_location_information(data)

    assert excinfo.value.problem_codes == ("OJPGENERIC_DATAFRAMEREFNOTAVAILABLE",)


def test_service_delivery_status_false_without_a_delivery() -> None:
    data = remove_all(TR, r"<OJPTripDelivery>.*</OJPTripDelivery>")
    data = replace_once(
        data,
        "<siri:ProducerRef>MENTZ</siri:ProducerRef>",
        "<siri:ProducerRef>MENTZ</siri:ProducerRef><siri:Status>false</siri:Status>",
    )

    with pytest.raises(OjpServiceError) as excinfo:
        parse_trip(data)

    assert excinfo.value.problem_codes == ()


def test_free_text_in_a_problem_code_is_not_passed_on() -> None:
    data = replace_once(
        TR,
        TRIP_STATUS_ANCHOR,
        "<siri:Status>false</siri:Status><ErrorCondition>"
        "<OJPGenericProblemType>not a code &lt;script&gt;</OJPGenericProblemType>"
        "</ErrorCondition>" + TRIP_STATUS_ANCHOR,
    )

    with pytest.raises(OjpServiceError) as excinfo:
        parse_trip(data)

    assert excinfo.value.problem_codes == ("UNRECOGNIZED",)
    assert "script" not in str(excinfo.value)


def test_non_fatal_problems_are_returned_with_the_result() -> None:
    data = replace_once(
        TR,
        TRIP_STATUS_ANCHOR,
        "<siri:Status>true</siri:Status><ErrorCondition>"
        "<OJPGenericProblemType>OJPGENERIC_FEATURENOTSUPPORTED</OJPGenericProblemType>"
        "</ErrorCondition>" + TRIP_STATUS_ANCHOR,
    )

    result = parse_trip(data)

    assert len(result.connections) == 3
    assert result.problem_codes == ("OJPGENERIC_FEATURENOTSUPPORTED",)


def test_invalid_status_value_is_an_unexpected_document() -> None:
    data = replace_once(
        TR, TRIP_STATUS_ANCHOR, "<siri:Status>maybe</siri:Status>" + TRIP_STATUS_ANCHOR
    )

    assert rejected(parse_trip, data) is R.UNEXPECTED_DOCUMENT


# --- unexpected documents --------------------------------------------------------------------


def test_the_wrong_delivery_kind_is_refused() -> None:
    assert rejected(parse_trip, LIR) is R.UNEXPECTED_DOCUMENT
    assert rejected(parse_location_information, TR) is R.UNEXPECTED_DOCUMENT


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            'xmlns="http://www.vdv.de/ojp" version="2.0"',
            'xmlns="http://www.vdv.de/ojp" version="1.0"',
        ),
        ('xmlns="http://www.vdv.de/ojp" version="2.0"', 'xmlns="http://www.vdv.de/ojp"'),
        (
            'xmlns="http://www.vdv.de/ojp" version="2.0"',
            'xmlns="http://example.org/ojp" version="2.0"',
        ),
        ('xmlns:siri="http://www.siri.org.uk/siri"', 'xmlns:siri="http://example.org/siri"'),
    ],
)
def test_other_versions_and_namespaces_are_refused(old: str, new: str) -> None:
    assert rejected(parse_trip, replace_once(TR, old, new)) is R.UNEXPECTED_DOCUMENT


def test_other_documents_are_refused() -> None:
    assert rejected(parse_trip, b"<html><body>Bad gateway</body></html>") is R.UNEXPECTED_DOCUMENT
    assert rejected(parse_trip, b'<OJP xmlns="http://www.vdv.de/ojp" version="2.0"/>') is (
        R.UNEXPECTED_DOCUMENT
    )
    doubled = replace_once(TR, "</OJPTripDelivery>", "</OJPTripDelivery><OJPTripDelivery/>")
    assert rejected(parse_trip, doubled) is R.UNEXPECTED_DOCUMENT


# --- malformed and dangerous XML -------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not xml",
        TR[: len(TR) // 2],
        b"<OJP>",
        b"\xff\xfe<\x00",
        b'<?xml version="1.0" encoding="no-such"?><a/>',
    ],
)
def test_malformed_xml_is_refused(data: bytes) -> None:
    assert rejected(parse_trip, data) is R.MALFORMED_XML


@pytest.mark.parametrize(
    "data",
    [
        # "billion laughs": entity expansion
        b'<?xml version="1.0"?><!DOCTYPE OJP [<!ENTITY a "aaaaaaaaaa">'
        b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;"><!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;">]>'
        b'<OJP xmlns="http://www.vdv.de/ojp" version="2.0">&c;</OJP>',
        # XXE: a local file
        b'<?xml version="1.0"?><!DOCTYPE OJP [<!ENTITY x SYSTEM "file:///C:/Windows/win.ini">]>'
        b'<OJP xmlns="http://www.vdv.de/ojp" version="2.0">&x;</OJP>',
        # XXE: a remote resource
        b'<?xml version="1.0"?><!DOCTYPE OJP [<!ENTITY x SYSTEM "http://127.0.0.1:9/x">]>'
        b'<OJP xmlns="http://www.vdv.de/ojp" version="2.0">&x;</OJP>',
        # external DTD
        b'<?xml version="1.0"?><!DOCTYPE OJP SYSTEM "http://127.0.0.1:9/ojp.dtd">'
        b'<OJP xmlns="http://www.vdv.de/ojp" version="2.0"/>',
        # any DTD at all, even an empty one, in front of a real response
        b"<!DOCTYPE OJP []>" + TR.split(b"\n", 1)[1],
    ],
)
def test_dtds_and_entities_are_refused(data: bytes) -> None:
    assert rejected(parse_trip, data) is R.FORBIDDEN_XML
    assert rejected(parse_location_information, data) is R.FORBIDDEN_XML


def test_oversized_input_is_refused_before_parsing() -> None:
    data = TR + b" " * (MAX_RESPONSE_BYTES - len(TR) + 1)

    assert rejected(parse_trip, data) is R.TOO_LARGE
    assert len(parse_trip(TR + b" " * (MAX_RESPONSE_BYTES - len(TR))).connections) == 3


@pytest.mark.parametrize("data", [TR.decode("utf-8"), None, 42])
def test_only_bytes_are_accepted(data: object) -> None:
    assert rejected(parse_trip, data) is R.NOT_BYTES


def test_errors_never_contain_input_data() -> None:
    secret = "secret-input-0099"
    for data in (
        f"<x>{secret}".encode(),
        f'<!DOCTYPE x [<!ENTITY s "{secret}">]><x>&s;</x>'.encode(),
        f'<OJP xmlns="http://www.vdv.de/ojp" version="{secret}"/>'.encode(),
    ):
        with pytest.raises(OjpParseError) as excinfo:
            parse_trip(data)
        assert secret not in str(excinfo.value)
        assert excinfo.value.__cause__ is None
