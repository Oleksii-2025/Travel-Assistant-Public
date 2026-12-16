"""Trusted proxies — FORWARDED_ALLOW_IPS and RATE_LIMIT_TRUSTED_PROXIES.

Default deny: no external proxy is trusted unless both lists name it. The values here are
documentation and private test addresses, never the production ones. No
PostgreSQL (HealthyDatabase, FakeDatabase) and no network: uvicorn's ProxyHeadersMiddleware
runs in the same process around the app.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from uvicorn.config import Config
from uvicorn.main import main as uvicorn_cli
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.core.config import MAX_PROXY_PREFIX, ConfigurationError, Settings, load_settings
from app.core.ratelimit import RateLimits, client_ip, parse_networks
from app.main import create_app
from app.modules.users import UsersService
from tests.test_docker_build import DOCKERFILE
from tests.test_docker_compose_production import PROD_COMPOSE
from tests.test_ratelimit import (
    NOW,
    FakeMonotonic,
    HealthyDatabase,
    assert_429,
    auth,
    settings_for,
)
from tests.test_users import Clock, FakeDatabase

# uvicorn's own default when FORWARDED_ALLOW_IPS is unset (uvicorn/config.py).
UVICORN_DEFAULT = "127.0.0.1,::1"
PROXY = "10.20.30.40"  # a test address standing for cloudflared
PROXY_V6 = "fd00:20:30::40"


def load(**values: str) -> Settings:
    return load_settings(_env_file=None, **values)


def rejected(**values: str) -> str:
    with pytest.raises(ConfigurationError) as excinfo:
        load(**values)
    return str(excinfo.value)


# --- defaults --------------------------------------------------------------------------


def test_both_lists_are_empty_by_default_and_no_proxy_is_trusted() -> None:
    settings = load()
    assert settings.forwarded_allow_ips == ""
    assert settings.rate_limit_trusted_proxies == ""
    assert RateLimits.from_settings(settings).trusted_proxies == ()


def test_uvicorns_own_default_is_accepted_without_a_rate_limit_list() -> None:
    # Loopback only: the value uvicorn uses by itself, never an external proxy.
    assert load(forwarded_allow_ips=UVICORN_DEFAULT).forwarded_allow_ips == UVICORN_DEFAULT


# --- the two lists must agree ----------------------------------------------------------


@pytest.mark.parametrize(
    ("forwarded", "rate_limit"),
    [
        (PROXY, PROXY),
        (PROXY, f"{PROXY}/32"),  # the same address written as a network
        ("10.20.30.0/24", "10.20.30.0/24"),
        ("10.20.30.40, 10.20.30.41", "10.20.30.41 10.20.30.40"),  # order and separators
        ("127.0.0.1, ::1, 10.20.30.40", PROXY),  # loopback aside
    ],
    ids=["ipv4", "ipv4 as /32", "ipv4 /24", "two in any order", "loopback aside"],
)
def test_the_same_ipv4_proxies_are_accepted(forwarded: str, rate_limit: str) -> None:
    settings = load(forwarded_allow_ips=forwarded, rate_limit_trusted_proxies=rate_limit)
    assert RateLimits.from_settings(settings).trusted_proxies == parse_networks(rate_limit)


@pytest.mark.parametrize(
    ("forwarded", "rate_limit"),
    [
        (PROXY_V6, PROXY_V6),
        (PROXY_V6, "FD00:20:30:0::40/128"),  # another spelling of the same address
        ("fd00:20:30::/64", "fd00:20:30::/64"),
        (f"{PROXY}, {PROXY_V6}", f"{PROXY_V6} {PROXY}"),
    ],
    ids=["ipv6", "ipv6 other spelling", "ipv6 /64", "ipv4 and ipv6"],
)
def test_the_same_ipv6_proxies_are_accepted(forwarded: str, rate_limit: str) -> None:
    load(forwarded_allow_ips=forwarded, rate_limit_trusted_proxies=rate_limit)


@pytest.mark.parametrize(
    ("forwarded", "rate_limit"),
    [
        (PROXY, ""),  # uvicorn trusts the proxy, the rate limits do not
        ("", PROXY),  # the rate limits trust it, uvicorn does not
        (PROXY, "10.20.30.41"),
        ("10.20.30.40, 10.20.30.41", PROXY),  # one more on one side
        ("10.20.30.0/24", PROXY),  # a network on one side, one address on the other
        (PROXY_V6, PROXY),
        (UVICORN_DEFAULT, PROXY),
    ],
    ids=[
        "uvicorn only",
        "rate limits only",
        "different addresses",
        "one more",
        "network vs address",
        "ipv6 vs ipv4",
        "default vs proxy",
    ],
)
def test_different_lists_are_rejected(forwarded: str, rate_limit: str) -> None:
    message = rejected(forwarded_allow_ips=forwarded, rate_limit_trusted_proxies=rate_limit)
    assert "FORWARDED_ALLOW_IPS and RATE_LIMIT_TRUSTED_PROXIES must list the same" in message


# --- what a list may contain -----------------------------------------------------------

_BOTH = ("forwarded_allow_ips", "rate_limit_trusted_proxies")


@pytest.mark.parametrize("field", _BOTH)
@pytest.mark.parametrize(
    "value",
    [
        "*",
        "0.0.0.0/0",
        "::/0",
        "0.0.0.0",  # noqa: S104 - a value that must be rejected, not a bind address
        "::",
        # Wide private networks: every private network of a host, or a whole Docker pool.
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "172.17.0.0/16",
        "fd00::/8",
        # One step past the threshold.
        "10.20.30.0/23",
        "fd00:20:30::/63",
    ],
)
def test_wildcards_and_wide_networks_are_rejected(field: str, value: str) -> None:
    message = rejected(**{field: value})
    assert field.upper() in message


@pytest.mark.parametrize(
    "value",
    [
        "10.20.30.0/24",  # the threshold for IPv4
        "10.20.30.0/25",
        "10.20.30.40/32",
        PROXY,
        "fd00:20:30::/64",  # the threshold for IPv6
        "fd00:20:30::/96",
        f"{PROXY_V6}/128",
        PROXY_V6,
    ],
)
def test_single_addresses_and_narrow_networks_are_accepted(value: str) -> None:
    load(forwarded_allow_ips=value, rate_limit_trusted_proxies=value)


def test_the_threshold_is_a_24_for_ipv4_and_a_64_for_ipv6() -> None:
    assert MAX_PROXY_PREFIX == {4: 24, 6: 64}


@pytest.mark.parametrize("field", _BOTH)
@pytest.mark.parametrize(
    "value",
    [
        "cloudflared",  # a host name: never resolved, never trusted
        "localhost",
        "api",
        "10.20.30.40:8000",
        "[fd00:20:30::40]",
        "10.20.30.400",
        "10.20.30.0/33",
        "fd00:20:30::/129",
        "10.20.30.5/24",  # host bits: uvicorn would keep it as a literal matching nothing
        "unix:/run/proxy.sock",
    ],
)
def test_host_names_and_malformed_values_are_rejected(field: str, value: str) -> None:
    message = rejected(**{field: value})
    assert field.upper() in message


@pytest.mark.parametrize(
    "value",
    [
        "10.20.30.40 10.20.30.41",  # uvicorn splits on commas only
        "10.20.30.40,",
        ",10.20.30.40",
        "10.20.30.40,,10.20.30.41",
    ],
)
def test_forwarded_allow_ips_is_a_comma_separated_list(value: str) -> None:
    assert "FORWARDED_ALLOW_IPS" in rejected(forwarded_allow_ips=value)


@pytest.mark.parametrize(
    "values",
    [
        {"forwarded_allow_ips": "proxy-fake.internal"},
        {"rate_limit_trusted_proxies": "proxy-fake.internal"},
        {"forwarded_allow_ips": "10.99.0.0/8"},
        {"rate_limit_trusted_proxies": "10.99.0.0/8"},
        {"forwarded_allow_ips": "10.99.77.66 10.99.77.65"},
        {"forwarded_allow_ips": "10.99.77.66", "rate_limit_trusted_proxies": "10.99.77.65"},
    ],
)
def test_error_messages_never_echo_the_value(values: dict[str, str]) -> None:
    message = rejected(**values)
    for value in values.values():
        for part in value.replace(",", " ").split():
            assert part not in message
            assert part.split("/")[0] not in message


# --- uvicorn reads an accepted value the same way -------------------------------------


class _Captured:
    """An ASGI app that only records the scope uvicorn's middleware passes on."""

    def __init__(self) -> None:
        self.scope: dict[str, Any] = {}

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.scope = dict(scope)


