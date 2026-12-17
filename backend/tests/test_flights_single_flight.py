"""Single flight in ``FlightsService``: identical concurrent ``month-matrix``
requests of one process make ONE provider request; nothing is kept after it ends.

No network: the provider is an ``httpx.MockTransport`` whose handler waits until the test
lets it answer, so the concurrent callers really overlap.
"""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any

import httpx
import pytest

from app.core.config import load_settings
from app.core.errors import ProviderRateLimited, ProviderUnavailable
from app.modules.flights.schemas import MonthMatrixQuery
from app.modules.flights.service import FlightsService
from tests.fakes import FAKE_SECRETS, FakeFlightsBudget

TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
TODAY = date(2026, 12, 17)
RECORD: dict[str, Any] = {
    "depart_date": "2027-01-14",
    "return_date": "",
    "value": 59,
    "number_of_changes": 1,
    "found_at": "2026-12-16T15:18:27Z",
    "actual": True,
    "trip_class": 0,
    "gate": "Example Agency",
    "origin": "ZRH",
    "destination": "PAR",
    "distance": 489,
    "duration": 0,
    "show_to_affiliates": True,
}


def query(destination: str = "PAR", month: date = date(2027, 1, 1)) -> MonthMatrixQuery:
    return MonthMatrixQuery(
        origin="ZRH", destination=destination, month=month, currency="CHF", one_way=True, limit=31
    )


class Provider:
    """Mock Travelpayouts: records requests, answers when ``release`` is set."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.seen: list[httpx.Request] = []
        self.release = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        await self.release.wait()
        if self.status != 200:
            return httpx.Response(self.status)
        record = {**RECORD, "destination": request.url.params["destination"]}
        return httpx.Response(200, json={"success": True, "data": [record], "currency": "chf"})


def build(provider: Provider, budget: FakeFlightsBudget | None = None) -> FlightsService:
    settings = load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_api_token=TOKEN,
        travelpayouts_market="ch",
    )
    service = FlightsService.from_settings(
        settings, transport=httpx.MockTransport(provider), budget=budget or FakeFlightsBudget()
    )
    assert service is not None
    return service


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def test_identical_parallel_requests_make_one_provider_call() -> None:
    async def main() -> None:
        provider, budget = Provider(), FakeFlightsBudget()
        async with build(provider, budget) as service:
            calls = [asyncio.create_task(service._month_matrix_shared(query())) for _ in range(10)]
            await settle()
            assert len(provider.seen) == 1 and len(service._in_flight) == 1
            provider.release.set()
            results = await asyncio.gather(*calls)
        assert len(provider.seen) == 1 and budget.acquired == 1  # one budget slot too
        assert all(result is results[0] for result in results)  # the same result object
        assert service._in_flight == {}

    asyncio.run(main())


def test_different_requests_are_not_shared() -> None:
    async def main() -> None:
        provider = Provider()
        async with build(provider) as service:
            calls = [
                asyncio.create_task(service._month_matrix_shared(query("PAR"))),
                asyncio.create_task(service._month_matrix_shared(query("ROM"))),
                asyncio.create_task(service._month_matrix_shared(query(month=date(2027, 2, 1)))),
            ]
            await settle()
            assert len(provider.seen) == 3 and len(service._in_flight) == 3
            provider.release.set()
            first, second, third = await asyncio.gather(*calls)
        assert first.query.destination == "PAR" and second.query.destination == "ROM"
        assert third.query.month == date(2027, 2, 1)
        assert service._in_flight == {}

    asyncio.run(main())


def test_every_waiter_gets_the_same_error() -> None:
    async def main() -> None:
        provider = Provider(status=503)
        async with build(provider) as service:
            calls = [asyncio.create_task(service._month_matrix_shared(query())) for _ in range(5)]
            await settle()
            provider.release.set()
            outcomes = await asyncio.gather(*calls, return_exceptions=True)
        assert len(provider.seen) == 1
        assert all(isinstance(o, ProviderUnavailable) for o in outcomes)
        assert len({id(o) for o in outcomes}) == 1
        assert service._in_flight == {}

    asyncio.run(main())


def test_budget_refusal_reaches_every_waiter_and_nothing_is_sent() -> None:
    async def main() -> None:
        provider = Provider()
        provider.release.set()
        budget = FakeFlightsBudget(error=ProviderRateLimited("travelpayouts", "budget_minute", 9))
        async with build(provider, budget) as service:
            outcomes = await asyncio.gather(
                *(service._month_matrix_shared(query()) for _ in range(4)), return_exceptions=True
            )
        assert provider.seen == []
        assert all(isinstance(o, ProviderRateLimited) and o.retry_after == 9 for o in outcomes)
        assert service._in_flight == {}

    asyncio.run(main())


def test_entry_is_released_so_a_later_request_asks_again() -> None:
    """Not a cache: once the request ended, the same query is a new provider request."""

    async def main() -> None:
        provider, budget = Provider(), FakeFlightsBudget()
        provider.release.set()
        async with build(provider, budget) as service:
            first = await service._month_matrix_shared(query())
            assert service._in_flight == {}
            second = await service._month_matrix_shared(query())
        assert len(provider.seen) == 2 and budget.acquired == 2
        assert first is not second

    asyncio.run(main())


def test_entry_is_released_after_an_error_too() -> None:
    async def main() -> None:
        provider = Provider(status=500)
        provider.release.set()
        async with build(provider) as service:
            with pytest.raises(ProviderUnavailable):
                await service._month_matrix_shared(query())
            assert service._in_flight == {}
            provider.status = 200
            await service._month_matrix_shared(query())
        assert len(provider.seen) == 2

    asyncio.run(main())


def test_a_cancelled_caller_does_not_cancel_the_request_for_the_others() -> None:
    async def main() -> None:
        provider = Provider()
        async with build(provider) as service:
            leaving = asyncio.create_task(service._month_matrix_shared(query()))
            staying = asyncio.create_task(service._month_matrix_shared(query()))
            await settle()
            leaving.cancel()
            await settle()
            provider.release.set()
            result = await staying
            with pytest.raises(asyncio.CancelledError):
                await leaving
        assert result.query == query() and len(provider.seen) == 1
        assert service._in_flight == {}

    asyncio.run(main())


def test_estimates_for_days_of_the_same_month_share_one_request() -> None:
    """``estimate`` goes through single flight; each caller normalizes for its own day."""

    async def main() -> None:
        provider = Provider()
        async with build(provider) as service:
            calls = [
                asyncio.create_task(
                    service.estimate(
                        origin="ZRH",
                        destination="PAR",
                        selected_date=date(2027, 1, day),
                        cabin="economy",
                        one_way=True,
                        today=TODAY,
                    )
                )
                for day in (14, 15)
            ]
            await settle()
            provider.release.set()
            first, second = await asyncio.gather(*calls)
        assert len(provider.seen) == 1
        assert first.selected_date == date(2027, 1, 14)
        assert second.selected_date == date(2027, 1, 15)

    asyncio.run(main())


def test_unsupported_mode_sends_nothing_and_leaves_no_entry() -> None:
    async def main() -> None:
        provider = Provider()
        async with build(provider) as service:
            await service.estimate(
                origin="ZRH",
                destination="PAR",
                selected_date=date(2027, 1, 14),
                cabin="business",
                one_way=True,
                today=TODAY,
            )
            assert service._in_flight == {}
        assert provider.seen == []

    asyncio.run(main())
