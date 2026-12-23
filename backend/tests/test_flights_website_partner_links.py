"""Offline only: the Links API is an ``httpx.MockTransport``, the partner host, ``trs``,
marker and token are test values.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from functools import partial
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import ConfigurationError
from app.core.errors import error_body
from app.modules.flights import links_router
from app.modules.flights.partner_links import PARTNER_URL_HOSTS
from app.modules.outbound import signing, targets
from tests.fakes import FAKE_SECRETS
from tests.test_auth_api import init_data
from tests.test_flights_links_projects import (
    MARKER,
    MINIAPP,
    PARTNER_HOST,
    PARTNERS,
    TOKEN,
    TRS,
    WEBSITE,
    Provider,
    partner_for,
    registry,
)
from tests.test_flights_links_service import FakeLinksBudget
from tests.test_flights_search_link_api import LINK, SEARCH, follow
from tests.test_guest_access import ME, SITE, TELEGRAM, guest, serve, settings_with
from tests.test_trains_api import NOW

ON: dict[str, Any] = {
    "flights_enabled": True,
    "aviasales_search_links_enabled": True,
    "partner_links_web_enabled": True,
    "travelpayouts_web_trs": str(TRS[WEBSITE]),
    "travelpayouts_web_marker": MARKER[WEBSITE],
}
NO_LINK = {"url": None, "partner": False}


@pytest.fixture
def approved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test value only: the partner host is on the ``/out`` list."""
    check = partial(targets.is_allowed_target, allowed_hosts=targets.ALLOWED_HOSTS | PARTNERS)
    monkeypatch.setattr(links_router, "is_allowed_target", check)
    monkeypatch.setattr(signing, "is_allowed_target", check)


def site(
    provider: Callable[[httpx.Request], httpx.Response],
    budget: FakeLinksBudget | None = None,
    **changes: Any,
) -> TestClient:
    links = registry(provider, budget, sources=(WEBSITE,))  # type: ignore[arg-type]
    return serve(settings_with(**(ON | changes)), partner_links=links)


def ask(client: TestClient, **changes: Any) -> httpx.Response:
    return client.post(LINK, json=SEARCH | changes, headers=guest(client))


def answering(status: int = 200, **kwargs: Any) -> tuple[list[httpx.Request], Any]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, **kwargs)

    return requests, handler


# --- the way of a partner link ---------------------------------------------------------------


@pytest.mark.usefixtures("approved")
@pytest.mark.parametrize(
    ("changes", "params"),
    [
        ({}, "ZRH1402LON1"),
        ({"return_date": "2027-02-20"}, "ZRH1402LON20021"),
        ({"return_date": "2027-02-20", "cabin": "business"}, "ZRH1402LON2002c1"),
        ({"adults": 2, "children": 1, "infants": 1}, "ZRH1402LON211"),
    ],
    ids=["one way economy", "return economy", "return business", "several passengers"],
)
def test_the_search_becomes_a_partner_link_behind_out(changes: dict[str, Any], params: str) -> None:
    provider = Provider()
    with site(provider) as client:
        response = ask(client, **changes)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        body = response.json()
        assert set(body) == {"url", "partner"} and body["partner"] is True
        redirect = follow(client, body["url"])
    source = f"https://www.aviasales.com/search/{params}"
    assert provider.bodies == [
        {
            "trs": 4444,
            "marker": 777003,
            "shorten": False,
            "links": [{"url": source, "sub_id": "travel_assistant_web"}],
        }
    ]
    assert provider.headers[0]["x-access-token"] == TOKEN
    assert redirect.status_code in (302, 303, 307)
    assert redirect.headers["location"] == partner_for(source, 777003)


@pytest.mark.usefixtures("approved")
def test_a_repeated_search_reuses_the_cached_link() -> None:
    provider = Provider()
    with site(provider) as client:
        targets_seen = {follow(client, ask(client).json()["url"]).headers["location"]}
        for _ in range(4):
            targets_seen.add(follow(client, ask(client).json()["url"]).headers["location"])
        assert len(provider.bodies) == 1 and len(targets_seen) == 1
        assert ask(client, adults=2).json()["partner"] is True  # another search: its own link
    assert len(provider.bodies) == 2




def _entry(**changes: Any) -> dict[str, Any]:
    link = {
        "url": "https://www.aviasales.com/search/ZRH1402LON1",
        "code": "success",
        "partner_url": f"https://{PARTNER_HOST}/click",
    }
    return {"result": {"links": [link | changes]}, "code": "success"}