def _through_uvicorn(
    trusted: str, peer: str, forwarded: list[str], proto: str | None = None
) -> dict[str, Any]:
    captured = _Captured()
    middleware = ProxyHeadersMiddleware(captured, trusted_hosts=trusted)  # type: ignore[arg-type]
    headers = [(b"x-forwarded-for", value.encode()) for value in forwarded]
    if proto is not None:
        headers.append((b"x-forwarded-proto", proto.encode()))
    scope = {"type": "http", "scheme": "http", "client": (peer, 1234), "headers": headers}

    async def nothing() -> Any:
        return {}

    asyncio.run(middleware(scope, nothing, nothing))  # type: ignore[arg-type]
    return captured.scope


@pytest.mark.parametrize(
    ("value", "peer"),
    [
        (PROXY, PROXY),
        ("10.20.30.0/24", "10.20.30.200"),
        (f"{PROXY}, {PROXY_V6}", PROXY_V6),
        ("fd00:20:30::/64", "fd00:20:30::ffff"),
    ],
)
def test_uvicorn_trusts_a_peer_of_an_accepted_value(value: str, peer: str) -> None:
    settings = load(forwarded_allow_ips=value, rate_limit_trusted_proxies=value)
    scope = _through_uvicorn(settings.forwarded_allow_ips, peer, ["198.51.100.7"], "https")
    assert scope["client"][0] == "198.51.100.7"
    assert scope["scheme"] == "https"


