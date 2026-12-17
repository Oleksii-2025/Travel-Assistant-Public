"""Sliding-window decisions shared by the provider request budgets (no I/O).

Used by the OJP budget (``app.modules.trains.budget``) and the Travelpayouts
budget (``app.modules.flights.budget``). Each budget keeps its own journal table
and advisory lock in PostgreSQL; only this pure arithmetic is common, so both refuse and
compute ``Retry-After`` the same way.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True, slots=True)
class Window:
    reason: str
    limit: int
    length: timedelta


def refusal(
    now: datetime, windows: Sequence[Window], blocking: Sequence[datetime | None]
) -> tuple[str, int] | None:
    """``(reason, retry_after)`` of the window that blocks longest, or ``None``.

    ``blocking[i]`` is ``None`` if window ``i`` has room, else the time of the request that
    must leave it first (the ``count - limit + 1``-th oldest inside it). A request at
    ``t`` stays inside a window while ``t > now - length``.
    """
    waits = [
        ((moment + window.length - now).total_seconds(), window.reason)
        for window, moment in zip(windows, blocking, strict=True)
        if moment is not None
    ]
    if not waits:
        return None
    wait, reason = max(waits)
    return reason, max(1, math.ceil(wait))
