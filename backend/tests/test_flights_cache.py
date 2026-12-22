"""Estimates cache in ``FlightsService`` (in memory).

A successful ``month-matrix`` answer is reused for ``ESTIMATES_TTL`` within one process;
the key is the market and the whole query, errors are never stored, a cache hit sends
nothing and takes no budget slot, and the normalization and the amounts policy still run
on every call. No network: the provider is an ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from app.core.config import load_settings
from app.core.errors import ProviderUnavailable
from app.core.ttl_cache import TtlCache
from app.modules.flights.normalize import FlightEstimate
from app.modules.flights.service import ESTIMATES_MAX, ESTIMATES_TTL, FlightsService
from app.modules.trains import cache as trains_cache
from tests.fakes import FAKE_SECRETS, FakeFlightsBudget

TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
TODAY = date(2026, 12, 17)
# The backend's time given to estimate: 3 hours after the records' found_at,
# so their amounts are T1 under t1t2-v1.
NOW = datetime(2026, 12, 16, 18, 18, 27, tzinfo=UTC)


def record(day: str, value: float = 59, **changes: Any) -> dict[str, Any]:
    return {
        "depart_date": day,
        "return_date": "",
        "value": value,
        "number_of_changes": 1,
        "found_at": "2026-12-16T15:18:27Z",
        "actual": True,
        "trip_class": 0,
        "gate": "Example Agency",
        "origin": "ZRH",
        "destination": "PAR",
    } | changes


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Provider:
    """Mock Travelpayouts: records requests; answers ``status`` or the prepared records."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.status = 200
        self.records: list[dict[str, Any]] = [record("2027-01-14"), record("2027-01-20", 80)]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if self.status != 200:
            return httpx.Response(self.status)
        return httpx.Response(200, json={"success": True, "data": self.records, "currency": "chf"})


def build(
    provider: Provider,
    *,
    clock: Clock | None = None,
    budget: FakeFlightsBudget | None = None,
    market: str = "ch",
    policy: str | None = "t1t2-v1",
) -> FlightsService:
    extra = {} if policy is None else {"flight_amounts_policy": policy}
    settings = load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_api_token=TOKEN,
        travelpayouts_market=market,
        **extra,
    )
    service = FlightsService.from_settings(
        settings,
        transport=httpx.MockTransport(provider),
        budget=budget or FakeFlightsBudget(),
        clock=clock or Clock(),
    )
    assert service is not None
    return service


async def estimate(
    service: FlightsService,
    *,
    day: date = date(2027, 1, 14),
    destination: str = "PAR",
    today: date = TODAY,
    cabin: str = "economy",
    one_way: bool = True,
    now: datetime = NOW,
) -> FlightEstimate:
    return await service.estimate(
        origin="ZRH",
        destination=destination,
        selected_date=day,
        cabin=cabin,  # type: ignore[arg-type]
        one_way=one_way,
        today=today,
        now=now,
    )


def test_limits_and_one_shared_mechanism() -> None:
    assert ESTIMATES_TTL == 600.0 and ESTIMATES_MAX == 500
    # One cache mechanism for trains and flights (moved, not copied).
    assert trains_cache.TtlCache is TtlCache
    service = build(Provider())
    assert isinstance(service._cache, TtlCache)
    assert repr(service._cache) == "TtlCache(ttl=600, max_entries=500, size=0)"


def test_a_repeated_search_is_answered_from_the_cache_without_budget_or_request() -> None:
    async def main() -> None:
        provider, budget = Provider(), FakeFlightsBudget()
        async with build(provider, budget=budget) as service:
            first = await estimate(service)
            second = await estimate(service)
            other_day = await estimate(service, day=date(2027, 1, 20))
        assert len(provider.seen) == 1 and budget.acquired == 1
        assert first == second
        assert other_day.selected is not None
        assert other_day.selected.depart_date == date(2027, 1, 20)

    asyncio.run(main())


@pytest.mark.parametrize(
    "changes",
    [{"destination": "ROM"}, {"day": date(2027, 2, 14)}],
    ids=["other route", "other month"],
)
def test_other_routes_and_months_never_share_an_answer(changes: dict[str, Any]) -> None:
    async def main() -> None:
        provider = Provider()
        async with build(provider) as service:
            await estimate(service)
            await estimate(service, **changes)
        assert len(provider.seen) == 2
        params = [dict(request.url.params) for request in provider.seen]
        assert params[0] != params[1]

    asyncio.run(main())


def test_the_market_is_part_of_the_key() -> None:
    service = build(Provider(), market="ch")

    async def main() -> None:
        async with service:
            await estimate(service)

    asyncio.run(main())
    ((market, _query),) = list(service._cache._entries)
    assert market == "ch"