# --- uvicorn and client_ip agree ------------------------------------------------------

PROXIES = f"{PROXY}, 10.20.30.41"


@pytest.mark.parametrize(
    ("peer", "forwarded", "client"),
    [
        (PROXY, ["198.51.100.7"], "198.51.100.7"),
        (PROXY, ["6.6.6.6, 198.51.100.7"], "198.51.100.7"),  # a forged left part
        (PROXY, ["6.6.6.6", "198.51.100.7"], "198.51.100.7"),  # two headers
        (PROXY, ["198.51.100.7, 10.20.30.41"], "198.51.100.7"),  # a chain of trusted proxies
        (PROXY, ["2001:db8::7"], "2001:db8::7"),
        ("10.20.31.7", ["198.51.100.7"], "10.20.31.7"),  # not a proxy: header ignored
        ("203.0.113.9", ["10.20.30.41"], "203.0.113.9"),  # forging a proxy address too
    ],
)
def test_uvicorn_and_the_rate_limits_find_the_same_client(
    peer: str, forwarded: list[str], client: str
) -> None:
    settings = load(forwarded_allow_ips=PROXIES, rate_limit_trusted_proxies=PROXIES)
    proxies = RateLimits.from_settings(settings).trusted_proxies
    direct = {"type": "http", "client": (peer, 1234), "headers": []}
    direct["headers"] = [(b"x-forwarded-for", value.encode()) for value in forwarded]
    rewritten = _through_uvicorn(settings.forwarded_allow_ips, peer, forwarded)

    assert rewritten["client"][0] == client  # what uvicorn reports to the app
    assert client_ip(direct, proxies) == client  # the rate limits without uvicorn
    assert client_ip(rewritten, proxies) == client  # and after uvicorn: no second skip


def test_a_chain_of_proxies_only_never_yields_an_address_outside_the_list() -> None:
    settings = load(forwarded_allow_ips=PROXIES, rate_limit_trusted_proxies=PROXIES)
    proxies = RateLimits.from_settings(settings).trusted_proxies
    rewritten = _through_uvicorn(settings.forwarded_allow_ips, PROXY, ["10.20.30.41"])
    found = client_ip(rewritten, proxies)
    assert any(ipaddress.ip_address(found) in network for network in proxies)


