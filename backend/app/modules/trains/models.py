"""Train models.

Built from OJP 2.0 responses only (``providers/ojp_parser.py``). Rules:

* **no price, fare or seat availability fields** — OJP 2.0 trip results are timetables,
  and the first version shows no train prices, so no client can show one;
* identifiers (``StopPlaceRef``, ``StopPointRef``, trip and journey refs) are **opaque
  strings**: numeric (``8507000``) and SLOID (``ch:1:sloid:7000:4:8``) forms both occur and
  the operator has announced changes, so their format is never checked
  or interpreted;
* every time is an aware ``datetime`` in ``Europe/Zurich``; OJP sends explicit offsets
  (``Z`` or ``+01:00``) and a time without one is a parse error, never guessed;
* optional data (platforms, real-time estimates, status flags) is ``None`` / ``False``
  when absent — never filled in; status flags are passed on, not acted upon (what to show
  for a cancelled or infeasible trip is decided by the service).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal
from zoneinfo import ZoneInfo

ZURICH: Final = ZoneInfo("Europe/Zurich")


@dataclass(frozen=True, slots=True)
class Station:
    """A stop place from a ``LocationInformationRequest`` result (``StopPlace``)."""

    stop_place_ref: str
    name: str  # StopPlaceName, e.g. "Bern"
    display_name: str | None  # Place/Name, e.g. "Bern (Bern)"
    latitude: float | None
    longitude: float | None
    modes: tuple[str, ...]  # PtMode values in the order received, e.g. ("rail",)


@dataclass(frozen=True, slots=True)
class StationSearchResult:
    stations: tuple[Station, ...]
    # PlaceResults that are not stop places (e.g. TopographicPlace, Address, POI).
    other_places: int
    # Stop places that could not be read (missing or invalid required data).
    skipped: int
    # Problem codes the delivery reported without failing (``*ProblemType`` values).
    problem_codes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ServiceTime:
    """Timetabled time, and the real-time estimate when the response has one."""

    timetabled: datetime
    estimated: datetime | None


@dataclass(frozen=True, slots=True)
class StopCall:
    """A call of a timed leg: board, intermediate stop or alight."""

    stop_point_ref: str
    name: str
    planned_quay: str | None
    estimated_quay: str | None
    arrival: ServiceTime | None  # None at the boarding stop
    departure: ServiceTime | None  # None at the alighting stop
    not_serviced: bool  # NotServicedStop: the vehicle will not call here after all


@dataclass(frozen=True, slots=True)
class TimedLeg:
    kind: Literal["timed"]
    leg_id: str
    duration: timedelta | None
    board: StopCall
    intermediate: tuple[StopCall, ...]
    alight: StopCall
    mode: str | None  # PtMode, e.g. "rail", "bus", "tram"
    submode: str | None  # e.g. "interregionalRail"
    service_name: str  # PublishedServiceName, e.g. "IC1"
    train_number: str | None
    line_ref: str | None
    journey_ref: str
    operating_day: str  # OperatingDayRef as sent, e.g. "2025-03-26"
    destination: str | None  # DestinationText
    cancelled: bool
    unplanned: bool
    deviation: bool


@dataclass(frozen=True, slots=True)
class PlaceRef:
    """Start or end of a transfer leg, as far as the response identifies it."""

    stop_point_ref: str | None
    stop_place_ref: str | None
    name: str | None


@dataclass(frozen=True, slots=True)
class TransferLeg:
    kind: Literal["transfer"]
    leg_id: str
    transfer_types: tuple[str, ...]  # e.g. ("walk",)
    start: PlaceRef
    end: PlaceRef
    duration: timedelta
    walk_duration: timedelta | None


@dataclass(frozen=True, slots=True)
class UnsupportedLeg:
    """A leg type the parser does not read yet (project decision: ``ContinuousLeg``).

    The trip is kept, so one such leg does not drop the whole connection; whether to show
    it is decided by the service."""

    kind: Literal["unsupported"]
    leg_id: str
    leg_type: str  # the OJP element name, e.g. "ContinuousLeg"
    duration: timedelta | None


Leg = TimedLeg | TransferLeg | UnsupportedLeg


@dataclass(frozen=True, slots=True)
class TrainConnection:
    """One ``Trip`` of a ``TripRequest`` result. Times are as OJP sends them for the trip
    (with real-time data they may already include delays); per-call timetabled and
    estimated times are in the legs."""

    trip_id: str
    start_time: datetime
    end_time: datetime
    duration: timedelta
    transfers: int
    legs: tuple[Leg, ...]
    # TripStatusGroup (all default to false in OJP 2.0)
    cancelled: bool
    infeasible: bool
    delayed: bool
    deviation: bool
    unplanned: bool

    @property
    def has_unsupported_legs(self) -> bool:
        return any(leg.kind == "unsupported" for leg in self.legs)


@dataclass(frozen=True, slots=True)
class TripSearchResult:
    connections: tuple[TrainConnection, ...]
    # TripResults without a readable Trip (missing or invalid required data).
    skipped: int
    # Problem codes the delivery or a trip result reported without failing.
    problem_codes: tuple[str, ...] = ()
