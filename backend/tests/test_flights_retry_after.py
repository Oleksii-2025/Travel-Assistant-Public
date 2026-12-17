"""``Retry-After`` in both HTTP forms and ``X-Rate-Limit-Reset`` after a Travelpayouts 429.
No network, no PostgreSQL: the budget is ``FakePostgres`` (database clock
``NOW``), so an HTTP-date is measured against the database time, as in production.

* ``Retry-After``: delay seconds or an HTTP-date (RFC 9110); empty, missing or invalid →
  the safe default, 60 s; always bounded to 1–60 s.
* ``X-Rate-Limit-Reset``: read as delay seconds only, and it may only lengthen the pause.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
from pydantic import SecretStr

from app.core.errors import ProviderRateLimited
from app.modules.flights.budget import PostgresTravelpayoutsBudget
from app.modules.flights.client import (
    MAX_HEADER_SECONDS,
    TravelpayoutsClient,
    parse_delay_seconds,
    parse_retry_after,
)
from tests.test_flights_budget import NOW, FakePostgres
from tests.test_flights_client import MARKET, TOKEN, query


def http_date(moment: datetime) -> str:
    return format_datetime(moment.astimezone(UTC), usegmt=True)


# --- parsing (no clock involved) --------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("30", 30),
        (" 30 ", 30),
        ("0", 0),
        ("1", 1),
        ("60", 60),
        ("86400", 86_400),
        ("99999999999999999999999999", MAX_HEADER_SECONDS),  # no overflow, no huge int
        ("9" * 60, MAX_HEADER_SECONDS),
    ],
)
def test_retry_after_delay_seconds(value: str, expected: int) -> None:
    assert parse_retry_after(value) == expected


def test_retry_after_http_date() -> None:
    parsed = parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT")
    assert parsed == datetime(2015, 10, 21, 7, 28, tzinfo=UTC)
    assert isinstance(parsed, datetime) and parsed.tzinfo is not None


@pytest.mark.parametrize(
    "value",
    [
        None,  # missing
        "",  # empty
        "   ",
        "-5",  # negative
        "-0",
        "+30",
        "1.5",
        "30s",
        "3 0",
        "٣٠",  # non-ASCII digits
        "soon",
        "Wed, 32 Oct 2015 07:28:00 GMT",  # invalid day
        "Wed, 21 Foo 2015 07:28:00 GMT",
        "Wed, 21 Oct 2015 25:61:00 GMT",
        "Wed, 21 Oct 2015 07:28:00 -0000",  # no usable zone
        "Wed, 21 Oct 2015",
        "x" * 500,
    ],
)
def test_invalid_retry_after_is_none(value: str | None) -> None:
    assert parse_retry_after(value) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [("23", 23), ("0", 0), (None, None), ("", None), ("-1", None), ("1.5", None), ("x", None)],
)
def test_rate_limit_reset_is_delay_seconds_only(value: str | None, expected: int | None) -> None:
    assert parse_delay_seconds(value) == expected
    # An HTTP-date is not a form of X-Rate-Limit-Reset: never read as a time.
    assert parse_delay_seconds("Wed, 21 Oct 2015 07:28:00 GMT") is None


# --- the pause recorded after a 429 (database clock NOW) --------------------------------


def answer_429(db: FakePostgres, headers: dict[str, str]) -> tuple[ProviderRateLimited, int]:
    """One request answered 429 with ``headers``; the error and the requests sent."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(429, headers=headers)

    async def main() -> ProviderRateLimited:
        async with TravelpayoutsClient(
            SecretStr(TOKEN),
            market=MARKET,
            budget=PostgresTravelpayoutsBudget(db),  # type: ignore[arg-type]
            transport=httpx.MockTransport(handler),
        ) as client:
            with pytest.raises(ProviderRateLimited) as caught:
                await client.month_matrix(query())
            return caught.value

    error = asyncio.run(main())
    return error, len(sent)


