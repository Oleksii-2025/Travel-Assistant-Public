"""Links to the SBB online timetable for a found connection.

The link format was checked on the real SBB website on 2026-12-12::


    https://www.sbb.ch/de?von=Bern&nach=Basel&day=2026-12-13&time=12_00&moment=dep

* host ``www.sbb.ch`` only (fixed here, never taken from input); path = the site language:
  ``/de``, ``/fr``, ``/it``, ``/en`` (Russian → ``/en``);
* ``von`` / ``nach`` — the station **names** the user chose (``from_name`` / ``to_name`` of
  ``/connections``). OJP station references are not used: their match with SBB's stop
  identifiers is not confirmed, and no mapping table is made up;
* ``day`` (``YYYY-MM-DD``) and ``time`` (``HH_MM``) — the **timetabled** departure of the
  first timed leg in Europe/Zurich wall time: not the real-time estimate and not the
  trip's ``start_time`` (which may include a delay or start with a walk);
* ``moment=dep`` — departure.

Every value is percent-encoded once (UTF-8, RFC 3986, ``safe=""``), so the target is in the
canonical form ``/out`` accepts. The target is checked with ``is_allowed_target`` and
handed out only as a signed ``/out`` link (``OutboundLinkBuilder``). When any part is
missing — names, a timetabled departure, the ``/out`` settings — there is no link
(``None``) and the connection is shown without a button; never a fallback link. A
connection OJP marks ``cancelled`` or ``infeasible`` gets no link either.
Station names may be as long as the search accepts them
(``MAX_REF``, 256 characters), but the finished target is in addition limited by ``/out``
to ``MAX_TARGET_LENGTH`` (2048 characters, ``outbound/targets.py``): percent-encoding makes a
non-ASCII character up to 12 characters long, so two long non-Latin names can exceed it.
Then ``is_allowed_target`` refuses the target and there is no link (``None``, ``sbb_url``
``null``); the connection itself is shown as usual. Real station names are far shorter.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime
from typing import Final
from urllib.parse import quote

from app.modules.outbound.links import OutboundLinkBuilder
from app.modules.outbound.signing import OutboundLinkError
from app.modules.outbound.targets import is_allowed_target
from app.modules.trains.models import ZURICH, Leg, TrainConnection
from app.modules.trains.service import MAX_REF

logger = logging.getLogger(__name__)

SBB_HOST: Final = "www.sbb.ch"
# Interface language → language path of the SBB website (no Russian site: English).
SITE_LANGUAGE: Final[dict[str, str]] = {
    "de": "de",
    "fr": "fr",
    "it": "it",
    "en": "en",
    "ru": "en",
}
# The same limit as the station names of the search (``/connections`` ``from_name``).
MAX_NAME: Final = MAX_REF


def planned_departure(legs: Iterable[Leg]) -> datetime | None:
    """The timetabled departure of the first timed leg, in Europe/Zurich; ``None`` if the
    first timed leg has none (or there is no timed leg at all)."""
    for leg in legs:
        if leg.kind != "timed":
            continue
        departure = leg.board.departure
        if departure is None or departure.timetabled.tzinfo is None:
            return None
        return departure.timetabled.astimezone(ZURICH)
    return None


def _name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > MAX_NAME or not value.isprintable():
        return None
    return value


def _encode(value: str) -> str:
    return quote(value, safe="", encoding="utf-8", errors="strict")


def sbb_timetable_url(
    *, origin_name: object, destination_name: object, legs: Iterable[Leg], language: object
) -> str | None:
    """The SBB timetable URL for one connection, or ``None`` if it cannot be built."""
    origin = _name(origin_name)
    destination = _name(destination_name)
    site = SITE_LANGUAGE.get(language) if isinstance(language, str) else None
    departure = planned_departure(legs)
    if origin is None or destination is None or site is None or departure is None:
        return None
    query = "&".join(
        f"{name}={_encode(value)}"
        for name, value in (
            ("von", origin),
            ("nach", destination),
            ("day", departure.strftime("%Y-%m-%d")),
            ("time", departure.strftime("%H_%M")),
            ("moment", "dep"),
        )
    )
    url = f"https://{SBB_HOST}/{site}?{query}"
    return url if is_allowed_target(url) else None


def sbb_link(
    links: OutboundLinkBuilder | None,
    *,
    origin_name: object,
    destination_name: object,
    legs: Iterable[Leg],
    language: object,
    now: float,
) -> str | None:
    """The signed ``/out`` link to the SBB timetable, or ``None`` (no ``/out`` settings,
    or no URL for this connection)."""
    if links is None:
        return None
    target = sbb_timetable_url(
        origin_name=origin_name, destination_name=destination_name, legs=legs, language=language
    )
    if target is None:
        return None
    try:
        return links.link(target, now=now)
    except OutboundLinkError:  # not expected: the target was checked above
        logger.warning("SBB link refused by the outbound signer")
        return None


def connection_sbb_link(
    links: OutboundLinkBuilder | None,
    connection: TrainConnection,
    *,
    origin_name: object,
    destination_name: object,
    language: object,
    now: float,
) -> str | None:
    """``sbb_link`` for one found connection; ``None`` for a connection OJP marks as
    ``cancelled`` or ``infeasible`` (no button for a journey that will not run)."""
    if connection.cancelled or connection.infeasible:
        return None
    return sbb_link(
        links,
        origin_name=origin_name,
        destination_name=destination_name,
        legs=connection.legs,
        language=language,
        now=now,
    )
