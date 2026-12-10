"""OJP request budget without a database: window decisions and Retry-After.

What needs PostgreSQL (journal, advisory lock, database clock, several processes) is in
``tests/integration/test_ojp_budget_postgres.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.modules.trains.budget import (
    DAY_LIMIT,
    MINUTE_LIMIT,
    OJP_BUDGET_LOCK_ID,
    budget_windows,
    refusal,
)

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
WINDOWS = budget_windows()


def test_project_limits() -> None:
    assert (MINUTE_LIMIT, DAY_LIMIT) == (45, 20_000)
    minute, day = WINDOWS
    assert (minute.reason, minute.limit, minute.length) == (
        "budget_minute",
        45,
        timedelta(seconds=60),
    )
    assert (day.reason, day.limit, day.length) == ("budget_day", 20_000, timedelta(hours=24))


def test_lock_id_is_a_fixed_bigint() -> None:
    assert OJP_BUDGET_LOCK_ID == 0x6F6A705F62756467 and 0 < OJP_BUDGET_LOCK_ID < 2**63


def test_room_in_both_windows() -> None:
    assert refusal(NOW, WINDOWS, [None, None]) is None


@pytest.mark.parametrize(
    ("age", "retry_after"),
    [(timedelta(seconds=0), 60), (timedelta(seconds=30), 30), (timedelta(seconds=59.9), 1)],
)
def test_minute_window_retry_after(age: timedelta, retry_after: int) -> None:
    assert refusal(NOW, WINDOWS, [NOW - age, None]) == ("budget_minute", retry_after)


def test_day_window_retry_after() -> None:
    oldest = NOW - timedelta(hours=23)
    assert refusal(NOW, WINDOWS, [None, oldest]) == ("budget_day", 3_600)


def test_longer_wait_decides_when_both_are_full() -> None:
    minute_oldest = NOW - timedelta(seconds=10)
    day_oldest = NOW - timedelta(hours=1)
    assert refusal(NOW, WINDOWS, [minute_oldest, day_oldest]) == ("budget_day", 82_800)
    almost_gone = NOW - timedelta(hours=23, minutes=59, seconds=59)
    assert refusal(NOW, WINDOWS, [minute_oldest, almost_gone]) == ("budget_minute", 50)


def test_retry_after_is_at_least_one_second() -> None:
    # A request exactly one window old has already left it; rounding never gives 0.
    assert refusal(NOW, WINDOWS, [NOW - timedelta(seconds=60), None]) == ("budget_minute", 1)


@pytest.mark.parametrize(("per_minute", "per_day"), [(0, 1), (1, 0), (-1, 5)])
def test_limits_must_be_positive(per_minute: int, per_day: int) -> None:
    with pytest.raises(ValueError):
        budget_windows(per_minute, per_day)