def pause_for(headers: dict[str, str], db: FakePostgres | None = None) -> int:
    db = db or FakePostgres()
    error, sent = answer_429(db, headers)
    assert sent == 1 and error.reason == "http_429"  # never retried
    assert error.retry_after is not None
    assert db.paused_until == db.now + timedelta(seconds=error.retry_after)
    return error.retry_after


def test_429_retry_after_seconds() -> None:
    assert pause_for({"Retry-After": "30"}) == 30


def test_429_retry_after_http_date_uses_the_database_clock() -> None:
    assert pause_for({"Retry-After": http_date(NOW + timedelta(seconds=42))}) == 42
    # Another database time, the same header: the remaining time follows the database.
    db = FakePostgres()
    db.now = NOW + timedelta(seconds=40)
    assert pause_for({"Retry-After": http_date(NOW + timedelta(seconds=42))}, db) == 2


def test_429_retry_after_http_date_in_the_past_is_the_minimum() -> None:
    assert pause_for({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}) == 1
    assert pause_for({"Retry-After": http_date(NOW - timedelta(seconds=5))}) == 1


@pytest.mark.parametrize(
    "headers",
    [
        {},  # missing
        {"Retry-After": ""},  # empty
        {"Retry-After": "Wed, 32 Oct 2015 07:28:00 GMT"},  # invalid date
        {"Retry-After": "soon"},
        {"Retry-After": "-30"},  # negative
    ],
)
def test_429_without_a_usable_retry_after_pauses_60_seconds(headers: dict[str, str]) -> None:
    assert pause_for(headers) == 60


@pytest.mark.parametrize(
    ("value", "pause"),
    [
        ("0", 1),  # lower bound
        ("1", 1),
        ("2", 2),
        ("59", 59),
        ("60", 60),  # upper bound
        ("61", 60),
        ("86400", 60),
        ("99999999999999999999999999", 60),  # excessive
    ],
)
def test_429_pause_bounds(value: str, pause: int) -> None:
    assert pause_for({"Retry-After": value}) == pause


def test_http_date_far_ahead_is_bounded() -> None:
    assert pause_for({"Retry-After": http_date(NOW + timedelta(days=2))}) == 60


def test_repeated_429_never_shortens_the_pause() -> None:
    db = FakePostgres()
    assert pause_for({"Retry-After": "50"}, db) == 50
    db.now = NOW + timedelta(seconds=5)
    first_end = db.paused_until
    error, _ = answer_429(db, {"Retry-After": "3"})  # shorter hint
    assert error.retry_after == 45  # the time left of the longer pause in force
    assert db.paused_until == first_end
    error, _ = answer_429(db, {"Retry-After": http_date(NOW + timedelta(seconds=8))})
    assert error.retry_after == 45 and db.paused_until == first_end


@pytest.mark.parametrize(
    ("headers", "pause"),
    [
        ({"Retry-After": "10", "X-Rate-Limit-Reset": "40"}, 40),  # Reset only lengthens
        ({"Retry-After": "40", "X-Rate-Limit-Reset": "10"}, 40),  # never shortens
        ({"Retry-After": "10", "X-Rate-Limit-Reset": "3600"}, 60),  # still bounded
        ({"Retry-After": "10", "X-Rate-Limit-Reset": "bad"}, 10),  # invalid Reset ignored
        ({"X-Rate-Limit-Reset": "10"}, 60),  # alone: not below the safe default
        (
            {
                "Retry-After": http_date(NOW + timedelta(seconds=15)),
                "X-Rate-Limit-Reset": "25",
            },
            25,
        ),
        (
            {
                "Retry-After": http_date(NOW + timedelta(seconds=35)),
                "X-Rate-Limit-Reset": "25",
            },
            35,
        ),
    ],
)
def test_retry_after_and_rate_limit_reset_disagree(headers: dict[str, str], pause: int) -> None:
    assert pause_for(headers) == pause


def test_headers_never_reach_the_error_text() -> None:
    db = FakePostgres()
    error, _ = answer_429(db, {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})
    for text in (str(error), repr(error)):
        assert "2015" not in text and TOKEN not in text
