"""``TRAVELPAYOUTS_MARKET`` and ``FlightsService.from_settings``. No network:
every client gets an ``httpx.MockTransport`` that records requests (and the root conftest
blocks any real non-loopback request)."""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Any

import httpx
import pytest

from app.core.config import FEATURE_REQUIREMENTS, ConfigurationError, Feature, load_settings
from app.modules.flights import service as service_module
from app.modules.flights.client import TravelpayoutsClient
from app.modules.flights.markets import ACCEPTED_MARKETS, PROJECT_MARKET
from app.modules.flights.schemas import MonthMatrixQuery
from app.modules.flights.service import FlightsService
from tests.fakes import FAKE_SECRETS, FakeFlightsBudget

TOKEN = FAKE_SECRETS["travelpayouts_api_token"]
MARKET = "ch"  # any accepted value: tests do not choose the product's market


def settings(**overrides: Any) -> Any:
    values: dict[str, Any] = {
        "_env_file": None,
        "app_env": "test",
        "travelpayouts_api_token": TOKEN,
        "travelpayouts_market": MARKET,
    }
    values.update(overrides)
    return load_settings(**{k: v for k, v in values.items() if v is not None})


def recorder() -> tuple[httpx.MockTransport, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"success": True, "data": [], "currency": "chf"})

    return httpx.MockTransport(handler), seen


def build(**overrides: Any) -> tuple[FlightsService | None, list[httpx.Request]]:
    transport, seen = recorder()
    return FlightsService.from_settings(
        settings(**overrides), transport=transport, budget=FakeFlightsBudget()
    ), seen


def close(service: FlightsService | None) -> None:
    if service is not None:
        asyncio.run(service.aclose())


QUERY = MonthMatrixQuery(
    origin="GVA",
    destination="ROM",
    month=date(2027, 1, 1),
    currency="CHF",
    one_way=True,
    limit=31,
)


# --- TRAVELPAYOUTS_MARKET in Settings -----------------------------------------------


def test_market_has_no_default() -> None:
    assert load_settings(_env_file=None).travelpayouts_market is None


@pytest.mark.parametrize("market", ["ch", "fr", "at"])  # Settings check the form only
def test_market_is_kept_exactly(market: str) -> None:
    assert settings(travelpayouts_market=market).travelpayouts_market == market


