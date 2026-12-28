"""Partner links of ``POST /api/v1/flights/search-link``: the website's
(``PARTNER_LINKS_WEB_ENABLED``) and the Mini App's (``PARTNER_LINKS_MINIAPP_ENABLED``).

Offline only: the Links API is an ``httpx.MockTransport``, the partner host, ``trs``,
marker and token are test values. Most tests pretend that ``partner.example`` is approved
(``approved``); the section "the approved host" uses the lists of the application itself."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from functools import partial
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import ConfigurationError
from app.core.errors import error_body
from app.db.session import Database
from app.modules.flights import links_router, links_service
from app.modules.flights.links_service import PartnerLinks
from app.modules.flights.partner_links import PARTNER_URL_HOSTS
from app.modules.outbound import signing, targets
from tests.fakes import FAKE_SECRETS
from tests.test_auth_api import init_data
from tests.test_flights_links_projects import (
    BOT,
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
PLAIN = "https://www.aviasales.com/search/ZRH1402LON1"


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


# --- every failure: the plain page, stated as such ----------------------------------------------


def assert_plain(client: TestClient, response: httpx.Response) -> None:
    """The button stays: the plain search page behind /out, not called a partner link."""
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"url", "partner"} and body["partner"] is False
    assert follow(client, body["url"]).headers["location"] == PLAIN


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
def test_a_failure_gives_the_plain_link(
    answer: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    requests, handler = answering(**answer)
    with site(handler) as client:
        response = ask(client)
        assert_plain(client, response)
    assert len(requests) == 1  # one request, never repeated
    for value in (TOKEN, "777003", "4444"):
        assert value not in response.text and value not in caplog.text


@pytest.mark.usefixtures("approved")
def test_a_timeout_gives_the_plain_link() -> None:
    def slow(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    with site(slow) as client:
        assert_plain(client, ask(client))


@pytest.mark.usefixtures("approved")
@pytest.mark.parametrize("status", [401, 403, 500, 503])
def test_the_next_searches_do_not_repeat_a_failing_request(status: int) -> None:
    requests, handler = answering(status, json={})
    with site(handler) as client:
        for adults in (1, 2, 3):
            assert ask(client, adults=adults).json()["partner"] is False
        assert_plain(client, ask(client))
    assert len(requests) == 1


@pytest.mark.usefixtures("approved")
def test_the_shared_budget_stops_requests_before_the_documented_limit() -> None:
    """80 of the documented 100 requests a minute per marker; then nothing is sent."""
    provider, budget = Provider(), FakeLinksBudget()
    budget.log[777003] = [budget.now] * 80
    with site(provider, budget) as client:
        assert_plain(client, ask(client))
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


# --- the approved host: the application's own lists ---------------------------------------------


def real_lists(
    monkeypatch: pytest.MonkeyPatch, host: str = "tp.media", **changes: Any
) -> tuple[list[httpx.Request], TestClient]:
    """The registry as ``create_app`` builds it, over a stand-in of the Links API that
    answers with an extra number; the budget is a fake."""
    monkeypatch.setattr(links_service, "PostgresLinksBudget", lambda _db: FakeLinksBudget())
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body = json.loads(request.content)
        link = body["links"][0]
        query = {"marker": body["marker"], "sub_id": link["sub_id"], "u": link["url"]}
        entry = {"url": link["url"], "code": "success", "extra": 7}
        entry["partner_url"] = f"https://{host}/r?{urlencode(query)}"
        result = {k: body[k] for k in ("trs", "marker", "shorten")} | {"links": [entry]}
        return httpx.Response(200, json={"result": result, "code": "success", "status": 200})

    settings = settings_with(**(ON | changes))
    links = PartnerLinks.from_settings(
        settings, Database.from_settings(settings), transport=httpx.MockTransport(handler)
    )
    return requests, serve(settings, partner_links=links)


def test_the_website_gives_out_a_link_on_the_approved_host(monkeypatch: pytest.MonkeyPatch) -> None:
    requests, client = real_lists(monkeypatch)
    with client:
        assert client.get(ME, headers=guest(client)).json()["search_links_available"] is True
        body = ask(client).json()
        assert body["partner"] is True
        target = urlsplit(follow(client, body["url"]).headers["location"])
    assert (target.scheme, target.netloc) == ("https", "tp.media")
    assert parse_qs(target.query) == {
        "marker": [MARKER[WEBSITE]],
        "sub_id": ["travel_assistant_web"],
        "u": ["https://www.aviasales.com/search/ZRH1402LON1"],
    }
    assert len(requests) == 1


@pytest.mark.parametrize(
    "host",
    ["www.tp.media", "tp.media.evil.example", "xtp.media", "tp.media:443", "a@tp.media", "tp.st"]
    + ["aviasales.tpo.lv", "www.aviasales.com", "www.sbb.ch"],
)
def test_no_other_host_is_accepted(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    requests, client = real_lists(monkeypatch, host)
    with client:
        assert_plain(client, ask(client))
    assert len(requests) == 1


def test_the_mini_app_needs_only_its_own_switch_and_values(monkeypatch: pytest.MonkeyPatch) -> None:
    requests, client = real_lists(monkeypatch, **(WEB_OFF | MINIAPP_ON))
    with client:
        headers = telegram(client)
        assert client.get(ME, headers=headers).json()["search_links_available"] is True
        body = client.post(LINK, json=SEARCH, headers=headers).json()
        assert body["partner"] is True
        target = urlsplit(follow(client, body["url"]).headers["location"])
        assert_plain(client, ask(client))  # the website's project is off
    assert target.netloc == "tp.media"
    assert parse_qs(target.query) == {
        "marker": [MARKER[MINIAPP]],
        "sub_id": ["telegram_miniapp"],
        "u": [PLAIN],
    }
    assert [json.loads(r.content)["trs"] for r in requests] == [TRS[MINIAPP]]


def test_no_host_is_approved_for_the_bot() -> None:
    assert PARTNER_URL_HOSTS == frozenset() == links_service.SOURCE_HOSTS
    assert links_service.accepted_partner_hosts(BOT) == frozenset()
    assert links_service.source_hosts(BOT) == frozenset()


# --- the Mini App: the same endpoint, its own project ------------------------------------------

MINIAPP_ON: dict[str, Any] = {
    "partner_links_miniapp_enabled": True,
    "travelpayouts_miniapp_trs": str(TRS[MINIAPP]),
    "travelpayouts_miniapp_marker": MARKER[MINIAPP],
}
WEB_OFF = {"partner_links_web_enabled": False}


def both(provider: Callable[[httpx.Request], httpx.Response], **changes: Any) -> TestClient:
    links = registry(provider, sources=(MINIAPP, WEBSITE))  # type: ignore[arg-type]
    return serve(settings_with(**(ON | MINIAPP_ON | changes)), partner_links=links)


def telegram(client: TestClient) -> dict[str, str]:
    login = client.post(TELEGRAM, json={"init_data": init_data(auth_date=NOW)})
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


@pytest.mark.usefixtures("approved")
def test_each_channel_gets_the_link_of_its_own_project() -> None:
    provider = Provider()
    source = "https://www.aviasales.com/search/ZRH1402LON2002c1"
    search = SEARCH | {"return_date": "2027-02-20", "cabin": "business"}
    with both(provider) as client:
        for headers, marker in ((telegram(client), 777002), (guest(client), 777003)):
            assert client.get(ME, headers=headers).json()["search_links_available"] is True
            for _ in range(2):  # the second one comes from the project's own cache
                body = client.post(LINK, json=search, headers=headers).json()
                assert body["partner"] is True
                target = follow(client, body["url"]).headers["location"]
                assert target == partner_for(source, marker)
    assert [(b["trs"], b["marker"], b["links"][0]["sub_id"]) for b in provider.bodies] == [
        (4343, 777002, "telegram_miniapp"),
        (4444, 777003, "travel_assistant_web"),
    ]


@pytest.mark.usefixtures("approved")
def test_the_mini_apps_project_does_not_touch_the_website() -> None:
    provider = Provider()
    with both(provider, **WEB_OFF) as client:
        assert client.post(LINK, json=SEARCH, headers=telegram(client)).json()["partner"] is True
        assert len(provider.bodies) == 1
        plain = ask(client).json()
        assert plain["partner"] is False
        target = follow(client, plain["url"]).headers["location"]
    assert target == "https://www.aviasales.com/search/ZRH1402LON1"
    assert len(provider.bodies) == 1


@pytest.mark.usefixtures("approved")
@pytest.mark.parametrize("status", [400, 401, 403, 429, 500])
def test_a_failure_gives_the_mini_app_the_plain_link(status: int) -> None:
    _, handler = answering(status, json={})
    with both(handler) as client:
        assert_plain(client, client.post(LINK, json=SEARCH, headers=telegram(client)))


def one_marker(
    provider: Provider, budget: FakeLinksBudget, monkeypatch: pytest.MonkeyPatch
) -> TestClient:
    """Both channels on with the one marker of the Travelpayouts account."""
    monkeypatch.setitem(MARKER, MINIAPP, MARKER[WEBSITE])
    links = registry(provider, budget, sources=(MINIAPP, WEBSITE))
    shared = MINIAPP_ON | {"travelpayouts_miniapp_marker": MARKER[WEBSITE]}
    return serve(settings_with(**(ON | shared)), partner_links=links)


@pytest.mark.usefixtures("approved")
def test_one_marker_for_both_keeps_trs_sub_id_and_cache_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = Provider()
    with one_marker(provider, FakeLinksBudget(), monkeypatch) as client:
        callers = (telegram(client), guest(client))
        for _ in range(2):  # the second round comes from each project's own cache
            for headers in callers:
                assert client.post(LINK, json=SEARCH, headers=headers).json()["partner"] is True
    assert [(b["trs"], b["marker"], b["links"][0]["sub_id"]) for b in provider.bodies] == [
        (4343, 777003, "telegram_miniapp"),
        (4444, 777003, "travel_assistant_web"),
    ]


@pytest.mark.usefixtures("approved")
def test_one_marker_for_both_shares_the_request_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The last free request goes to one channel; the other gets the plain link and
    nothing is sent for it, so the provider's limit per marker is never passed."""
    provider, budget = Provider(), FakeLinksBudget()
    budget.log[777003] = [budget.now] * 79
    with one_marker(provider, budget, monkeypatch) as client:
        assert client.post(LINK, json=SEARCH, headers=telegram(client)).json()["partner"] is True
        assert_plain(client, ask(client))
    assert len(provider.bodies) == 1


