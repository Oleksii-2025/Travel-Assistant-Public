"""Links to the SBB online timetable (``app/modules/trains/sbb.py``).

The format was checked on the real SBB website on 2026-12-12.
No request to SBB or OJP is made here: the URL is built from model objects and
signed with a fake key.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Final
from urllib.parse import parse_qsl, urlsplit

import pytest

from app.modules.outbound.links import OutboundLinkBuilder
from app.modules.outbound.signing import OutboundSigner
from app.modules.outbound.targets import is_allowed_target
from app.modules.trains.models import (
    ZURICH,
    Leg,
    PlaceRef,
    ServiceTime,
    StopCall,
    TimedLeg,
    TrainConnection,
    TransferLeg,
    UnsupportedLeg,
)
from app.modules.trains.sbb import (
    MAX_NAME,
    SITE_LANGUAGE,
    connection_sbb_link,
    planned_departure,
    sbb_link,
    sbb_timetable_url,
)
from app.modules.trains.service import MAX_REF
from tests.fakes import FAKE_SECRETS

NOW: Final = 1_800_000_000
ORIGIN: Final = "https://app.example.test"
CONFIRMED: Final = "https://www.sbb.ch/de?von=Bern&nach=Basel&day=2026-12-13&time=12_00&moment=dep"


def call(name: str, departure: ServiceTime | None) -> StopCall:
    return StopCall(
        stop_point_ref="ch:1:sloid:7000:4:8",
        name=name,
        planned_quay=None,
        estimated_quay=None,
        arrival=None,
        departure=departure,
        not_serviced=False,
    )


def timed(planned: datetime | None, estimated: datetime | None = None, leg_id: str = "1") -> Leg:
    departure = None if planned is None else ServiceTime(planned, estimated)
    return TimedLeg(
        kind="timed",
        leg_id=leg_id,
        duration=timedelta(minutes=56),
        board=call("Bern", departure),
        intermediate=(),
        alight=call("Basel SBB", None),
        mode="rail",
        submode=None,
        service_name="IC 61",
        train_number=None,
        line_ref=None,
        journey_ref="fake-journey",
        operating_day="2026-12-13",
        destination=None,
        cancelled=False,
        unplanned=False,
        deviation=False,
    )


def walk(leg_id: str = "0") -> Leg:
    place = PlaceRef(stop_point_ref=None, stop_place_ref=None, name=None)
    return TransferLeg(
        kind="transfer",
        leg_id=leg_id,
        transfer_types=("walk",),
        start=place,
        end=place,
        duration=timedelta(minutes=5),
        walk_duration=timedelta(minutes=4),
    )


def zurich(*args: int) -> datetime:
    return datetime(*args, tzinfo=ZURICH)  # type: ignore[misc]


def url(
    legs: tuple[Leg, ...] = (),
    *,
    origin: object = "Bern",
    destination: object = "Basel",
    language: object = "de",
) -> str | None:
    return sbb_timetable_url(
        origin_name=origin,
        destination_name=destination,
        legs=legs or (timed(zurich(2026, 12, 13, 12, 0)),),
        language=language,
    )


def query(value: str) -> dict[str, str]:
    return dict(parse_qsl(urlsplit(value).query, strict_parsing=True))


def builder() -> OutboundLinkBuilder:
    return OutboundLinkBuilder(OutboundSigner(FAKE_SECRETS["outbound_signing_key"]), ORIGIN)


# --- the confirmed format -------------------------------------------------------------------


def test_the_url_confirmed_for_the_project_is_built_exactly() -> None:
    assert url() == CONFIRMED


@pytest.mark.parametrize(
    ("language", "path"),
    [("de", "/de"), ("fr", "/fr"), ("it", "/it"), ("en", "/en"), ("ru", "/en")],
)
def test_every_interface_language_has_its_site_path(language: str, path: str) -> None:
    built = url(language=language)

    assert built == CONFIRMED.replace("/de?", f"{path}?")
    assert urlsplit(built).path == path


def test_the_language_table_covers_exactly_the_five_interface_languages() -> None:
    assert set(SITE_LANGUAGE) == {"de", "fr", "it", "en", "ru"}
    assert set(SITE_LANGUAGE.values()) == {"de", "fr", "it", "en"}


@pytest.mark.parametrize("language", ["", "es", "DE", "de-CH", None, 1])
def test_an_unknown_language_gives_no_url(language: object) -> None:
    assert url(language=language) is None


def test_the_host_scheme_and_parameters_are_fixed() -> None:
    parts = urlsplit(url() or "")

    assert (parts.scheme, parts.netloc, parts.fragment) == ("https", "www.sbb.ch", "")
    assert [name for name, _ in parse_qsl(parts.query)] == ["von", "nach", "day", "time", "moment"]
    assert query(CONFIRMED)["moment"] == "dep"
    assert is_allowed_target(url())


@pytest.mark.parametrize(
    "name", ["https://evil.example/", "//evil.example", "evil.example@www.sbb.ch", "javascript:x"]
)
def test_a_station_name_cannot_change_the_target(name: str) -> None:
    built = url(origin=name) or ""

    assert urlsplit(built).netloc == "www.sbb.ch"
    assert urlsplit(built).path == "/de"
    assert query(built)["von"] == name


# --- encoding ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "encoded"),
    [
        ("Zürich HB", "Z%C3%BCrich%20HB"),
        ("Genève", "Gen%C3%A8ve"),
        ("Biel/Bienne", "Biel%2FBienne"),
        ("St. Gallen", "St.%20Gallen"),
        ("Romont (FR)", "Romont%20%28FR%29"),
        ("L'Abbaye", "L%27Abbaye"),
        ("Bern & Co=1?#", "Bern%20%26%20Co%3D1%3F%23"),
        ("Plus+Minus", "Plus%2BMinus"),
    ],
)
def test_station_names_are_percent_encoded_once(name: str, encoded: str) -> None:
    built = url(origin=name, destination=name) or ""

    assert f"von={encoded}&nach={encoded}&" in built
    assert "%25" not in built  # no double encoding in the SBB target
    assert built.isascii()
    assert query(built)["von"] == name
    assert is_allowed_target(built)


def test_names_are_trimmed() -> None:
    assert url(origin="  Bern ", destination="\tBasel  ") == CONFIRMED


@pytest.mark.parametrize("name", ["", "   ", "Bern\nBasel", "Bern\x00", "x" * 257, None, 8507000])
def test_a_missing_or_unusable_name_gives_no_url(name: object) -> None:
    assert url(origin=name) is None
    assert url(destination=name) is None


# --- date and time ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("planned", "day", "time"),
    [
        (zurich(2026, 1, 15, 8, 5), "2026-01-15", "08_05"),  # CET (+01:00)
        (zurich(2026, 7, 15, 8, 5), "2026-07-15", "08_05"),  # CEST (+02:00)
        (zurich(2026, 12, 13, 23, 50), "2026-12-13", "23_50"),
        (zurich(2026, 12, 14, 0, 15), "2026-12-14", "00_15"),
        (zurich(2026, 3, 29, 3, 0), "2026-03-29", "03_00"),  # first hour of summer time
    ],
)
def test_day_and_time_are_the_local_zurich_wall_time(
    planned: datetime, day: str, time: str
) -> None:
    built = query(url((timed(planned),)) or "")

    assert (built["day"], built["time"]) == (day, time)


@pytest.mark.parametrize(
    ("instant", "day", "time"),
    [
        (datetime(2026, 12, 13, 23, 15, tzinfo=UTC), "2026-12-14", "00_15"),  # CET
        (datetime(2026, 7, 14, 22, 15, tzinfo=UTC), "2026-07-15", "00_15"),  # CEST
        (datetime(2026, 12, 13, 22, 50, tzinfo=UTC), "2026-12-13", "23_50"),
    ],
)
def test_an_instant_in_another_offset_is_converted_to_zurich(
    instant: datetime, day: str, time: str
) -> None:
    built = query(url((timed(instant),)) or "")

    assert (built["day"], built["time"]) == (day, time)


def test_the_autumn_hour_that_exists_twice_keeps_its_wall_time() -> None:
    first = datetime(2026, 10, 25, 2, 30, tzinfo=ZURICH, fold=0)
    second = datetime(2026, 10, 25, 2, 30, tzinfo=ZURICH, fold=1)

    assert query(url((timed(first),)) or "")["time"] == "02_30"
    assert query(url((timed(second),)) or "")["time"] == "02_30"


def test_a_delayed_connection_uses_the_timetabled_time() -> None:
    legs = (timed(zurich(2026, 12, 13, 23, 50), estimated=zurich(2026, 12, 14, 0, 20)),)

    built = query(url(legs) or "")

    assert (built["day"], built["time"]) == ("2026-12-13", "23_50")


def test_a_walk_before_the_first_train_is_skipped() -> None:
    legs = (
        walk(),
        timed(zurich(2026, 12, 13, 12, 0)),
        timed(zurich(2026, 12, 13, 13, 0), leg_id="2"),
    )

    assert url(legs) == CONFIRMED
    assert planned_departure(legs) == zurich(2026, 12, 13, 12, 0)


def test_the_first_timed_leg_decides_even_if_a_later_one_is_earlier() -> None:
    legs = (timed(zurich(2026, 12, 13, 12, 0)), timed(zurich(2026, 12, 13, 11, 0), leg_id="2"))

    assert query(url(legs) or "")["time"] == "12_00"


@pytest.mark.parametrize(
    "legs",
    [
        (timed(None),),
        (timed(None), timed(datetime(2026, 12, 13, 12, 0, tzinfo=ZURICH), leg_id="2")),
        (walk(),),
        (UnsupportedLeg(kind="unsupported", leg_id="1", leg_type="ContinuousLeg", duration=None),),
        (timed(datetime(2026, 12, 13, 12, 0)),),  # naive: never guessed
    ],
)
def test_without_a_timetabled_departure_there_is_no_url(legs: tuple[Leg, ...]) -> None:
    assert url(legs) is None


def test_no_legs_give_no_url() -> None:
    assert (
        sbb_timetable_url(origin_name="Bern", destination_name="Basel", legs=(), language="de")
        is None
    )


# --- the signed /out link ---------------------------------------------------------------------


def test_the_link_is_a_signed_out_link_to_exactly_the_sbb_url() -> None:
    signer = OutboundSigner(FAKE_SECRETS["outbound_signing_key"])
    links = OutboundLinkBuilder(signer, ORIGIN)

    link = sbb_link(
        links,
        origin_name="Zürich HB",
        destination_name="Genève",
        legs=(timed(zurich(2026, 12, 13, 12, 0)),),
        language="fr",
        now=NOW,
    )

    assert link is not None
    parts = urlsplit(link)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "app.example.test", "/out")
    params = dict(parse_qsl(parts.query, strict_parsing=True))
    target = "https://www.sbb.ch/fr?von=Z%C3%BCrich%20HB&nach=Gen%C3%A8ve&day=2026-12-13&time=12_00&moment=dep"
    assert params["u"] == target  # %25 in the outer link only; decoded once it is the target
    assert signer.verify(params["u"], params["exp"], params["sig"], now=NOW) == target


def test_without_out_settings_there_is_no_link() -> None:
    assert (
        sbb_link(
            None,
            origin_name="Bern",
            destination_name="Basel",
            legs=(timed(zurich(2026, 12, 13, 12, 0)),),
            language="de",
            now=NOW,
        )
        is None
    )


def test_without_a_url_nothing_is_signed() -> None:
    assert (
        sbb_link(
            builder(),
            origin_name="",
            destination_name="Basel",
            legs=(timed(zurich(2026, 12, 13, 12, 0)),),
            language="de",
            now=NOW,
        )
        is None
    )


# --- project decisions ---------------------------------------------


def test_names_may_be_as_long_as_the_search_accepts() -> None:
    assert MAX_NAME == MAX_REF == 256
    longest = "Zürich " + "x" * 249
    assert len(longest) == 256

    built = url(origin=longest) or ""

    assert query(built)["von"] == longest
    assert built.startswith("https://www.sbb.ch/de?von=Z%C3%BCrich%20xxx")
    assert "%25" not in built
    assert is_allowed_target(built)
    assert url(origin=longest + "x") is None


def connection(*, cancelled: bool = False, infeasible: bool = False) -> TrainConnection:
    start = zurich(2026, 12, 13, 12, 0)
    return TrainConnection(
        trip_id="fake-trip",
        start_time=start,
        end_time=start + timedelta(minutes=56),
        duration=timedelta(minutes=56),
        transfers=0,
        legs=(timed(start),),
        cancelled=cancelled,
        infeasible=infeasible,
        delayed=False,
        deviation=False,
        unplanned=False,
    )


def link_for(trip: TrainConnection) -> str | None:
    return connection_sbb_link(
        builder(), trip, origin_name="Bern", destination_name="Basel", language="de", now=NOW
    )


def test_a_running_connection_gets_the_link() -> None:
    link = link_for(connection())

    assert link is not None
    assert dict(parse_qsl(urlsplit(link).query))["u"] == CONFIRMED


@pytest.mark.parametrize(
    "trip",
    [
        connection(cancelled=True),
        connection(infeasible=True),
        connection(cancelled=True, infeasible=True),
    ],
)
def test_cancelled_or_infeasible_connections_get_no_link(trip: TrainConnection) -> None:
    assert link_for(trip) is None
