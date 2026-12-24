"""The website's plain Aviasales search link: ``POST /api/v1/flights/search-link``.

No Links API, no provider, no database: the URL is only built and signed. Fakes only. The
same endpoint with the website's partner links on: ``test_flights_website_partner_links``."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import API_V1_PREFIX
from app.core.config import load_settings
from app.modules.flights import search_link_router
from app.modules.flights.partner_links import PARTNER_URL_HOSTS
from app.modules.flights.search_url import DIRECT_SEARCH_HOST, SOURCE_HOSTS
from app.modules.outbound.targets import ALLOWED_HOSTS
from tests.test_auth_api import init_data
from tests.test_guest_access import ME, SITE, TELEGRAM, guest, serve, settings_with
from tests.test_trains_api import NOW

LINK = f"{API_V1_PREFIX}/flights/search-link"
# NOW is 2027-01-15 in Zurich.
SEARCH = {
    "origin": "ZRH",
    "destination": "LON",
    "depart_date": "2027-02-14",
    "return_date": None,
    "cabin": "economy",
    "adults": 1,
    "children": 0,
    "infants": 0,
}


def site(**changes: Any) -> TestClient:
    on = {"flights_enabled": True, "aviasales_search_links_enabled": True}
    return serve(settings_with(**(on | changes)))


def follow(client: TestClient, url: str) -> httpx.Response:
    assert url.startswith(f"{SITE}/out?")
    return client.get(url.removeprefix(SITE), follow_redirects=False)


@pytest.mark.parametrize(
    ("changes", "params"),
    [
        ({}, "ZRH1402LON1"),
        ({"return_date": "2027-02-20"}, "ZRH1402LON20021"),
        ({"cabin": "business"}, "ZRH1402LONc1"),
        ({"return_date": "2027-02-20", "cabin": "business"}, "ZRH1402LON2002c1"),
        ({"adults": 2, "children": 1}, "ZRH1402LON21"),
        ({"adults": 2, "infants": 1, "return_date": "2027-03-01"}, "ZRH1402LON0103201"),
        ({"origin": "LON", "destination": "ZRH"}, "LON1402ZRH1"),
    ],
)
def test_the_link_keeps_the_whole_search(changes: dict[str, Any], params: str) -> None:
    with site() as client:
        response = client.post(LINK, json=SEARCH | changes, headers=guest(client))
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert set(response.json()) == {"url", "partner"}
        assert response.json()["partner"] is False
        redirect = follow(client, response.json()["url"])
    # The real /out: signature, expiry and allowlist; the target is only the documented URL.
    assert redirect.status_code in (302, 303, 307)
    assert redirect.headers["location"] == f"https://www.aviasales.com/search/{params}"


def test_nothing_identifies_the_project_or_the_visitor() -> None:
    with site() as client:
        url = client.post(LINK, json=SEARCH, headers=guest(client)).json()["url"]
    query = parse_qs(urlsplit(url).query)
    assert set(query) == {"u", "exp", "sig"}
    for word in ("marker", "sub_id", "trs", "token"):
        assert word not in url


def test_a_changed_link_is_refused() -> None:
    with site() as client:
        url = client.post(LINK, json=SEARCH, headers=guest(client)).json()["url"]
        assert "ZRH1402LON1" in url
        changed = url.replace("ZRH1402LON1", "ZRH1502LON1")
        assert follow(client, changed).status_code == 400


@pytest.mark.parametrize("website_partner", [False, True])
def test_a_telegram_user_gets_the_same_plain_link(website_partner: bool) -> None:
    """Whatever the website's own partner links are, never one of them."""
    project = {"travelpayouts_web_trs": "777003", "travelpayouts_web_marker": "888004"}
    partner = {"partner_links_web_enabled": True} | project if website_partner else {}
    with site(**partner) as client:
        login = client.post(TELEGRAM, json={"init_data": init_data(auth_date=NOW)})
        telegram = {"Authorization": f"Bearer {login.json()['access_token']}"}
        assert client.get(ME, headers=telegram).json()["search_links_available"] is True
        search = SEARCH | {"return_date": "2027-02-20", "cabin": "business"}
        response = client.post(LINK, json=search, headers=telegram)
        assert response.json()["partner"] is False
        redirect = follow(client, response.json()["url"])
    assert redirect.headers["location"] == "https://www.aviasales.com/search/ZRH1402LON2002c1"


def test_the_plain_link_stays_when_a_switched_on_project_is_not_ready() -> None:
    """Here without its service (no registry): the button does not disappear."""
    project = {"travelpayouts_miniapp_trs": "777001", "travelpayouts_miniapp_marker": "888002"}
    with site(partner_links_miniapp_enabled=True, **project) as client:
        body = client.get(ME, headers=guest(client)).json()
        assert (body["search_links_available"], body["partner_links_available"]) == (True, False)
        login = client.post(TELEGRAM, json={"init_data": init_data(auth_date=NOW)})
        telegram = {"Authorization": f"Bearer {login.json()['access_token']}"}
        assert client.get(ME, headers=telegram).json()["search_links_available"] is True
        body = client.post(LINK, json=SEARCH, headers=telegram).json()
        assert body["partner"] is False
        target = follow(client, body["url"]).headers["location"]
        assert target == "https://www.aviasales.com/search/ZRH1402LON1"


@pytest.mark.parametrize(
    "off",
    [
        {"flights_enabled": False},
        {"aviasales_search_links_enabled": False},
        {"outbound_signing_key": None},
        {"miniapp_url": None},
    ],
)
def test_off_unless_everything_is_there(off: dict[str, Any]) -> None:
    with site(**off) as client:
        headers = guest(client)
        assert client.get(ME, headers=headers).json()["search_links_available"] is False
        response = client.post(LINK, json=SEARCH, headers=headers)
    assert response.status_code == 503
    assert response.json()["error"]["retryable"] is False


def test_off_without_the_host_on_the_outbound_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(search_link_router, "is_allowed_target", lambda _url: False)
    with site() as client:
        assert client.post(LINK, json=SEARCH, headers=guest(client)).status_code == 503


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"destination": "ZRH"}, "body.destination"),
        ({"return_date": "2027-02-14"}, "body.return_date"),
        ({"return_date": "2027-02-01"}, "body.return_date"),
        ({"cabin": "first"}, "body.cabin"),
        ({"adults": 0}, "body.adults"),
        ({"origin": "zrh"}, "body.origin"),
        ({"host": "evil.example"}, "body.host"),
        ({"url": "https://evil.example/"}, "body.url"),
    ],
)
def test_an_invalid_search_is_refused(changes: dict[str, Any], field: str) -> None:
    with site() as client:
        response = client.post(LINK, json=SEARCH | changes, headers=guest(client))
    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [field]


@pytest.mark.parametrize(
    ("day", "given"),
    [("2027-01-14", False), ("2027-01-15", True), ("2028-01-14", True), ("2028-01-15", False)],
)
def test_dates_the_format_cannot_express_get_no_link(day: str, given: bool) -> None:
    with site() as client:
        response = client.post(LINK, json=SEARCH | {"depart_date": day}, headers=guest(client))
    assert response.status_code == 200
    assert (response.json()["url"] is not None) is given


def test_the_defaults_and_the_partner_lists_are_untouched() -> None:
    assert load_settings(_env_file=None).aviasales_search_links_enabled is False
    assert DIRECT_SEARCH_HOST == "www.aviasales.com"
    assert DIRECT_SEARCH_HOST in ALLOWED_HOSTS
    # The approval of the plain link is no approval for the Links API.
    assert SOURCE_HOSTS == frozenset() and PARTNER_URL_HOSTS == frozenset()
