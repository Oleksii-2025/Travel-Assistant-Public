"""Freshness of one cached observation by its ``found_at`` (``t1t2-v1``).

A pure module: no HTTP, no settings, no clock of its own — ``now`` is always given by the
caller (the backend's clock, never a device's). Never raises on bad input: anything that
cannot be placed exactly is ``unknown``.

``found_at`` is read as the time the cached record was last updated, never as proof that the
price still holds. The age below says how long ago the cache last saw this amount, nothing
more. ``actual`` is never looked at here.

Classes (project policy, not a guarantee that a price is current):

=========  ===========================================  ==========================
class      condition (age = now − found_at, exact)       amount
=========  ===========================================  ==========================
``t1``     0 ≤ age ≤ 24 h                               shown
``t2``     24 h < age ≤ 72 h                            shown, with a warning
``expired`` age > 72 h                                  hidden
``future`` found_at later than now (age < 0)           hidden
``unknown`` no usable found_at (see below)              hidden
=========  ===========================================  ==========================

``unknown``: ``found_at`` missing, not an aware ``datetime`` (a string is never parsed here
— the DTO parser already turned the provider's text into an aware UTC instant, and a record
with a malformed one was left out there), a naive ``now``, or exactly ``T00:00:00`` UTC. The
last is a cautious project rule: an exact midnight looks like a date without a time, so it
is not taken as the time of a search. The age is compared as an exact ``timedelta`` of
absolute instants (any time zones), never rounded and never via calendar days. A missing
``found_at`` is never replaced by another time (the answer's ``received_at``, the cache time
or now).
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from typing import Final, Literal

Freshness = Literal["t1", "t2", "expired", "future", "unknown"]
ShownFreshness = Literal["t1", "t2"]
SHOWN: Final[frozenset[str]] = frozenset({"t1", "t2"})

# Preliminary thresholds: both bounds included in the younger class.
T1: Final = timedelta(hours=24)
T2: Final = timedelta(hours=72)


def _aware(value: object) -> datetime | None:
    if type(value) is not datetime:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return None
    return value


def classify_freshness(
    found_at: object, now: object, *, t1: timedelta = T1, t2: timedelta = T2
) -> Freshness:
    """The class of an observation made at ``found_at``, seen at ``now`` (both aware)."""
    found, seen = _aware(found_at), _aware(now)
    if found is None or seen is None:
        return "unknown"
    if not (type(t1) is timedelta and type(t2) is timedelta and timedelta(0) <= t1 <= t2):
        return "unknown"  # a broken setting never shows an amount
    if _is_midnight_utc(found):
        return "unknown"
    # Both in UTC first: Python subtracts two datetimes that share one tzinfo (e.g. both
    # Europe/Zurich) by wall clock, ignoring a daylight-saving change between them.
    age = seen.astimezone(UTC) - found.astimezone(UTC)
    if age < timedelta(0):
        return "future"
    if age <= t1:
        return "t1"
    if age <= t2:
        return "t2"
    return "expired"


def age_hours(found_at: datetime, now: datetime) -> int:
    """Whole hours since ``found_at`` (rounded down), for display only — the class is
    decided by ``classify_freshness`` on the exact age, never on this number."""
    return int((now.astimezone(UTC) - found_at.astimezone(UTC)) // timedelta(hours=1))


def _is_midnight_utc(value: datetime) -> bool:
    return value.astimezone(UTC).time() == time(0, 0)
