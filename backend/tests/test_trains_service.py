"""Train search service: input checks, Europe/Zurich times (CET/CEST gaps and
overlaps), the budget in front of every OJP request, error pass-through and the factory.

``OjpClient`` runs on ``httpx.MockTransport`` with ``FakeBudget`` (order of budget and
send); the shared PostgreSQL budget itself is tested in
``tests/integration/test_ojp_budget_postgres.py``. No network.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import load_settings
from app.core.errors import (
    ProviderAuthError,
    ProviderBadResponse,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.db.session import Database
from app.modules.i18n.languages import SUPPORTED_LANGUAGES
from app.modules.trains.budget import PostgresOjpBudget
from app.modules.trains.cache import TrainsCache
from app.modules.trains.models import ZURICH
from app.modules.trains.providers.ojp import OjpClient
from app.modules.trains.providers.ojp_requests import MAX_RESULTS
from app.modules.trains.service import (
    MAX_QUERY,
    OJP_LANGUAGE,
    ConnectionSearch,
    TrainSearchInputError,
    TrainsService,
    zurich_departure,
)
from tests.fakes import FAKE_DB_PASSWORD, FAKE_OJP_REQUESTOR_REF, FAKE_SECRETS, FakeBudget

FIXTURES = Path(__file__).parent / "fixtures" / "ojp"
LIR_XML = (FIXTURES / "lir-response-be.xml").read_bytes()
TR_XML = (FIXTURES / "tr-response-zh-be.xml").read_bytes()
KEY = FAKE_SECRETS["ojp_api_key"]
CET = timedelta(hours=1)
CEST = timedelta(hours=2)

Handler = Callable[[httpx.Request], httpx.Response]
Call = Callable[[TrainsService], Awaitable[Any]]


class Ojp:
    """A mock OJP endpoint that records the bodies it received."""

    def __init__(self, handler: Handler | None = None) -> None:
        self.bodies: list[bytes] = []
        self._handler = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(request.content)
        if self._handler is not None:
            return self._handler(request)
        xml = TR_XML if b"<OJPTripRequest>" in request.content else LIR_XML
        return httpx.Response(200, content=xml)


def run[T](call: Callable[[TrainsService], Awaitable[T]], ojp: Ojp, budget: FakeBudget) -> T:
    async def main() -> T:
        client = OjpClient(
            SecretStr(KEY),
            FAKE_OJP_REQUESTOR_REF,
            budget=budget,
            transport=httpx.MockTransport(ojp),
        )
        async with TrainsService(client) as service:
            return await call(service)

    return asyncio.run(main())


def stations(**overrides: Any) -> Call:
    params: dict[str, Any] = {"language": "de"} | overrides
    query = params.pop("query", "Bern")
    return lambda service: service.search_stations(query, **params)


def connections(**overrides: Any) -> Call:
    params: dict[str, Any] = {
        "origin_ref": "8503000",
        "origin_name": "Zürich HB",
        "destination_ref": "8507000",
        "destination_name": "Bern",
        "local_date": date(2026, 12, 9),
        "local_time": time(8, 0),
        "language": "fr",
    } | overrides
    return lambda service: service.search_connections(**params)


# --- Success and language ---


def test_station_search() -> None:
    ojp, budget = Ojp(), FakeBudget()
    result = run(stations(query="  Bern  "), ojp, budget)
    assert len(result.stations) == 9
    (body,) = ojp.bodies
    assert b"<Name>Bern</Name>" in body
    assert b"<siri:Language>de</siri:Language>" in body
    assert b"<NumberOfResults>10</NumberOfResults>" in body
    assert budget.acquired == 1


def test_connection_search_returns_result_and_departure() -> None:
    ojp, budget = Ojp(), FakeBudget()
    search = run(connections(limit=3), ojp, budget)
    assert isinstance(search, ConnectionSearch)
    assert search.result.connections
    requested = search.requested
    assert (requested.local_date, requested.local_time) == (date(2026, 12, 9), time(8, 0))
    assert requested.utc_offset == CET and requested.ambiguous_time is False
    assert requested.departure == datetime(2026, 12, 9, 8, 0, tzinfo=ZURICH)
    (body,) = ojp.bodies
    assert b"<DepArrTime>2026-12-09T07:00:00Z</DepArrTime>" in body
    assert b"<siri:Language>fr</siri:Language>" in body
    assert b"<NumberOfResults>3</NumberOfResults>" in body
    assert budget.acquired == 1


def lir_with_stop_places(count: int) -> bytes:
    """The saved LIR answer with only its first ``count`` stop places (other places kept)."""
    blocks = re.findall(rb"\s*<PlaceResult>.*?</PlaceResult>", LIR_XML, flags=re.DOTALL)
    stops = [block for block in blocks if b"<StopPlace>" in block]
    others = [block for block in blocks if b"<StopPlace>" not in block]
    assert len(stops) >= count
    head, _, rest = LIR_XML.partition(blocks[0])
    tail = rest.rpartition(blocks[-1].strip())[2]
    return head + b"".join(stops[:count] + others) + tail


def lir_ojp(count: int) -> Ojp:
    xml = lir_with_stop_places(count)
    return Ojp(lambda _request: httpx.Response(200, content=xml))


def test_more_stations_than_the_limit_are_cut_to_the_limit() -> None:
    """Seen live: OJP sent 6 stations for NumberOfResults 5."""
    everything = run(stations(limit=20), lir_ojp(6), FakeBudget())
    assert len(everything.stations) == 6

    ojp, budget = lir_ojp(6), FakeBudget()
    result = run(stations(limit=5), ojp, budget)

    assert len(result.stations) == 5
    assert result.stations == everything.stations[:5]  # OJP order kept
    assert (result.other_places, result.skipped, result.problem_codes) == (
        everything.other_places,
        everything.skipped,
        everything.problem_codes,
    )
    (body,) = ojp.bodies
    assert b"<NumberOfResults>5</NumberOfResults>" in body  # the request is unchanged
    assert budget.acquired == 1


@pytest.mark.parametrize(
    ("limit", "expected"),
    [(1, 1), (5, 5), (8, 8), (9, 9), (10, 9), (MAX_RESULTS, 9)],
)
def test_the_station_limit_bounds(limit: int, expected: int) -> None:
    ojp = Ojp()  # the saved answer holds 9 stop places
    result = run(stations(limit=limit), ojp, FakeBudget())
    assert len(result.stations) == expected
    assert b"<NumberOfResults>%d</NumberOfResults>" % limit in ojp.bodies[0]


def tr_ojp(*starts: str) -> Ojp:
    """An OJP answer with one connection (the saved one) for each start time, in this order."""
    block = re.findall(rb"\s*<TripResult>.*?</TripResult>", TR_XML, flags=re.DOTALL)
    head, _, rest = TR_XML.partition(block[0])
    tail = rest.rpartition(block[-1].strip())[2]
    times = re.compile(rb"<StartTime>.*?</StartTime>\s*<EndTime>.*?</EndTime>", re.DOTALL)
    assert times.search(block[0]) is not None
    trips = [
        times.sub(
            b"<StartTime>%s</StartTime><EndTime>2026-12-09T12:00:00Z</EndTime>" % start.encode(),
            block[0],
        )
        for start in starts
    ]
    xml = head + b"".join(trips) + tail
    return Ojp(lambda _request: httpx.Response(200, content=xml))


# 08:00 in Zurich is asked for (07:00Z).
MINUTES = [f"2026-12-09T07:{minute:02d}:00Z" for minute in range(0, 60, 5)]


def starts(search: ConnectionSearch) -> list[str]:
    return [f"{c.start_time.astimezone(UTC):%H:%M}" for c in search.result.connections]


@pytest.mark.parametrize("limit", [3, 5, 10])
def test_one_connection_more_than_asked_for_is_cut(limit: int) -> None:
    """Seen on a phone: 4, 6 and 11 connections for 3, 5 and 10."""
    ojp = tr_ojp(*MINUTES[: limit + 1])
    search = run(connections(limit=limit), ojp, FakeBudget())
    assert starts(search) == [m[11:16] for m in MINUTES[:limit]]
    assert b"<NumberOfResults>%d</NumberOfResults>" % limit in ojp.bodies[0]  # unchanged


def test_an_extra_connection_before_the_asked_time_goes_first() -> None:
    ojp = tr_ojp("2026-12-09T06:55:00Z", *MINUTES[:3])
    assert starts(run(connections(limit=3), ojp, FakeBudget())) == ["07:00", "07:05", "07:10"]


def test_an_earlier_connection_stays_when_there_are_not_enough_others() -> None:
    ojp = tr_ojp("2026-12-09T06:50:00Z", "2026-12-09T06:55:00Z", *MINUTES[:2])
    assert starts(run(connections(limit=3), ojp, FakeBudget())) == ["06:55", "07:00", "07:05"]


def test_no_more_connections_than_ojp_sent() -> None:
    ojp = tr_ojp(*MINUTES[:2])
    assert starts(run(connections(limit=3), ojp, FakeBudget())) == ["07:00", "07:05"]


def test_a_cut_station_answer_is_cached_per_limit() -> None:
    ojp, budget = Ojp(), FakeBudget()

    async def searches(service: TrainsService) -> list[int]:
        found = [
            await stations(limit=5)(service),
            await stations(limit=5)(service),
            await stations(limit=3)(service),
        ]
        return [len(result.stations) for result in found]

    assert run_cached(searches, ojp, budget, TrainsCache()) == [5, 5, 3]
    assert (len(ojp.bodies), budget.acquired) == (2, 2)


def test_every_interface_language_has_an_ojp_language() -> None:
    assert set(OJP_LANGUAGE) == set(SUPPORTED_LANGUAGES)
    assert OJP_LANGUAGE["ru"] == "en"  # project decision


@pytest.mark.parametrize(("language", "sent"), [("ru", b"en"), ("it", b"it"), ("en", b"en")])
def test_language_mapping_is_sent(language: str, sent: bytes) -> None:
    ojp = Ojp()
    run(stations(language=language), ojp, FakeBudget())
    assert b"<siri:Language>" + sent + b"</siri:Language>" in ojp.bodies[0]


# --- Input checks (before any budget or request) ---


@pytest.mark.parametrize(
    ("call", "reason"),
    [
        (stations(query=""), "invalid_query"),
        (stations(query="   "), "invalid_query"),
        (stations(query="x" * (MAX_QUERY + 1)), "invalid_query"),
        (stations(query="Be\nrn"), "invalid_query"),
        (stations(query="Be\x00rn"), "invalid_query"),
        (stations(query="Be\ud800rn"), "invalid_query"),
        (stations(query=None), "invalid_query"),
        (stations(language="es"), "invalid_language"),
        (stations(language="RU"), "invalid_language"),
        (stations(language=None), "invalid_language"),
        (stations(limit=0), "invalid_limit"),
        (stations(limit=21), "invalid_limit"),
        (stations(limit=True), "invalid_limit"),
        (connections(origin_ref=""), "invalid_station"),
        (connections(destination_ref="85\n07000"), "invalid_station"),
        (connections(destination_ref="8503000"), "same_station"),
        (connections(origin_name="  "), "invalid_station"),
        (connections(destination_name=1), "invalid_station"),
        (connections(local_date=datetime(2026, 12, 9, 8, 0)), "invalid_datetime"),
        (connections(local_date="2026-12-09"), "invalid_datetime"),
        (connections(local_time="08:00"), "invalid_datetime"),
        (connections(local_time=time(8, 0, tzinfo=UTC)), "invalid_datetime"),
        (
            connections(local_date=date(2026, 3, 29), local_time=time(2, 30)),
            "nonexistent_local_time",
        ),
        (connections(language="xx"), "invalid_language"),
        (connections(limit=50), "invalid_limit"),
    ],
)
def test_invalid_input_is_refused_before_budget_and_ojp(call: Call, reason: str) -> None:
    ojp, budget = Ojp(), FakeBudget()
    with pytest.raises(TrainSearchInputError) as caught:
        run(call, ojp, budget)
    assert caught.value.reason == reason and str(caught.value) == reason
    assert ojp.bodies == [] and budget.acquired == 0


def test_query_of_max_length_is_accepted() -> None:
    run(stations(query="x" * MAX_QUERY), Ojp(), FakeBudget())


# --- Europe/Zurich ---


@pytest.mark.parametrize(
    ("day", "wall", "offset", "utc"),
    [
        (date(2026, 12, 9), time(8, 0), CET, "2026-12-09T07:00:00Z"),
        (date(2026, 7, 1), time(8, 0), CEST, "2026-07-01T06:00:00Z"),
        # Around the gap of 2026-03-29 (02:00-02:59 does not exist).
        (date(2026, 3, 29), time(1, 59), CET, "2026-03-29T00:59:00Z"),
        (date(2026, 3, 29), time(3, 0), CEST, "2026-03-29T01:00:00Z"),
        # Around the overlap of 2026-10-25 (02:00-02:59 occurs twice).
        (date(2026, 10, 25), time(1, 59), CEST, "2026-10-24T23:59:00Z"),
        (date(2026, 10, 25), time(3, 0), CET, "2026-10-25T02:00:00Z"),
    ],
)
def test_ordinary_times_are_used_as_entered(
    day: date, wall: time, offset: timedelta, utc: str
) -> None:
    requested = zurich_departure(day, wall)
    assert requested.ambiguous_time is False and requested.utc_offset == offset
    assert requested.departure.replace(tzinfo=None) == datetime.combine(day, wall)
    assert requested.departure.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") == utc
    ojp = Ojp()
    run(connections(local_date=day, local_time=wall), ojp, FakeBudget())
    assert f"<DepArrTime>{utc}</DepArrTime>".encode() in ojp.bodies[0]


@pytest.mark.parametrize("wall", [time(2, 0), time(2, 30), time(2, 59), time(2, 59, 30)])
def test_nonexistent_time_is_refused_with_a_suggestion(wall: time) -> None:
    with pytest.raises(TrainSearchInputError) as caught:
        zurich_departure(date(2026, 3, 29), wall)
    assert caught.value.reason == "nonexistent_local_time"
    assert caught.value.suggested_local_time == time(3, 0)
    assert str(caught.value) == "nonexistent_local_time"  # the time is not echoed


@pytest.mark.parametrize("wall", [time(2, 0), time(2, 30), time(2, 59)])
def test_ambiguous_time_is_the_earlier_instant_and_reported(wall: time) -> None:
    ojp = Ojp()
    search = run(connections(local_date=date(2026, 10, 25), local_time=wall), ojp, FakeBudget())
    requested = search.requested
    assert requested.ambiguous_time is True
    assert requested.utc_offset == CEST  # the earlier of the two instants
    assert (requested.local_date, requested.local_time) == (date(2026, 10, 25), wall)
    assert requested.departure.utcoffset() == CEST
    utc = datetime(2026, 10, 25, wall.hour - 2, wall.minute, tzinfo=UTC)
    # PEP 495: an ambiguous time never equals a time in another zone; compare in UTC.
    assert requested.departure.astimezone(UTC) == utc
    assert f"<DepArrTime>{utc:%Y-%m-%dT%H:%M:%SZ}</DepArrTime>".encode() in ojp.bodies[0]


def test_seconds_are_kept_as_entered() -> None:
    requested = zurich_departure(date(2026, 12, 9), time(8, 15, 42))
    assert requested.departure.time() == time(8, 15, 42)


def test_every_day_of_a_year_resolves_at_noon() -> None:
    for offset in range(366):
        requested = zurich_departure(date(2026, 1, 1) + timedelta(days=offset), time(12, 0))
        assert requested.utc_offset in (CET, CEST) and not requested.ambiguous_time


# --- Budget and errors ---


@pytest.mark.parametrize(
    "error",
    [
        ProviderRateLimited("ojp", "budget_minute", 12),
        ProviderRateLimited("ojp", "budget_day", 7_200),
        ProviderUnavailable("ojp", "budget_unavailable"),
    ],
)
@pytest.mark.parametrize("call", [stations(), connections()])
def test_refused_budget_reaches_no_ojp_and_passes_through(error: ProviderError, call: Call) -> None:
    ojp = Ojp()
    with pytest.raises(ProviderError) as caught:
        run(call, ojp, FakeBudget(error))
    assert caught.value is error and ojp.bodies == []


def _raise(exc: Exception) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


@pytest.mark.parametrize(
    ("handler", "error_type", "reason"),
    [
        (lambda r: httpx.Response(401), ProviderAuthError, "http_401"),
        (lambda r: httpx.Response(503), ProviderUnavailable, "http_503"),
        (_raise(httpx.ReadTimeout("t")), ProviderTimeout, "timeout"),
        (_raise(httpx.ConnectError("x")), ProviderUnavailable, "network"),
        (lambda r: httpx.Response(200, content=b"<OJP"), ProviderBadResponse, "malformed_xml"),
        (
            lambda r: httpx.Response(302, headers={"location": "/x"}),
            ProviderBadResponse,
            "http_302",
        ),
    ],
)
@pytest.mark.parametrize("call", [stations(), connections()])
def test_client_errors_pass_through(
    handler: Handler, error_type: type[ProviderError], reason: str, call: Call
) -> None:
    budget = FakeBudget()
    with pytest.raises(ProviderError) as caught:
        run(call, Ojp(handler), budget)
    assert type(caught.value) is error_type and caught.value.reason == reason
    assert budget.acquired == 1  # a failed request still counts


def test_ojp_rate_limit_keeps_retry_after() -> None:
    ojp = Ojp(lambda request: httpx.Response(429, headers={"retry-after": "7"}))
    with pytest.raises(ProviderRateLimited) as caught:
        run(stations(), ojp, FakeBudget())
    assert caught.value.reason == "http_429" and caught.value.retry_after == 7


# --- Factory: one way in, always with the PostgreSQL budget ---


def _settings(**overrides: Any) -> Any:
    values: dict[str, Any] = {
        "ojp_api_key": KEY,
        "ojp_requestor_ref": FAKE_OJP_REQUESTOR_REF,
        "database_url": FAKE_SECRETS["database_url"],
    } | overrides
    return load_settings(**values)


def test_factory_uses_the_postgres_budget() -> None:
    settings = _settings()
    database = Database.from_settings(settings)  # lazy: no connection is opened
    try:
        service = TrainsService.from_settings(settings, database)
        assert service is not None
        assert isinstance(service._client._budget, PostgresOjpBudget)
        assert repr(service) == "TrainsService()" and KEY not in repr(vars(service))
        asyncio.run(service.aclose())
    finally:
        database.dispose()


def test_factory_without_database_is_disabled(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    assert TrainsService.from_settings(_settings(), None) is None
    assert "DATABASE_URL" in caplog.text and KEY not in caplog.text


@pytest.mark.parametrize("missing", ["ojp_api_key", "ojp_requestor_ref"])
def test_factory_without_trains_settings_is_disabled(
    missing: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    settings = _settings(**{missing: None})
    database = Database.from_settings(settings)
    try:
        assert TrainsService.from_settings(settings, database) is None
    finally:
        database.dispose()
    assert missing.upper() in caplog.text
    assert KEY not in caplog.text and FAKE_DB_PASSWORD not in caplog.text


def test_unreachable_database_fails_closed(caplog: pytest.LogCaptureFixture) -> None:
    """PostgreSQL down → no request to OJP, a fixed error, nothing about the database."""
    caplog.set_level(logging.DEBUG)
    url = f"postgresql://user:{FAKE_DB_PASSWORD}@127.0.0.1:1/db"
    settings = _settings(database_url=url, db_connect_timeout=2)
    database = Database.from_settings(settings)
    ojp = Ojp()

    async def main() -> None:
        service = TrainsService.from_settings(
            settings, database, transport=httpx.MockTransport(ojp)
        )
        assert service is not None
        async with service:
            await service.search_stations("Bern", language="de")

    try:
        with pytest.raises(ProviderUnavailable) as caught:
            asyncio.run(main())
    finally:
        database.dispose()
    assert caught.value.reason == "budget_unavailable"
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert ojp.bodies == []
    for text in (str(caught.value), caplog.text):
        assert FAKE_DB_PASSWORD not in text and "127.0.0.1" not in text and "Bern" not in text


# --- Cache ---


def run_cached[T](
    call: Callable[[TrainsService], Awaitable[T]], ojp: Ojp, budget: FakeBudget, cache: TrainsCache
) -> T:
    async def main() -> T:
        client = OjpClient(
            SecretStr(KEY),
            FAKE_OJP_REQUESTOR_REF,
            budget=budget,
            transport=httpx.MockTransport(ojp),
        )
        async with TrainsService(client, cache=cache) as service:
            return await call(service)

    return asyncio.run(main())


def test_factory_gives_the_service_a_cache() -> None:
    settings = _settings()
    database = Database.from_settings(settings)  # lazy: no connection is opened
    try:
        service = TrainsService.from_settings(settings, database)
        assert service is not None
        assert isinstance(service._cache, TrainsCache)
        asyncio.run(service.aclose())
    finally:
        database.dispose()


def test_without_a_cache_every_search_asks_ojp() -> None:
    ojp, budget = Ojp(), FakeBudget()

    async def twice(service: TrainsService) -> None:
        await service.search_stations("Bern", language="de")
        await service.search_stations("Bern", language="de")

    run(twice, ojp, budget)
    assert (len(ojp.bodies), budget.acquired) == (2, 2)


def test_identical_concurrent_searches_share_one_request() -> None:
    ojp, budget = Ojp(), FakeBudget()

    async def together(service: TrainsService) -> list[ConnectionSearch]:
        return list(await asyncio.gather(*(connections()(service) for _ in range(5))))

    found = run_cached(together, ojp, budget, TrainsCache())

    assert (len(ojp.bodies), budget.acquired) == (1, 1)
    assert all(search.result is found[0].result for search in found)


def test_the_cache_key_is_the_validated_input() -> None:
    ojp, budget = Ojp(), FakeBudget()
    cache = TrainsCache()

    async def variants(service: TrainsService) -> None:
        await connections()(service)
        await connections(origin_ref=" 8503000 ", destination_name="Bern ")(service)  # trimmed
        await connections(language="en")(service)
        await connections(language="ru")(service)  # ru searches in en: same entry
        await stations(query="Bern")(service)
        await stations(query=" Bern")(service)
        await stations(query="bern")(service)  # case is not assumed to be irrelevant

    run_cached(variants, ojp, budget, cache)
    assert (len(ojp.bodies), budget.acquired) == (4, 4)
    assert (len(cache.connections), len(cache.stations)) == (2, 2)


def test_invalid_input_is_refused_before_the_cache() -> None:
    ojp, budget = Ojp(), FakeBudget()
    cache = TrainsCache()

    async def invalid(service: TrainsService) -> None:
        with pytest.raises(TrainSearchInputError):
            await connections(local_time=time(2, 30), local_date=date(2026, 3, 29))(service)
        with pytest.raises(TrainSearchInputError):
            await stations(query="   ")(service)

    run_cached(invalid, ojp, budget, cache)
    assert (len(ojp.bodies), budget.acquired, len(cache.connections), len(cache.stations)) == (
        0,
        0,
        0,
        0,
    )


def test_a_cached_search_does_not_need_the_budget() -> None:
    ojp, budget = Ojp(), FakeBudget()

    async def search_then_lose_the_database(service: TrainsService) -> None:
        await connections()(service)
        budget.error = ProviderUnavailable("ojp", "budget_unavailable")
        await connections()(service)  # cached
        with pytest.raises(ProviderUnavailable):
            await connections(limit=4)(service)  # not cached: the budget still decides

    run_cached(search_then_lose_the_database, ojp, budget, TrainsCache())
    assert len(ojp.bodies) == 1


# --- Instants outside the UTC range of datetime ---


@pytest.mark.parametrize("wall", [time(0, 0), time(0, 34), time(0, 34, 7, 999_999)])
def test_a_time_without_a_representable_utc_instant_is_invalid(wall: time) -> None:
    # 0001-01-01 Europe/Zurich is local mean time +00:34:08: the UTC instant would be in
    # year 0. A controlled input error, not an OverflowError.
    with pytest.raises(TrainSearchInputError) as caught:
        zurich_departure(date(1, 1, 1), wall)
    assert caught.value.reason == "invalid_datetime"
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_the_first_representable_instant_is_accepted() -> None:
    requested = zurich_departure(date(1, 1, 1), time(0, 34, 8))
    assert requested.departure.astimezone(UTC) == datetime(1, 1, 1, tzinfo=UTC)


def test_the_last_date_is_accepted() -> None:
    requested = zurich_departure(date(9999, 12, 31), time(23, 59, 59))
    assert requested.departure.astimezone(UTC) == datetime(9999, 12, 31, 22, 59, 59, tzinfo=UTC)
