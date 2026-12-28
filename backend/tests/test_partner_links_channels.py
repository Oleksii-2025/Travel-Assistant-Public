"""Every combination of the two Partner Links channels, website and Mini App, from the
server's ``.env`` to the link: the values go through ``docker-compose.production.yml`` as
Compose passes them, then the application starts with its own wiring (``create_app``).

Offline only: the Links API is a stand-in below the real client, all values are test values."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from app.core.config import ConfigurationError, load_settings
from app.main import create_app
from app.modules.flights import links_service
from tests.fakes import FAKE_SECRETS
from tests.test_auth_api import init_data
from tests.test_docker_compose_production import PROD_COMPOSE
from tests.test_flights_links_service import FakeLinksBudget
from tests.test_flights_search_link_api import LINK, SEARCH, follow
from tests.test_guest_access import ME, SITE, TELEGRAM, FakeUsers, guest, profile
from tests.test_trains_api import NOW

PLAIN = "https://www.aviasales.com/search/ZRH1402LON1"
WEB = {"TRAVELPAYOUTS_WEB_TRS": "4444", "TRAVELPAYOUTS_WEB_MARKER": "777003"}
MINIAPP = {"TRAVELPAYOUTS_MINIAPP_TRS": "4343", "TRAVELPAYOUTS_MINIAPP_MARKER": "777002"}
WEB_ON = {"PARTNER_LINKS_WEB_ENABLED": "true"}
MINIAPP_ON = {"PARTNER_LINKS_MINIAPP_ENABLED": "true"}
CHANNELS = {"web": (WEB_ON, WEB), "miniapp": (MINIAPP_ON, MINIAPP)}
OTHER = {"web": "miniapp", "miniapp": "web"}

# The server's .env without anything about Partner Links.
ENV_FILE = {
    "POSTGRES_DB": "fake_db",
    "POSTGRES_USER": "fake-user",
    "POSTGRES_PASSWORD": "fake-password",
    "MINIAPP_URL": f"{SITE}/",
    "FLIGHTS_ENABLED": "true",
    "WEB_GUEST_ENABLED": "true",
    "AVIASALES_SEARCH_LINKS_ENABLED": "true",
    "TRAVELPAYOUTS_MARKET": "ch",
    **{
        name: FAKE_SECRETS[name.lower()]
        for name in (
            "TELEGRAM_BOT_TOKEN",
            "SESSION_SIGNING_KEY",
            "OUTBOUND_SIGNING_KEY",
            "TRAVELPAYOUTS_API_TOKEN",
        )
    },
}
_REFERENCE = re.compile(r"\$\{([A-Z0-9_]+)(?::([-?])([^}]*))?\}")


def compose_environment(env_file: dict[str, str]) -> dict[str, str]:
    """The environment of the ``api`` container: Compose's ``${X:-d}`` and ``${X:?m}``."""

    def value(match: re.Match[str]) -> str:
        name, kind, text = match.groups()
        found = env_file.get(name, "")
        assert found or kind != "?", f"{name}: {text}"
        return found or (text if kind == "-" else "")

    api = yaml.safe_load(PROD_COMPOSE.read_text(encoding="utf-8"))["services"]["api"]
    return {key: _REFERENCE.sub(value, str(raw)) for key, raw in api["environment"].items()}