# --- the app behind uvicorn's middleware ------------------------------------------------


@pytest.fixture
def db() -> FakeDatabase:
    return FakeDatabase(Clock())


def _client(settings: Settings, db: FakeDatabase, peer: str) -> TestClient:
    clock = FakeMonotonic()
    app = create_app(
        settings,
        HealthyDatabase(),
        users=UsersService(db.unit_of_work),
        clock=lambda: NOW,
        rate_limits=RateLimits.from_settings(settings, clock=clock),
    )
    trusted = settings.forwarded_allow_ips or UVICORN_DEFAULT  # as uvicorn decides
    wrapped = ProxyHeadersMiddleware(app, trusted_hosts=trusted)  # type: ignore[arg-type]
    return TestClient(wrapped, raise_server_exceptions=False, client=(peer, 4321))  # type: ignore[arg-type]


def _behind_the_proxy(**values: object) -> Settings:
    return settings_for(
        forwarded_allow_ips=PROXY,
        rate_limit_trusted_proxies=PROXY,
        rate_limit_auth_ip_per_minute=1,
        hsts_max_age=31_536_000,
        **values,
    )


def test_through_the_trusted_proxy_each_client_has_its_own_limit(db: FakeDatabase) -> None:
    https = {"X-Forwarded-Proto": "https"}
    with _client(_behind_the_proxy(), db, PROXY) as test_client:
        a1 = auth(test_client, "forged", {"X-Forwarded-For": "198.51.100.1", **https})
        a2 = auth(test_client, "forged", {"X-Forwarded-For": "198.51.100.1", **https})
        b1 = auth(test_client, "forged", {"X-Forwarded-For": "198.51.100.2", **https})
        # The proxy appended the real address: a forged left part changes nothing.
        spoof = auth(test_client, "forged", {"X-Forwarded-For": "1.1.1.1, 198.51.100.1"})

    assert a1.status_code == 401  # type: ignore[attr-defined]
    assert_429(a2, 60)
    assert b1.status_code == 401  # type: ignore[attr-defined]
    assert_429(spoof, 60)
    # The trusted proxy's X-Forwarded-Proto makes the request https: HSTS (when enabled).
    assert a1.headers["strict-transport-security"] == "max-age=31536000"  # type: ignore[attr-defined]


def test_a_direct_peer_cannot_forge_its_address_or_https(db: FakeDatabase) -> None:
    # Any peer that is not the proxy: for example another container of the project.
    forged = {"X-Forwarded-Proto": "https"}
    with _client(_behind_the_proxy(), db, "10.20.31.7") as test_client:
        first = auth(test_client, "forged", {"X-Forwarded-For": "198.51.100.1", **forged})
        second = auth(test_client, "forged", {"X-Forwarded-For": "198.51.100.2", **forged})

    assert first.status_code == 401  # type: ignore[attr-defined]
    assert_429(second, 60)  # one key: the peer, whatever the header says
    assert "strict-transport-security" not in first.headers  # type: ignore[attr-defined]


def test_with_the_default_lists_no_header_is_trusted(db: FakeDatabase) -> None:
    settings = settings_for(rate_limit_auth_ip_per_minute=1, hsts_max_age=31_536_000)
    forged = {"X-Forwarded-Proto": "https"}
    with _client(settings, db, "203.0.113.9") as test_client:
        first = auth(test_client, "forged", {"X-Forwarded-For": "198.51.100.1", **forged})
        second = auth(test_client, "forged", {"X-Forwarded-For": "198.51.100.2", **forged})

    assert first.status_code == 401  # type: ignore[attr-defined]
    assert_429(second, 60)
    assert "strict-transport-security" not in first.headers  # type: ignore[attr-defined]


# --- the second way into uvicorn: UVICORN_FORWARDED_ALLOW_IPS --------------------------
# uvicorn's command line has auto_envvar_prefix "UVICORN": --forwarded-allow-ips is also
# read from UVICORN_FORWARDED_ALLOW_IPS, and that value replaces FORWARDED_ALLOW_IPS.


