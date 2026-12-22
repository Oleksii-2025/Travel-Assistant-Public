"""The seller's route-search URL that a partner link is made from. ``PARAMS`` is
case-sensitive and holds the route, the class and the passengers in one string without
separators; places: IATA codes, three upper-case Latin letters (city or airport), never
rewritten; dates: ``ZRH1607PAR2007``; class: Economy — empty code, Business — ``c`` (``w``
and ``f`` are not used here); passengers: one digit each, in the order adults, children,
infants; adults are mandatory (the link does not work without them). **Date window.** Every
date is in ``[today, today + MAX_DAYS_AHEAD]`` in Europe/Zurich (the caller passes
``today``). ``MAX_DAYS_AHEAD`` is 364, not 365: ``today + 365`` has the same ``DDMM`` as
``today`` (outside windows holding 29 February), so a link for it could open today's search.
Within 364 days no ``DDMM`` repeats. ``1`` is one adult without children and infants (zeros
at the end are left out), ``f21`` two adults and one child, ``w101`` one adult and one
infant (a zero inside the block is written as ``0``). So the block is adults, then the
children digit only when infants follow or children are present, then the infants digit only
when non-zero.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from typing import Final

from app.modules.outbound.targets import is_allowed_target

SOURCE_HOSTS: Final[frozenset[str]] = frozenset()

MAX_DAYS_AHEAD: Final = 364
MAX_DIGIT: Final = 9

_IATA: Final = re.compile(r"[A-Z]{3}")
# Everything ``search_params`` can produce; checked again before a URL is returned.
_PARAMS: Final = re.compile(r"[A-Z]{3}\d{4}[A-Z]{3}(?:\d{4})?c?[1-9](?:[0-9][1-9]|[1-9])?")


class SearchUrlError(ValueError):
    """The search cannot be expressed as a documented URL; the text is a fixed code."""


class SearchCabin(StrEnum):
    ECONOMY = "economy"
    BUSINESS = "business"


_CABIN_CODES: Final[dict[SearchCabin, str]] = {SearchCabin.ECONOMY: "", SearchCabin.BUSINESS: "c"}


@dataclass(frozen=True, slots=True)
class SearchRequest:
    """One route search; hashable, so it can be part of a cache key."""

    origin: str
    destination: str
    depart: date
    return_date: date | None = None
    cabin: SearchCabin = SearchCabin.ECONOMY
    adults: int = 1
    children: int = 0
    infants: int = 0


def ddmm(day: date) -> str:
    """``DDMM`` of ``day``; the year is left out on purpose (documented format)."""
    return f"{day.day:02d}{day.month:02d}"


def _check_place(code: object) -> str:
    if not isinstance(code, str) or _IATA.fullmatch(code) is None:
        raise SearchUrlError("invalid_place")
    return code


def _check_day(day: object, today: date) -> date:
    if type(day) is not date:  # a datetime is a date subclass: refused, no time part
        raise SearchUrlError("invalid_date")
    if not today <= day <= today + timedelta(days=MAX_DAYS_AHEAD):
        raise SearchUrlError("date_outside_window")
    return day


def _count(value: object, *, minimum: int) -> int:
    if type(value) is not int or not minimum <= value <= MAX_DIGIT:
        raise SearchUrlError("invalid_passengers")
    return value


def _passenger_digits(adults: int, children: int, infants: int) -> str:
    """One digit per group; zeros at the end left out, a zero inside written (``101``)."""
    if infants:
        return f"{adults}{children}{infants}"
    return f"{adults}{children}" if children else str(adults)


def search_params(request: SearchRequest, *, today: date) -> str:
    """``PARAMS`` of the documented template, or ``SearchUrlError``."""
    if type(today) is not date:
        raise SearchUrlError("invalid_date")
    origin = _check_place(request.origin)
    destination = _check_place(request.destination)
    if origin == destination:
        raise SearchUrlError("same_place")
    depart = _check_day(request.depart, today)
    route = f"{origin}{ddmm(depart)}{destination}"
    if request.return_date is not None:
        back = _check_day(request.return_date, today)
        if back <= depart:
            raise SearchUrlError("return_not_after_departure")
        route += ddmm(back)
    if not isinstance(request.cabin, SearchCabin):
        raise SearchUrlError("unsupported_cabin")
    digits = _passenger_digits(
        _count(request.adults, minimum=1),
        _count(request.children, minimum=0),
        _count(request.infants, minimum=0),
    )
    params = f"{route}{_CABIN_CODES[request.cabin]}{digits}"
    if _PARAMS.fullmatch(params) is None:  # defence in depth: only safe characters
        raise SearchUrlError("invalid_params")
    return params


def search_url(
    request: SearchRequest, *, today: date, host: str, allowed_hosts: frozenset[str] = SOURCE_HOSTS
) -> str:
    """``https://<host>/search/PARAMS`` for an approved ``host``, or ``SearchUrlError``.

    ``PARAMS`` holds only ``[A-Z0-9c]``, so nothing needs percent-encoding; the result is
    checked with the same canonical-URL rules as ``/out`` targets.
    """
    if host not in allowed_hosts:
        raise SearchUrlError("host_not_approved")
    url = f"https://{host}/search/{search_params(request, today=today)}"
    if not is_allowed_target(url, allowed_hosts):
        raise SearchUrlError("invalid_url")
    return url