class LinksApi:
    """Answers like the real Links API; ``fail`` answers for the marker given instead."""

    def __init__(self) -> None:
        self.markers: list[int] = []
        self.fail: dict[int, Callable[[httpx.Request], httpx.Response]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url == "https://api.travelpayouts.com/links/v1/create"
        body = json.loads(request.content)
        self.markers.append(body["marker"])
        if body["marker"] in self.fail:
            return self.fail[body["marker"]](request)
        (link,) = body["links"]
        query = {"trs": body["trs"], "marker": body["marker"], "sub_id": link["sub_id"]}
        entry = {"url": link["url"], "code": "success"}
        entry["partner_url"] = f"https://tp.media/r?{urlencode(query | {'u': link['url']})}"
        result = {k: body[k] for k in ("trs", "marker", "shorten")} | {"links": [entry]}
        return httpx.Response(200, json={"result": result, "code": "success", "status": 200})


@pytest.fixture
def links_api(monkeypatch: pytest.MonkeyPatch) -> LinksApi:
    api = LinksApi()

    async def handle(_self: object, request: httpx.Request) -> httpx.Response:
        await request.aread()
        return api(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    monkeypatch.setattr(links_service, "PostgresLinksBudget", lambda _database: FakeLinksBudget())
    return api


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch) -> Callable[..., TestClient]:
    """The api container started with this ``.env``, or ``ConfigurationError``."""

    def run(*parts: dict[str, str]) -> TestClient:
        env_file = dict(ENV_FILE)
        for part in parts:
            env_file |= part
        for key, value in compose_environment(env_file).items():
            monkeypatch.setenv(key, value)
        app = create_app(load_settings(), users=FakeUsers(profile()), clock=lambda: NOW)  # type: ignore[arg-type]
        return TestClient(app, base_url=SITE, raise_server_exceptions=False)

    return run


def session(client: TestClient, channel: str) -> dict[str, str]:
    if channel == "web":
        return guest(client)
    login = client.post(TELEGRAM, json={"init_data": init_data(auth_date=NOW)})
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def search(client: TestClient, channel: str, **changes: Any) -> dict[str, Any]:
    """The link offered to a user of ``channel`` and where its ``/out`` leads."""
    headers = session(client, channel)
    assert client.get(ME, headers=headers).json()["search_links_available"] is True
    response = client.post(LINK, json=SEARCH | changes, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["url"].startswith(f"{SITE}/out?")
    redirect = follow(client, body["url"])
    assert redirect.status_code == 302
    return {"partner": body["partner"], "target": redirect.headers["location"], "url": body["url"]}


def assert_partner(found: dict[str, Any], channel: str) -> None:
    upper = channel.upper()
    values = CHANNELS[channel][1]
    assert found["partner"] is True
    target = urlsplit(found["target"])
    assert (target.scheme, target.netloc) == ("https", "tp.media")
    assert parse_qs(target.query) == {
        "trs": [values[f"TRAVELPAYOUTS_{upper}_TRS"]],
        "marker": [values[f"TRAVELPAYOUTS_{upper}_MARKER"]],
        "sub_id": [{"web": "travel_assistant_web", "miniapp": "telegram_miniapp"}[channel]],
        "u": [PLAIN],
    }


def assert_plain(found: dict[str, Any]) -> None:
    assert found["partner"] is False and found["target"] == PLAIN


# --- on and off -------------------------------------------------------------------------------


@pytest.mark.parametrize("web", [False, True], ids=["web off", "web on"])
@pytest.mark.parametrize("miniapp", [False, True], ids=["miniapp off", "miniapp on"])
def test_each_channel_needs_only_its_own_values(
    start: Callable[..., TestClient], links_api: LinksApi, web: bool, miniapp: bool
) -> None:
    """A channel that is off has no values at all here, and the api starts."""
    on = {"web": web, "miniapp": miniapp}
    parts = [part for channel, is_on in on.items() if is_on for part in CHANNELS[channel]]
    with start(*parts) as client:
        assert client.get("/health").status_code == 200
        for channel, is_on in on.items():
            found = search(client, channel)
            if is_on:
                assert_partner(found, channel)
            else:
                assert_plain(found)
    assert sorted(links_api.markers) == [777002] * miniapp + [777003] * web


@pytest.mark.parametrize("channel", ["web", "miniapp"])
@pytest.mark.parametrize("leftover", ["same as the other", "not a number"])
def test_the_values_of_a_channel_that_is_off_are_not_judged(
    start: Callable[..., TestClient], links_api: LinksApi, channel: str, leftover: str
) -> None:
    """Only one channel on: whatever is written for the other does not stop the start."""
    switch, values = CHANNELS[channel]
    names = CHANNELS[OTHER[channel]][1]
    texts = values.values() if leftover == "same as the other" else ("abc", "-1")
    with start(switch, values, dict(zip(names, texts, strict=True))) as client:
        assert_partner(search(client, channel), channel)
        assert_plain(search(client, OTHER[channel]))
    assert len(links_api.markers) == 1


def test_equal_values_are_allowed_while_both_channels_are_off(
    start: Callable[..., TestClient], links_api: LinksApi
) -> None:
    same = dict(zip(MINIAPP, WEB.values(), strict=True))
    with start(WEB, same) as client:
        assert_plain(search(client, "web"))
        assert_plain(search(client, "miniapp"))
    assert links_api.markers == []


def test_one_trs_for_both_channels_stops_the_start(start: Callable[..., TestClient]) -> None:
    same = {"TRAVELPAYOUTS_MINIAPP_TRS": WEB["TRAVELPAYOUTS_WEB_TRS"]}
    with pytest.raises(ConfigurationError, match="TRAVELPAYOUTS_MINIAPP_TRS") as caught:
        start(WEB_ON, WEB, MINIAPP_ON, MINIAPP, same)
    assert WEB["TRAVELPAYOUTS_WEB_TRS"] not in str(caught.value)


def test_the_one_marker_of_the_account_serves_both_channels(
    start: Callable[..., TestClient], links_api: LinksApi
) -> None:
    """The api starts, and every channel still gets the link of its own project."""
    marker = WEB["TRAVELPAYOUTS_WEB_MARKER"]
    same = {"TRAVELPAYOUTS_MINIAPP_MARKER": marker}
    with start(WEB_ON, WEB, MINIAPP_ON, MINIAPP, same) as client:
        assert client.get("/health").status_code == 200
        assert_partner(search(client, "web"), "web")
        found = search(client, "miniapp")
        assert found["partner"] is True
        query = parse_qs(urlsplit(found["target"]).query)
        assert query["trs"] == [MINIAPP["TRAVELPAYOUTS_MINIAPP_TRS"]]
        assert (query["marker"], query["sub_id"]) == ([marker], ["telegram_miniapp"])
    assert links_api.markers == [int(marker)] * 2


@pytest.mark.parametrize("other_on", [False, True], ids=["other off", "other on"])
@pytest.mark.parametrize("channel", ["web", "miniapp"])
@pytest.mark.parametrize("missing", ["TRS", "MARKER", "TRAVELPAYOUTS_API_TOKEN"])
def test_a_channel_that_is_on_needs_its_values_and_the_shared_token(
    start: Callable[..., TestClient], channel: str, missing: str, other_on: bool
) -> None:
    switch, values = CHANNELS[channel]
    others = CHANNELS[OTHER[channel]] if other_on else ()
    name = missing if missing.startswith("T") and "_" in missing else ""
    name = name or f"TRAVELPAYOUTS_{channel.upper()}_{missing}"
    with pytest.raises(ConfigurationError, match=name) as caught:
        start(switch, values, *others, {name: ""})
    if "API_TOKEN" not in name:  # the complete channel is not blamed
        assert f"TRAVELPAYOUTS_{OTHER[channel].upper()}_" not in str(caught.value)


# --- failures ---------------------------------------------------------------------------------


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


def _foreign_host(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    entry = {"url": body["links"][0]["url"], "code": "success"}
    entry["partner_url"] = "https://evil.example/r?u=1"
    return httpx.Response(200, json={"result": {"links": [entry]}, "code": "success"})


FAILURES: dict[str, Callable[[httpx.Request], httpx.Response]] = {
    **{str(code): lambda _r, c=code: httpx.Response(c, json={}) for code in (401, 403, 429, 500)},  # type: ignore[misc]
    "timeout": _timeout,
    "foreign host": _foreign_host,
}


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("channel", ["web", "miniapp"])
def test_a_failing_channel_gets_the_plain_link_and_the_other_goes_on(
    start: Callable[..., TestClient], links_api: LinksApi, channel: str, failure: str
) -> None:
    """The plain link still goes through the signed ``/out``; neither the failure nor the
    quiet time after it reaches the other channel, before or after."""
    failing = int(CHANNELS[channel][1][f"TRAVELPAYOUTS_{channel.upper()}_MARKER"])
    links_api.fail[failing] = FAILURES[failure]
    with start(WEB_ON, WEB, MINIAPP_ON, MINIAPP) as client:
        found = search(client, channel)
        assert_plain(found)
        assert "marker" not in found["url"] and "evil.example" not in found["url"]
        assert follow(client, found["url"].replace("aviasales", "evil")).status_code == 400
        assert_partner(search(client, OTHER[channel]), OTHER[channel])
        assert search(client, channel, adults=2)["partner"] is False
        assert search(client, OTHER[channel], adults=2)["partner"] is True
    # Only an unusable answer is no reason to wait; everything else is asked once.
    assert links_api.markers.count(failing) == (2 if failure == "foreign host" else 1)
    assert len(links_api.markers) - links_api.markers.count(failing) == 2