def test_an_eap_answer_is_stored_under_the_requested_bsl() -> None:
    # The cache key keeps the chosen code; EAP only passes the route step.
    provider = Provider()
    provider.records = [record("2027-01-14", origin="EAP", destination="VIE")]
    service = build(provider)

    async def main() -> list[FlightEstimate]:
        async with service:
            return [
                await service.estimate(
                    origin="BSL",
                    destination="VIE",
                    selected_date=date(2027, 1, 14),
                    cabin="economy",
                    one_way=True,
                    today=TODAY,
                    now=NOW,
                )
                for _ in range(2)
            ]

    first, second = asyncio.run(main())
    assert len(provider.seen) == 1 and first == second
    assert first.selected is not None and first.counts.alias_route_records == 1
    ((_market, query),) = list(service._cache._entries)
    assert (query.origin, query.destination) == ("BSL", "VIE")
    assert provider.seen[0].url.params["origin"] == "BSL"


def test_an_expired_answer_is_never_served_again() -> None:
    async def main() -> None:
        provider, clock = Provider(), Clock()
        async with build(provider, clock=clock) as service:
            await estimate(service)
            clock.now += ESTIMATES_TTL - 0.001
            await estimate(service)
            assert len(provider.seen) == 1
            provider.records = [record("2027-01-14", 61)]
            clock.now += 0.001  # exactly the TTL: expired
            fresh = await estimate(service)
        assert len(provider.seen) == 2
        assert fresh.selected is not None and str(fresh.selected.amount) == "61"

    asyncio.run(main())


def test_errors_are_never_stored() -> None:
    async def main() -> None:
        provider, budget = Provider(), FakeFlightsBudget()
        async with build(provider, budget=budget) as service:
            provider.status = 500
            with pytest.raises(ProviderUnavailable):
                await estimate(service)
            assert len(service._cache) == 0
            provider.status = 200
            result = await estimate(service)
        assert len(provider.seen) == 2 and budget.acquired == 2
        assert result.selected is not None

    asyncio.run(main())


def test_a_budget_refusal_is_not_stored_and_sends_nothing() -> None:
    async def main() -> None:
        provider = Provider()
        budget = FakeFlightsBudget(error=ProviderUnavailable("travelpayouts", "budget_unavailable"))
        async with build(provider, budget=budget) as service:
            for _ in range(2):
                with pytest.raises(ProviderUnavailable):
                    await estimate(service)
            assert len(service._cache) == 0
        assert provider.seen == []

    asyncio.run(main())


def test_an_empty_answer_is_stored_like_any_successful_answer() -> None:
    async def main() -> None:
        provider = Provider()
        provider.records = []
        async with build(provider) as service:
            first = await estimate(service)
            second = await estimate(service)
        assert len(provider.seen) == 1
        assert first.selected is None and first.other_dates == () and first == second

    asyncio.run(main())


def test_the_amounts_policy_runs_on_every_cached_answer() -> None:
    async def main() -> None:
        provider = Provider()
        async with build(provider, policy=None) as service:
            for _ in range(2):
                result = await estimate(service)
                assert result.selected is not None and result.selected.amount is None
                assert all(day.amount is None for day in result.other_dates)
        assert len(provider.seen) == 1

    asyncio.run(main())


def test_the_normalization_uses_each_callers_today() -> None:
    """The raw answer is cached; past days are dropped for the day of each call."""

    async def main() -> None:
        provider = Provider()
        async with build(provider) as service:
            before = await estimate(service, day=date(2027, 1, 20), today=TODAY)
            after = await estimate(service, day=date(2027, 1, 20), today=date(2027, 1, 15))
        assert len(provider.seen) == 1
        assert [day.depart_date for day in before.other_dates] == [date(2027, 1, 14)]
        assert after.other_dates == ()

    asyncio.run(main())


def test_unsupported_modes_send_nothing_and_store_nothing() -> None:
    async def main() -> None:
        provider = Provider()
        async with build(provider) as service:
            await estimate(service, cabin="business")
            await estimate(service, one_way=False)
            assert len(service._cache) == 0
        assert provider.seen == []

    asyncio.run(main())


def test_concurrent_identical_searches_make_one_request_and_one_entry() -> None:
    async def main() -> None:
        provider = Provider()
        async with build(provider) as service:
            results = await asyncio.gather(*(estimate(service) for _ in range(10)))
            assert len(service._cache) == 1
        assert len(provider.seen) == 1 and len(set(results)) == 1

    asyncio.run(main())


def test_the_cache_stays_bounded() -> None:
    async def main() -> None:
        provider = Provider()
        async with build(provider) as service:
            service._cache._max = 3  # a small bound for the test (same code path)
            for destination in ("PAR", "ROM", "LON", "BER", "MAD"):
                await estimate(service, destination=destination)
            assert len(service._cache) == 3
        assert len(provider.seen) == 5

    asyncio.run(main())