@pytest.mark.usefixtures("approved")
def test_one_marker_for_both_shares_the_pause_after_a_429(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = Provider()
    provider.status = 429
    with one_marker(provider, FakeLinksBudget(), monkeypatch) as client:
        assert_plain(client, client.post(LINK, json=SEARCH, headers=telegram(client)))
        assert_plain(client, ask(client))
    assert len(provider.bodies) == 1  # the website did not ask again


@pytest.mark.usefixtures("approved")
def test_a_failing_project_does_not_stop_the_other(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Mini App's project has no approved source host: only its own users see it."""
    monkeypatch.setattr(links_service, "MINIAPP_SOURCE_HOSTS", frozenset())
    provider = Provider()
    with both(provider) as client:
        assert_plain(client, client.post(LINK, json=SEARCH, headers=telegram(client)))
        assert ask(client).json()["partner"] is True  # the website is not affected
    assert [body["marker"] for body in provider.bodies] == [777003]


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
def test_me_and_the_endpoint_agree_and_telegram_users_get_no_partner_link() -> None:
    provider = Provider()
    with site(provider) as client:
        assert client.get(ME, headers=guest(client)).json()["search_links_available"] is True
        login = client.post(TELEGRAM, json={"init_data": init_data(auth_date=NOW)})
        telegram = {"Authorization": f"Bearer {login.json()['access_token']}"}
        response = client.post(LINK, json=SEARCH, headers=telegram)
        assert (response.status_code, response.json()["partner"]) == (200, False)
    assert provider.bodies == []


def _refused(client: TestClient) -> None:
    assert client.get(ME, headers=guest(client)).json()["search_links_available"] is False
    response = ask(client)
    assert response.status_code == 503
    assert response.json() == error_body("service_unavailable", retryable=False)


def test_nothing_is_sent_with_a_host_that_out_does_not_know() -> None:
    provider = Provider()
    with site(provider) as client:  # approved for the client, but not on the /out list
        assert client.get(ME, headers=guest(client)).json()["search_links_available"] is True
        assert_plain(client, ask(client))
    assert provider.bodies == []


@pytest.mark.usefixtures("approved")
def test_another_projects_links_are_never_used() -> None:
    provider = Provider()
    links = registry(provider, sources=(MINIAPP,))
    with serve(settings_with(**ON), partner_links=links) as client:
        assert_plain(client, ask(client))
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