@pytest.mark.usefixtures("approved")
@pytest.mark.parametrize(
    "answer",
    [
        {"status": 400, "json": {}},
        {"status": 401, "json": {}},
        {"status": 403, "json": {}},
        {"status": 429, "json": {}},
        {"status": 500, "json": {}},
        {"status": 302, "headers": {"Location": f"https://{PARTNER_HOST}/"}},
        {"content": b"<html>not json"},
        {"json": []},
        {"json": {"result": {}}},
        {"json": {"result": {"links": []}, "code": "success"}},
        {"json": _entry(url="https://www.aviasales.com/search/ZRH1502LON1")},
        {"json": _entry(code="failed", partner_url="", message="can't create partner link")},
        {"json": _entry(partner_url="")},
        {"json": _entry(partner_url="https://www.aviasales.com/search/ZRH1402LON1")},
        {"json": _entry(partner_url="https://evil.example/click")},
        {"json": _entry(partner_url=f"https://{PARTNER_HOST}.evil.example/click")},
        {"json": _entry(partner_url=f"https://{PARTNER_HOST}@evil.example/click")},
        {"json": _entry(partner_url=f"https://{PARTNER_HOST}:8443/click")},
        {"json": _entry(partner_url=f"http://{PARTNER_HOST}/click")},
        {"json": _entry(partner_url="https://tp.st/abc")},
        {"json": _entry(partner_url="javascript:alert(1)")},
    ],
    ids=str,
)
def test_a_failure_gives_no_link_at_all(
    answer: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    requests, handler = answering(**answer)
    with site(handler) as client:
        response = ask(client)
    assert len(requests) == 1  # one request, never repeated
    assert response.status_code == 200 and response.json() == NO_LINK
    for value in (TOKEN, "777003", "4444"):
        assert value not in response.text and value not in caplog.text


@pytest.mark.usefixtures("approved")
def test_a_timeout_gives_no_link() -> None:
    def slow(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    with site(slow) as client:
        response = ask(client)
    assert response.status_code == 200 and response.json() == NO_LINK


@pytest.mark.usefixtures("approved")
def test_the_shared_budget_stops_requests_before_the_documented_limit() -> None:
    """80 of the documented 100 requests a minute per marker; then nothing is sent."""
    provider, budget = Provider(), FakeLinksBudget()
    budget.log[777003] = [budget.now] * 80
    with site(provider, budget) as client:
        assert ask(client).json() == NO_LINK
    assert provider.bodies == []


@pytest.mark.usefixtures("approved")
def test_one_failed_link_of_several_keeps_the_others() -> None:
    """The API answers per link: a failed one is a failure, the others stay usable."""
    import asyncio

    urls = [f"https://www.aviasales.com/search/ZRH1{n}02LON1" for n in (1, 2, 3)]

    def handler(_: httpx.Request) -> httpx.Response:
        links = [
            {"url": url, "code": "success", "partner_url": partner_for(url, 777003)} for url in urls
        ]
        links[1] = {"url": urls[1], "code": "failed", "partner_url": ""}
        return httpx.Response(200, json={"result": {"links": links}, "code": "success"})

    async def main() -> list[str]:
        async with registry(handler, sources=(WEBSITE,)) as links:  # type: ignore[arg-type]
            return [type(o).__name__ for o in await links.get_links(WEBSITE, urls)]

    assert asyncio.run(main()) == ["CreatedLink", "FailedLink", "CreatedLink"]


# --- the signed link --------------------------------------------------------------------------


@pytest.mark.usefixtures("approved")
def test_a_changed_or_expired_link_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with site(Provider()) as client:
        url = ask(client).json()["url"]
        assert url.startswith(f"{SITE}/out?")
        for old, new in ((PARTNER_HOST, "evil.example"), ("777003", "111111"), ("exp=", "exp=9")):
            assert old in url
            assert follow(client, url.replace(old, new)).status_code == 400
        assert follow(client, url).status_code != 400
        client.app.state.clock = lambda: NOW + 24 * 3600 + 1  # type: ignore[attr-defined]
        assert follow(client, url).status_code == 400


# --- when it is offered ------------------------------------------------------------------------


@pytest.mark.usefixtures("approved")
def test_me_and_the_endpoint_agree_and_telegram_users_are_not_served() -> None:
    provider = Provider()
    with site(provider) as client:
        assert client.get(ME, headers=guest(client)).json()["search_links_available"] is True
        login = client.post(TELEGRAM, json={"init_data": init_data(auth_date=NOW)})
        telegram = {"Authorization": f"Bearer {login.json()['access_token']}"}
        assert client.get(ME, headers=telegram).json()["search_links_available"] is False
        assert client.post(LINK, json=SEARCH, headers=telegram).status_code == 503
    assert provider.bodies == []


def _refused(client: TestClient) -> None:
    assert client.get(ME, headers=guest(client)).json()["search_links_available"] is False
    response = ask(client)
    assert response.status_code == 503
    assert response.json() == error_body("service_unavailable", retryable=False)


def test_nothing_works_until_the_partner_host_is_approved_in_the_code() -> None:
    assert PARTNER_URL_HOSTS == frozenset()
    with serve(settings_with(**ON)) as client:
        _refused(client)
    provider = Provider()
    with site(provider) as client:  # approved for the client, but not on the /out list
        _refused(client)
    assert provider.bodies == []


@pytest.mark.usefixtures("approved")
def test_another_projects_links_are_never_used() -> None:
    provider = Provider()
    links = registry(provider, sources=(MINIAPP,))
    with serve(settings_with(**ON), partner_links=links) as client:
        _refused(client)
    assert provider.bodies == []


@pytest.mark.usefixtures("approved")
@pytest.mark.parametrize("off", ["flights_enabled", "aviasales_search_links_enabled"])
def test_the_websites_own_switches_still_decide(off: str) -> None:
    provider = Provider()
    with site(provider, **{off: False}) as client:
        _refused(client)
    assert provider.bodies == []


@pytest.mark.parametrize(
    "missing", ["travelpayouts_web_trs", "travelpayouts_web_marker", "travelpayouts_api_token"]
)
def test_an_incomplete_configuration_stops_the_start(missing: str) -> None:
    with pytest.raises(ConfigurationError, match=missing.upper()) as caught:
        settings_with(**(ON | {missing: None}))
    for value in (FAKE_SECRETS["travelpayouts_api_token"], "4444", "777003"):
        assert value not in str(caught.value)