def _cli_forwarded_allow_ips(monkeypatch: pytest.MonkeyPatch, **env: str) -> str | None:
    """What uvicorn's command line passes as --forwarded-allow-ips (nothing is started)."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    context = uvicorn_cli.make_context(
        "uvicorn", ["app.main:create_app", "--factory", "--proxy-headers"]
    )
    value: str | None = context.params["forwarded_allow_ips"]
    return value


def test_uvicorns_command_line_takes_the_prefixed_variable_over_the_checked_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Why the variable is refused: it would reach uvicorn past FORWARDED_ALLOW_IPS.
    value = _cli_forwarded_allow_ips(
        monkeypatch, UVICORN_FORWARDED_ALLOW_IPS="10.20.30.99", FORWARDED_ALLOW_IPS=PROXY
    )
    assert value == "10.20.30.99"
    assert Config(_Captured(), forwarded_allow_ips=value).forwarded_allow_ips == "10.20.30.99"


def test_an_empty_prefixed_variable_is_ignored_by_uvicorns_command_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = _cli_forwarded_allow_ips(
        monkeypatch, UVICORN_FORWARDED_ALLOW_IPS="", FORWARDED_ALLOW_IPS=PROXY
    )
    assert value is None  # so uvicorn reads FORWARDED_ALLOW_IPS, which is checked
    assert Config(_Captured(), forwarded_allow_ips=value).forwarded_allow_ips == PROXY


@pytest.mark.parametrize(
    "value",
    ["*", PROXY, "10.20.30.0/24", UVICORN_DEFAULT, " "],
    ids=["wildcard", "address", "network", "loopback", "whitespace"],
)
def test_a_non_empty_uvicorn_forwarded_allow_ips_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("UVICORN_FORWARDED_ALLOW_IPS", value)
    message = rejected()
    assert "UVICORN_FORWARDED_ALLOW_IPS: Value error, must not be set" in message


def test_it_is_refused_even_next_to_correct_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UVICORN_FORWARDED_ALLOW_IPS", "*")
    message = rejected(forwarded_allow_ips=PROXY, rate_limit_trusted_proxies=PROXY)
    assert "UVICORN_FORWARDED_ALLOW_IPS" in message


@pytest.mark.parametrize("value", ["*", "10.99.77.66", "10.99.0.0/8", "proxy-fake.internal"])
def test_the_refusal_never_echoes_the_value(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("UVICORN_FORWARDED_ALLOW_IPS", value)
    message = rejected()
    assert value not in message
    assert value.split("/")[0] not in message


def test_an_empty_uvicorn_forwarded_allow_ips_is_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UVICORN_FORWARDED_ALLOW_IPS", "")
    settings = load()
    assert settings.uvicorn_forwarded_allow_ips == ""
    assert RateLimits.from_settings(settings).trusted_proxies == ()


def test_without_the_variable_the_app_starts_as_before(db: FakeDatabase) -> None:
    settings = settings_for()
    assert settings.uvicorn_forwarded_allow_ips == ""
    with _client(settings, db, "203.0.113.9") as test_client:
        assert test_client.get("/health").status_code == 200


def test_the_image_never_sets_it_or_overrides_forwarded_allow_ips() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    command = [line for line in text.splitlines() if line.startswith("CMD ")]
    assert len(command) == 1
    arguments = json.loads(command[0].removeprefix("CMD "))
    assert arguments[0] == "uvicorn"
    assert "--proxy-headers" in arguments
    assert not any(a.startswith("--forwarded-allow-ips") for a in arguments)
    assert "UVICORN_" not in text
    assert "FORWARDED_ALLOW_IPS" not in text


def test_the_production_stack_never_sets_it_or_overrides_the_api_command() -> None:
    text = PROD_COMPOSE.read_text(encoding="utf-8")
    services = yaml.safe_load(text)["services"]
    api = services["api"]
    # The api runs the image's CMD unchanged: no command or entrypoint of its own.
    assert "command" not in api
    assert "entrypoint" not in api
    for name, service in services.items():
        environment = service.get("environment", {})
        assert not any(str(key).startswith("UVICORN_") for key in environment), name
    assert "UVICORN_" not in text
    assert "--forwarded-allow-ips" not in text