@pytest.mark.parametrize("market", ["", " ", "FR", "Fr", " fr", "fr ", "fra", "f", "f1", "чф"])
def test_malformed_market_is_refused_without_echoing_it(market: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        settings(travelpayouts_market=market)
    message = str(caught.value)
    # A fixed text only: the same message whatever the input, so nothing of it is echoed.
    assert message == (
        "Invalid configuration. TRAVELPAYOUTS_MARKET: "
        "Value error, must be two lower-case latin letters"
    )


def test_empty_market_in_the_environment_means_not_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRAVELPAYOUTS_MARKET", "")
    assert load_settings(_env_file=None).travelpayouts_market is None


def test_market_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRAVELPAYOUTS_MARKET", "ch")
    assert load_settings(_env_file=None).travelpayouts_market == "ch"


def test_market_is_not_a_secret_and_the_feature_requirements_are_unchanged() -> None:
    assert FEATURE_REQUIREMENTS[Feature.FLIGHTS] == ("travelpayouts_api_token",)
    configured = settings()
    assert MARKET not in configured.secret_values()
    assert TOKEN not in repr(configured)


def test_the_project_market_is_ch_and_documented() -> None:
    """One market, ``ch``; the module says so and that there is no fallback."""
    from app.modules.flights import markets

    assert PROJECT_MARKET == "ch" and frozenset({"ch"}) == ACCEPTED_MARKETS
    doc = markets.__doc__ or ""
    assert "currency=chf" in doc
    assert "no fallback" in doc


# --- FlightsService.from_settings ---------------------------------------------------


def test_valid_settings_build_the_service() -> None:
    service, seen = build()
    try:
        assert isinstance(service, FlightsService)
        assert service.market == MARKET
        assert seen == []  # building sends nothing
    finally:
        close(service)


def test_missing_token_builds_nothing(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    service, seen = build(travelpayouts_api_token=None)
    assert service is None and seen == []
    assert "TRAVELPAYOUTS_API_TOKEN" in caplog.text


def test_missing_market_builds_nothing(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    service, seen = build(travelpayouts_market=None)
    assert service is None and seen == []
    assert "TRAVELPAYOUTS_MARKET" in caplog.text
    assert TOKEN not in caplog.text


# No fallback: other valid markets are refused like any other value.
@pytest.mark.parametrize("market", ["fr", "it", "at", "ru", "us", "de", "xx", "uk", "es"])
def test_unknown_market_builds_nothing(market: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    service, seen = build(travelpayouts_market=market)
    assert service is None and seen == []
    assert "TRAVELPAYOUTS_MARKET is not an accepted value" in caplog.text
    assert f" {market}" not in caplog.text and TOKEN not in caplog.text


def test_empty_market_builds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRAVELPAYOUTS_MARKET", "")
    transport, seen = recorder()
    base = load_settings(_env_file=None, app_env="test", travelpayouts_api_token=TOKEN)
    assert (
        FlightsService.from_settings(base, transport=transport, budget=FakeFlightsBudget()) is None
        and seen == []
    )


def test_invalid_token_builds_nothing(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    service, _ = build(travelpayouts_api_token="bad token")
    assert service is None
    assert "TRAVELPAYOUTS_API_TOKEN is missing or invalid" in caplog.text
    assert "bad token" not in caplog.text


@pytest.mark.parametrize("market", sorted(ACCEPTED_MARKETS))
def test_market_reaches_the_client_unchanged(market: str) -> None:
    service, seen = build(travelpayouts_market=market)
    assert service is not None

    async def main() -> None:
        async with service:
            result = await service._month_matrix(QUERY)
            assert result.market == market

    asyncio.run(main())
    assert len(seen) == 1
    assert seen[0].url.params.get_list("market") == [market]
    # Market=ch and currency=chf, both explicit and separate.
    assert seen[0].url.params.get_list("currency") == ["chf"]


def test_token_reaches_the_client_only_in_the_header(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    service, seen = build()
    assert service is not None

    async def main() -> None:
        async with service:
            await service._month_matrix(QUERY)

    asyncio.run(main())
    assert seen[0].headers["X-Access-Token"] == TOKEN
    assert TOKEN not in str(seen[0].url)
    assert TOKEN not in repr(service) and TOKEN not in caplog.text


def test_one_request_per_call_no_retry() -> None:
    seen: list[httpx.Request] = []

    def failing(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(503)

    service = FlightsService.from_settings(
        settings(), transport=httpx.MockTransport(failing), budget=FakeFlightsBudget()
    )
    assert service is not None

    async def main() -> None:
        async with service:
            await service._month_matrix(QUERY)

    with pytest.raises(Exception, match="ProviderUnavailable"):
        asyncio.run(main())
    assert len(seen) == 1


def test_building_without_a_transport_sends_nothing() -> None:
    """A real transport is created but never used: building and closing open no connection
    (any request would hit the root conftest's network guard)."""
    service = FlightsService.from_settings(settings(), budget=FakeFlightsBudget())
    assert service is not None
    close(service)


def test_service_closes_its_client() -> None:
    service, _ = build()
    assert service is not None
    client = service._client

    async def main() -> None:
        async with service:
            assert not client.is_closed

    asyncio.run(main())
    assert client.is_closed


def test_import_creates_no_client_or_service() -> None:
    kinds = (httpx.AsyncClient, httpx.Client, TravelpayoutsClient, FlightsService)
    assert not any(isinstance(value, kinds) for value in vars(service_module).values())


def test_service_does_not_read_the_environment_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """Values come only from the Settings object given: a market set in the environment
    after Settings were built changes nothing."""
    built = settings(travelpayouts_market="ch")
    monkeypatch.setenv("TRAVELPAYOUTS_MARKET", "ru")
    service = FlightsService.from_settings(
        built, transport=recorder()[0], budget=FakeFlightsBudget()
    )
    try:
        assert service is not None and service.market == "ch"
    finally:
        close(service)
