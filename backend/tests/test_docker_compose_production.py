"""Static checks of the production stack (docker-compose.production.yml).

Docker is not available on the development machine, so nothing is started here: the
file is parsed as YAML (anchors and merge keys resolved, as Compose does) and its
structure is checked. Compose's own ``${VAR}`` interpolation is not performed; the raw
expressions are checked instead. It is a cross-check, not a substitute for
``docker compose config`` and a real start on the server.

The local development stack (docker-compose.yml) is checked in test_docker_build.py and
must stay a separate file.
"""

from __future__ import annotations

import ipaddress
import re
import string
from typing import Any

import pytest
import yaml

from app.core.config import ConfigurationError, Settings, load_settings
from app.core.ratelimit import RateLimits
from tests.test_docker_build import COMPOSE as LOCAL_COMPOSE
from tests.test_docker_build import REPO

PROD_COMPOSE = REPO / "docker-compose.production.yml"

SERVICES = {"db", "migrate", "api", "bot", "cloudflared"}
LONG_RUNNING = {"db", "api", "bot", "cloudflared"}
BACKEND_IMAGE = "travel-assistant-backend:prod"

# Per-container limits and the project's total budget.
LIMITS = {
    "db": ("768m", 0.50),
    "api": ("512m", 0.50),
    "bot": ("384m", 0.35),
    "cloudflared": ("128m", 0.25),
    "migrate": ("512m", 0.40),
}
BUDGET_MB = 3 * 1024
BUDGET_CPUS = 2.0

# Processes and threads per container.
PIDS_LIMITS = {"db": 256, "api": 128, "bot": 128, "migrate": 64, "cloudflared": 128}

# The network "edge" and the trusted proxy. The subnet is an example: any small private
# range that does not overlap another network of the host.
EDGE_SUBNET = "192.168.250.0/27"
EDGE_GATEWAY = "192.168.250.1"
EDGE_IP_RANGE = "192.168.250.16/28"
CLOUDFLARED_IP = "192.168.250.10"
TRUSTED_PROXY = "192.168.250.10/32"
PROXY_VARIABLES = ("FORWARDED_ALLOW_IPS", "RATE_LIMIT_TRUSTED_PROXIES")

# Variables that are not backend settings: PostgreSQL's own and the tunnel token.
NON_SETTINGS_VARIABLES = {"POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD", "TUNNEL_TOKEN"}
SECRETS = {
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_WEBHOOK_SECRET",
    "TRAVELPAYOUTS_API_TOKEN",
    "SESSION_SIGNING_KEY",
    "OUTBOUND_SIGNING_KEY",
    "OJP_API_KEY",
    "DATABASE_URL",
    "POSTGRES_PASSWORD",
    "TUNNEL_TOKEN",
}

_VARIABLE = re.compile(r"\$\{([A-Z][A-Z0-9_]*)(?::?[-?][^}]*)?\}")
_ONLY_A_VARIABLE = re.compile(r"^\$\{[A-Z][A-Z0-9_]*(?::-|:\?[^}]*)?\}$")
_DATABASE_URL = (
    "postgresql://${POSTGRES_USER:?Set POSTGRES_USER}:${POSTGRES_PASSWORD:?Set"
    " POSTGRES_PASSWORD}@db:5432/${POSTGRES_DB:?Set POSTGRES_DB}"
)


@pytest.fixture(scope="module")
def compose() -> dict[str, Any]:
    data = yaml.safe_load(PROD_COMPOSE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


@pytest.fixture(scope="module")
def services(compose: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return compose["services"]


def _environment(service: dict[str, Any]) -> dict[str, str]:
    env = service.get("environment", {})
    assert isinstance(env, dict), "environment must be a mapping"
    return {str(k): str(v) for k, v in env.items()}


def _strings(node: Any) -> list[str]:
    if isinstance(node, dict):
        return [s for k, v in node.items() for s in (str(k), *_strings(v))]
    if isinstance(node, list):
        return [s for item in node for s in _strings(item)]
    return [str(node)]


def _mb(value: str) -> int:
    match = re.fullmatch(r"(\d+)([mg])", value)
    assert match, value
    return int(match[1]) * (1024 if match[2] == "g" else 1)


# --- the file and its services --------------------------------------------------------


def test_production_stack_is_a_separate_file() -> None:
    assert PROD_COMPOSE.is_file()
    assert PROD_COMPOSE != LOCAL_COMPOSE
    local = yaml.safe_load(LOCAL_COMPOSE.read_text(encoding="utf-8"))
    assert local["name"] == "travel-assistant"


def test_own_project_name(compose: dict[str, Any]) -> None:
    # Not the local stack's name: its containers, networks and volumes stay apart.
    assert compose["name"] == "travel-assistant-prod"


def test_all_five_services(services: dict[str, dict[str, Any]]) -> None:
    assert set(services) == SERVICES


def test_postgres_image(services: dict[str, dict[str, Any]]) -> None:
    assert services["db"]["image"] == "postgres:17-alpine"
    assert "build" not in services["db"]


def test_backend_image_is_built_once_from_the_repository_root(
    services: dict[str, dict[str, Any]],
) -> None:
    build = services["migrate"]["build"]
    assert {k: v for k, v in build.items() if k != "args"} == {
        "context": ".",
        "dockerfile": "backend/Dockerfile",
    }
    for name in ("migrate", "api", "bot"):
        assert services[name]["image"] == BACKEND_IMAGE
    assert [n for n, s in services.items() if "build" in s] == ["migrate"]
    # Never pulled from a registry: only the image built here is used.
    assert services["api"]["pull_policy"] == "never"
    assert services["bot"]["pull_policy"] == "never"


def test_the_mini_app_and_the_backend_get_the_same_switches(
    services: dict[str, dict[str, Any]],
) -> None:
    # One variable sets both the
    # Mini App's build switch and the backend's, so they cannot differ within one .env.
    build = services["migrate"]["build"]
    assert build["args"] == {
        "VITE_FLIGHTS_ENABLED": "${FLIGHTS_ENABLED:-false}",
        "VITE_TRAINS_ENABLED": "${TRAINS_ENABLED:-false}",
    }
    for name in ("migrate", "api", "bot"):
        env = _environment(services[name])
        for switch in ("FLIGHTS_ENABLED", "TRAINS_ENABLED"):
            assert env[switch] == build["args"][f"VITE_{switch}"], (name, switch)
    # Nothing else, above all no secret, goes into the image build.
    for key in ("secrets", "ssh", "target", "additional_contexts", "dockerfile_inline"):
        assert key not in build, key


def test_commands(services: dict[str, dict[str, Any]]) -> None:
    assert services["bot"]["command"] == ["python", "-m", "app.bot"]
    assert services["migrate"]["command"] == ["alembic", "upgrade", "head"]
    # api keeps the image's CMD (uvicorn) and HEALTHCHECK.
    assert "command" not in services["api"]
    assert "healthcheck" not in services["api"]
    assert services["cloudflared"]["command"] == ["tunnel", "--no-autoupdate", "run"]


# --- network and access ---------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_no_published_or_exposed_ports(services: dict[str, dict[str, Any]], name: str) -> None:
    assert "ports" not in services[name]
    assert "expose" not in services[name]


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_no_privileges_host_access_or_docker_socket(
    services: dict[str, dict[str, Any]], name: str
) -> None:
    service = services[name]
    assert not service.get("privileged", False)
    for key in ("network_mode", "pid", "ipc", "userns_mode", "devices", "cap_add"):
        assert key not in service, key
    assert not [s for s in _strings(service) if "docker.sock" in s]


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_hardening_of_every_service(services: dict[str, dict[str, Any]], name: str) -> None:
    # All five, db included: no capabilities, no privilege gain on exec.
    assert services[name]["cap_drop"] == ["ALL"], name
    assert services[name]["security_opt"] == ["no-new-privileges:true"], name


def test_hardening_covers_all_five_services(services: dict[str, dict[str, Any]]) -> None:
    hardened = {
        name
        for name, service in services.items()
        if service.get("cap_drop") == ["ALL"]
        and service.get("security_opt") == ["no-new-privileges:true"]
    }
    assert hardened == SERVICES


def test_no_service_adds_capabilities(services: dict[str, dict[str, Any]]) -> None:
    assert [name for name, service in services.items() if "cap_add" in service] == []
    # Nor as a key anywhere in the file (an anchor, a merge): only comments may name it.
    lines = PROD_COMPOSE.read_text(encoding="utf-8").splitlines()
    assert not [ln for ln in lines if not ln.lstrip().startswith("#") and "cap_add" in ln]


def test_database_runs_as_the_image_postgres_user(services: dict[str, dict[str, Any]]) -> None:
    # uid/gid 70 = "postgres" in the official Alpine image: the entrypoint skips its root
    # phase (chown, gosu), so no capability is needed.
    assert services["db"]["user"] == "70:70"


def test_only_the_database_sets_a_user(services: dict[str, dict[str, Any]]) -> None:
    # The backend image already runs as its own non-root user (Dockerfile "USER app") and
    # cloudflared as 65532 (its image); none of them may get the database's user.
    users = {name: service["user"] for name, service in services.items() if "user" in service}
    assert users == {"db": "70:70"}


def test_project_networks(compose: dict[str, Any], services: dict[str, dict[str, Any]]) -> None:
    networks = compose["networks"]
    assert set(networks) == {"db", "edge", "egress"}
    # The database network has no route outside the host.
    assert networks["db"]["internal"] is True
    for name in ("edge", "egress"):
        assert not (networks[name] or {}).get("internal", False)
    # No network is borrowed from outside the project. Only "edge" has a fixed subnet
    # (checked below); "db" and "egress" get theirs from Docker.
    for network in networks.values():
        assert "external" not in (network or {})
    assert [name for name, network in networks.items() if "ipam" in (network or {})] == ["edge"]
    attached = {name: set(service["networks"]) for name, service in services.items()}
    assert attached == {
        "db": {"db"},
        "migrate": {"db"},
        "api": {"db", "edge"},
        "bot": {"db", "egress"},
        "cloudflared": {"edge"},
    }


def test_only_the_services_that_need_it_reach_the_database(
    services: dict[str, dict[str, Any]],
) -> None:
    on_db_network = {n for n, s in services.items() if "db" in s["networks"]}
    assert on_db_network == {"db", "migrate", "api", "bot"}
    assert "db" not in services["cloudflared"]["networks"]


def test_tunnel_and_backend_share_a_network(services: dict[str, dict[str, Any]]) -> None:
    # cloudflared reaches the backend as http://api:8000 (route configured in Cloudflare).
    assert set(services["cloudflared"]["networks"]) & set(services["api"]["networks"])


# --- edge network and trusted proxy --------------------------------------


def _edge_ipam(compose: dict[str, Any]) -> dict[str, str]:
    config = compose["networks"]["edge"]["ipam"]["config"]
    assert isinstance(config, list) and len(config) == 1, "edge: exactly one IPAM pool"
    return config[0]


def test_edge_network_has_the_fixed_subnet(compose: dict[str, Any]) -> None:
    edge = compose["networks"]["edge"]
    assert edge["driver"] == "bridge"
    assert set(edge) == {"driver", "ipam"}  # no internal, external, IPv6 or driver options
    assert set(edge["ipam"]) == {"config"}  # Docker's default IPAM driver
    assert _edge_ipam(compose) == {
        "subnet": EDGE_SUBNET,
        "gateway": EDGE_GATEWAY,
        "ip_range": EDGE_IP_RANGE,
    }


def test_edge_addresses_are_consistent(compose: dict[str, Any]) -> None:
    ipam = _edge_ipam(compose)
    subnet = ipaddress.ip_network(ipam["subnet"])  # strict: no host bits
    gateway = ipaddress.ip_address(ipam["gateway"])
    ip_range = ipaddress.ip_network(ipam["ip_range"])
    assert subnet.version == 4
    assert gateway in subnet
    assert gateway not in {subnet.network_address, subnet.broadcast_address}
    assert ip_range.subnet_of(subnet)
    assert gateway not in ip_range


def test_cloudflared_has_a_fixed_address_on_edge_only(
    compose: dict[str, Any], services: dict[str, dict[str, Any]]
) -> None:
    assert services["cloudflared"]["networks"] == {"edge": {"ipv4_address": CLOUDFLARED_IP}}
    ipam = _edge_ipam(compose)
    subnet = ipaddress.ip_network(ipam["subnet"])
    address = ipaddress.ip_address(CLOUDFLARED_IP)
    assert address in subnet
    assert address not in {
        subnet.network_address,
        subnet.broadcast_address,
        ipaddress.ip_address(ipam["gateway"]),
    }
    # Outside the automatic range: Docker never gives this address to another container.
    assert address not in ipaddress.ip_network(ipam["ip_range"])


def test_no_other_service_has_a_fixed_address(services: dict[str, dict[str, Any]]) -> None:
    for name, service in services.items():
        if name == "cloudflared":
            continue
        assert isinstance(service["networks"], list), name
    assert "ipv6_address" not in PROD_COMPOSE.read_text(encoding="utf-8")


def test_trusted_proxy_variables_only_for_the_api(services: dict[str, dict[str, Any]]) -> None:
    for name, service in services.items():
        env = _environment(service)
        found = [key for key in PROXY_VARIABLES if key in env]
        assert found == (list(PROXY_VARIABLES) if name == "api" else []), name


def test_the_api_trusts_only_cloudflared(services: dict[str, dict[str, Any]]) -> None:
    env = _environment(services["api"])
    forwarded, rate_limit = (env[key] for key in PROXY_VARIABLES)
    assert forwarded == rate_limit == TRUSTED_PROXY
    trusted = ipaddress.ip_network(forwarded)
    # Exactly cloudflared's own address, never the edge subnet or a wider network.
    assert trusted.prefixlen == 32
    assert trusted == ipaddress.ip_network(f"{CLOUDFLARED_IP}/32")
    assert trusted != ipaddress.ip_network(EDGE_SUBNET)


def test_the_trusted_proxy_passes_the_backend_checks(
    services: dict[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The values as the api gets them pass the settings checks (same list, narrow, not "*").
    for key in PROXY_VARIABLES:
        monkeypatch.setenv(key, _environment(services["api"])[key])
    settings = Settings()
    assert settings.forwarded_allow_ips == TRUSTED_PROXY
    assert RateLimits.from_settings(settings).trusted_proxies == (
        ipaddress.ip_network(TRUSTED_PROXY),
    )


# --- data ----------------------------------------------------------------------------


def test_postgres_data_in_a_named_volume(
    compose: dict[str, Any], services: dict[str, dict[str, Any]]
) -> None:
    assert services["db"]["volumes"] == ["pgdata:/var/lib/postgresql/data"]
    assert "pgdata" in compose["volumes"]
    assert "external" not in (compose["volumes"]["pgdata"] or {})


@pytest.mark.parametrize("name", sorted(SERVICES - {"db"}))
def test_no_other_mounts(services: dict[str, dict[str, Any]], name: str) -> None:
    assert "volumes" not in services[name]


# --- resources ------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(LIMITS))
def test_resource_limits(services: dict[str, dict[str, Any]], name: str) -> None:
    memory, cpus = LIMITS[name]
    assert services[name]["mem_limit"] == memory
    assert services[name]["cpus"] == pytest.approx(cpus)


def test_long_running_services_fit_the_project_budget(
    services: dict[str, dict[str, Any]],
) -> None:
    memory = sum(_mb(services[n]["mem_limit"]) for n in LONG_RUNNING)
    cpus = sum(float(services[n]["cpus"]) for n in LONG_RUNNING)
    assert memory == 1792
    assert cpus == pytest.approx(1.60)
    assert memory <= BUDGET_MB
    assert cpus <= BUDGET_CPUS


def test_all_five_services_together_fit_the_project_budget(
    services: dict[str, dict[str, Any]],
) -> None:
    # Even when the one-shot migrate runs while everything else is up (a repeated "up"):
    # 2304M RAM (within 3 GB) and exactly 2.00 CPU.
    memory = sum(_mb(s["mem_limit"]) for s in services.values())
    # In hundredths of a CPU: integers, so the comparison has no float rounding.
    centi_cpus = sum(round(float(s["cpus"]) * 100) for s in services.values())
    assert memory == 2304
    assert memory <= BUDGET_MB
    assert centi_cpus == 200
    assert centi_cpus <= round(BUDGET_CPUS * 100)


def test_pids_limits_cover_every_service() -> None:
    # The agreed table itself: exactly the five services, nothing added or dropped.
    assert set(PIDS_LIMITS) == SERVICES
    assert PIDS_LIMITS == {"db": 256, "api": 128, "bot": 128, "migrate": 64, "cloudflared": 128}


@pytest.mark.parametrize("name", sorted(PIDS_LIMITS))
def test_pids_limit(services: dict[str, dict[str, Any]], name: str) -> None:
    value = services[name]["pids_limit"]
    # An integer, not a string or float, and a real cap: 0 or -1 would mean unlimited.
    assert type(value) is int, (name, value)
    assert value == PIDS_LIMITS[name], name
    assert value > 0


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_pids_limit_is_set_only_once(services: dict[str, dict[str, Any]], name: str) -> None:
    # Compose rejects pids_limit together with a different deploy.resources.limits.pids;
    # only the service-level attribute is used.
    deploy = services[name].get("deploy") or {}
    limits = (deploy.get("resources") or {}).get("limits") or {}
    assert "pids" not in limits, name
    assert "ulimits" not in services[name], name


def test_pids_limit_appears_once_per_service_in_the_file() -> None:
    # Five settings in the raw text, one per service, none in a comment-only form.
    lines = PROD_COMPOSE.read_text(encoding="utf-8").splitlines()
    settings = [ln for ln in lines if re.fullmatch(r"    pids_limit: \d+", ln)]
    assert len(settings) == len(SERVICES)
    assert not [ln for ln in lines if "pids:" in ln and not ln.lstrip().startswith("#")]


# --- restarts, health and start order -------------------------------------------------


@pytest.mark.parametrize("name", sorted(LONG_RUNNING))
def test_long_running_services_restart(services: dict[str, dict[str, Any]], name: str) -> None:
    assert services[name]["restart"] == "unless-stopped"


def test_migrate_is_never_restarted_automatically(services: dict[str, dict[str, Any]]) -> None:
    assert services["migrate"]["restart"] == "no"
    assert services["migrate"]["healthcheck"] == {"disable": True}


def test_database_healthcheck(services: dict[str, dict[str, Any]]) -> None:
    check = services["db"]["healthcheck"]
    assert check["test"][0] == "CMD-SHELL"
    assert check["test"][1].startswith("pg_isready ")
    # $$ keeps the variables for the container's shell instead of Compose interpolation.
    assert "$${POSTGRES_USER}" in check["test"][1]
    assert "$${POSTGRES_DB}" in check["test"][1]


def test_bot_has_no_http_healthcheck(services: dict[str, dict[str, Any]]) -> None:
    # Disabled, not replaced by a check that would always pass.
    assert services["bot"]["healthcheck"] == {"disable": True}


def test_start_order(services: dict[str, dict[str, Any]]) -> None:
    assert services["migrate"]["depends_on"] == {"db": {"condition": "service_healthy"}}
    for name in ("api", "bot"):
        assert services[name]["depends_on"] == {
            "db": {"condition": "service_healthy"},
            "migrate": {"condition": "service_completed_successfully"},
        }, name
    assert services["cloudflared"]["depends_on"] == {"api": {"condition": "service_healthy"}}
    assert "depends_on" not in services["db"]


# --- logging --------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_log_rotation(services: dict[str, dict[str, Any]], name: str) -> None:
    assert services[name]["logging"] == {
        "driver": "json-file",
        "options": {"max-size": "10m", "max-file": "3"},
    }


# --- configuration and secrets --------------------------------------------------------


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_no_env_file(services: dict[str, dict[str, Any]], name: str) -> None:
    # Only the variables listed per service; never the development machine's .env.
    assert "env_file" not in services[name]


def test_no_secret_values(services: dict[str, dict[str, Any]]) -> None:
    for name, service in services.items():
        for key, value in _environment(service).items():
            if key == "DATABASE_URL":
                assert value == _DATABASE_URL, name
            elif key in SECRETS:
                assert _ONLY_A_VARIABLE.fullmatch(value), (name, key)


def test_fixed_values_are_only_non_secret_switches(services: dict[str, dict[str, Any]]) -> None:
    fixed = {
        (name, key): value
        for name, service in services.items()
        for key, value in _environment(service).items()
        if "${" not in value
    }
    expected = {}
    for name in ("migrate", "api", "bot"):
        expected[(name, "APP_ENV")] = "production"
    # Amounts stay hidden and Travelpayouts GraphQL stays off, whatever .env says.
    expected[("api", "FLIGHT_AMOUNTS_POLICY")] = "hidden"
    expected[("api", "FLIGHT_OBSERVATIONS_ENABLED")] = "false"
    # Not secret: the fixed address of cloudflared inside the project.
    for key in PROXY_VARIABLES:
        expected[("api", key)] = TRUSTED_PROXY
    assert fixed == expected


def test_no_local_paths_or_hostnames() -> None:
    text = PROD_COMPOSE.read_text(encoding="utf-8")
    assert not re.search(r"[A-Za-z]:\\|\\\\|/home/|/Users/|/root/", text)
    assert not re.search(r"(?i)\b(localhost|127\.0\.0\.1)\b", text)
    assert not re.search(r"(?i)https?://(?!api:8000)[a-z0-9.-]+\.[a-z]{2,}", text)


# An image pinned by digest: "image: <name>:<tag>@sha256:<64 hex>" as the whole value.
_PINNED_IMAGE_LINE = re.compile(r"^(\s+image: [a-z0-9./-]+:[A-Za-z0-9._-]+@)sha256:[0-9a-f]{64}$")


def _without_image_digests(text: str) -> str:
    """The file text with only the SHA-256 digest of pinned "image:" values removed.

    Nothing else is touched: a digest-like run anywhere else (another key, a comment, an
    image line of another shape) stays and is still checked as a possible token.
    """
    return "\n".join(_PINNED_IMAGE_LINE.sub(r"\1<digest>", line) for line in text.splitlines())


def _token_like(text: str) -> list[str]:
    # Telegram bot tokens, long base64/hex runs, JWT-like tunnel tokens.
    return re.findall(r"\d{6,}:[A-Za-z0-9_-]{30,}", text) + re.findall(
        r"[A-Za-z0-9+/_=-]{40,}", text
    )


def test_no_token_like_strings() -> None:
    text = _without_image_digests(PROD_COMPOSE.read_text(encoding="utf-8"))
    assert _token_like(text) == []


_FAKE_RUN = "fake-" + "a1" * 24  # 53 token-like characters, not a digest


@pytest.mark.parametrize(
    "line",
    [
        # A token elsewhere in the file is still found.
        f"      TUNNEL_TOKEN: {_FAKE_RUN}",
        f"# {_FAKE_RUN}",
        # A digest-shaped value outside a pinned "image:" value is not excused.
        "      SOME_KEY: sha256:" + "0" * 64,
        "# image: cloudflare/cloudflared:1.0.0@sha256:" + "0" * 64,
        "    image: sha256:" + "0" * 64,
        # Only the exact digest is removed: anything after it on the line is checked.
        "    image: a/b:1.0.0@sha256:" + "0" * 64 + _FAKE_RUN,
        # Not 64 hex digits, or upper case: not a digest as Docker writes it.
        "    image: a/b:1.0.0@sha256:" + "0" * 63 + "-" + _FAKE_RUN,
        "    image: a/b:1.0.0@sha256:" + "A" * 64,
    ],
)
def test_digest_exception_is_narrow(line: str) -> None:
    assert _token_like(_without_image_digests(line)), line


def test_digest_exception_removes_a_pinned_image_digest() -> None:
    line = "    image: cloudflare/cloudflared:2026.12.0@sha256:" + "0" * 64
    assert _token_like(_without_image_digests(line)) == []
    assert _token_like(line)  # without the exception the digest would be reported


# --- the tunnel image ----------------------------------------------------------------

# Release 2026.12.0 of github.com/cloudflare/cloudflared and the digest of its multi-arch
# index on Docker Hub (linux/amd64, linux/arm64), checked 2026-12-15.
CLOUDFLARED_IMAGE = (
    "cloudflare/cloudflared:2026.12.0"
    "@sha256:cfe98613e211b393c5dd7dfd7adc4d302a16d87d7601b5f193edf343cc1e0254"
)


def test_cloudflared_image_is_the_approved_pin(services: dict[str, dict[str, Any]]) -> None:
    assert services["cloudflared"]["image"] == CLOUDFLARED_IMAGE


def test_cloudflared_image_has_a_release_tag_and_a_digest(
    services: dict[str, dict[str, Any]],
) -> None:
    image = services["cloudflared"]["image"]
    match = re.fullmatch(
        r"cloudflare/cloudflared:(?P<tag>\d{4}\.\d{1,2}\.\d+)@sha256:(?P<digest>[0-9a-f]{64})",
        image,
    )
    assert match, image
    assert "latest" not in image


def test_cloudflared_keeps_the_default_pull_policy(services: dict[str, dict[str, Any]]) -> None:
    # Default "missing": pulled once and verified against the digest. Not "never" (would
    # need a separate manual pull) and not "always" (a pull on every start).
    policy = services["cloudflared"].get("pull_policy")
    assert policy not in {"never", "always"}
    assert "pull_policy" not in services["cloudflared"]


def test_no_service_uses_a_floating_latest_tag(services: dict[str, dict[str, Any]]) -> None:
    # cloudflared is pinned by tag and digest; postgres:17-alpine is a version tag whose
    # digest is pinned later; no service may use "latest".
    for name, service in services.items():
        assert not str(service.get("image", "")).endswith(":latest"), name
        assert ":latest@" not in str(service.get("image", "")), name


def test_guest_access_is_an_api_switch_that_is_off_by_default(
    services: dict[str, dict[str, Any]],
) -> None:
    # The operator's .env decides, unset means off. Only the api serves guests,
    # and the Mini App asks it at run time: no build argument that could differ from it.
    assert _environment(services["api"])["WEB_GUEST_ENABLED"] == "${WEB_GUEST_ENABLED:-false}"
    for name in SERVICES - {"api"}:
        assert not {k for k in _environment(services[name]) if "GUEST" in k}, name
        assert "AVIASALES_SEARCH_LINKS_ENABLED" not in _environment(services[name]), name
    assert not [key for key in services["migrate"]["build"]["args"] if "GUEST" in key]


@pytest.mark.parametrize("on", [True, False])
def test_the_api_gets_the_switches_of_the_env_file(
    services: dict[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    # One .env value reaches the backend's setting and, for a search, the Mini App's build.
    switches = (
        "WEB_GUEST_ENABLED",
        "FLIGHTS_ENABLED",
        "TRAINS_ENABLED",
        "AVIASALES_SEARCH_LINKS_ENABLED",
    )
    env = _environment(services["api"])
    for key in switches:
        assert _VARIABLE.findall(env[key]) == [key]
        monkeypatch.setenv(key, str(on).lower())
    settings = Settings()
    assert (settings.web_guest_enabled, settings.flights_enabled, settings.trains_enabled) == (
        (on,) * 3
    )
    assert settings.aviasales_search_links_enabled is on
    assert settings.flight_amounts_policy == "hidden"


def test_variables_go_only_where_needed(services: dict[str, dict[str, Any]]) -> None:
    variables = {
        name: {v for value in _environment(s).values() for v in _VARIABLE.findall(value)}
        for name, s in services.items()
    }
    assert variables["cloudflared"] == {"TUNNEL_TOKEN"}
    assert variables["db"] == {"POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"}
    for name in ("db", "migrate", "api", "bot"):
        assert "TUNNEL_TOKEN" not in variables[name], name
    for name in ("db", "migrate", "bot", "cloudflared"):
        assert "SESSION_SIGNING_KEY" not in variables[name], name
        assert "OUTBOUND_SIGNING_KEY" not in variables[name], name
    assert "TELEGRAM_BOT_TOKEN" not in variables["migrate"]
    # The credentials of flights and trains reach only the api.
    providers = {
        name: {v for v in found if v.startswith(("TRAVELPAYOUTS_", "OJP_"))}
        for name, found in variables.items()
    }
    assert providers.pop("api") == {
        "TRAVELPAYOUTS_API_TOKEN",
        "TRAVELPAYOUTS_MARKET",
        "TRAVELPAYOUTS_WEB_TRS",
        "TRAVELPAYOUTS_WEB_MARKER",
        "TRAVELPAYOUTS_MINIAPP_TRS",
        "TRAVELPAYOUTS_MINIAPP_MARKER",
        "OJP_API_KEY",
        "OJP_REQUESTOR_REF",
    }
    assert not any(providers.values()), providers
    # Partner Links: the website's and the Mini App's projects, and only in the api.
    partner = {"PARTNER_LINKS_WEB_ENABLED", "PARTNER_LINKS_MINIAPP_ENABLED"}
    for name, found in variables.items():
        switches = {v for v in found if v.startswith(("PARTNER_LINKS_", "FLIGHT_"))}
        assert switches == (partner if name == "api" else set()), name


@pytest.mark.parametrize("project", ["web", "miniapp"])
def test_partner_links_are_off_until_the_env_file_turns_them_on(
    services: dict[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch, project: str
) -> None:
    env = _environment(services["api"])
    projects = ("web", "miniapp", "bot")
    # What the api gets from an .env without them, exactly as Compose passes it.
    for name in ("WEB", "MINIAPP"):
        assert env[f"PARTNER_LINKS_{name}_ENABLED"] == f"${{PARTNER_LINKS_{name}_ENABLED:-false}}"
        monkeypatch.setenv(f"PARTNER_LINKS_{name}_ENABLED", "false")
        for key in (f"TRAVELPAYOUTS_{name}_TRS", f"TRAVELPAYOUTS_{name}_MARKER"):
            assert env[key] == f"${{{key}:-}}"
            monkeypatch.setenv(key, "")
    settings = load_settings()
    assert not any(settings.partner_links_on(p) for p in projects)

    # The switch alone stops the start; with its own values only this project is on.
    upper = project.upper()
    monkeypatch.setenv(f"PARTNER_LINKS_{upper}_ENABLED", "true")
    monkeypatch.setenv("TRAVELPAYOUTS_API_TOKEN", "fake-travelpayouts-token")
    monkeypatch.setenv("DATABASE_URL", "postgresql://fake-user:fake-password@db:5432/fake")
    with pytest.raises(ConfigurationError, match=f"TRAVELPAYOUTS_{upper}_TRS"):
        load_settings()
    monkeypatch.setenv(f"TRAVELPAYOUTS_{upper}_TRS", "1001")
    with pytest.raises(ConfigurationError, match=f"TRAVELPAYOUTS_{upper}_MARKER"):
        load_settings()
    monkeypatch.setenv(f"TRAVELPAYOUTS_{upper}_MARKER", "777003")
    settings = load_settings()
    assert [p for p in projects if settings.partner_links_on(p)] == [project]


def test_backend_variables_are_settings(services: dict[str, dict[str, Any]]) -> None:
    # Every variable given to the backend image is a real setting (a misspelt name would
    # be silently ignored: extra="ignore").
    fields = {name.upper() for name in Settings.model_fields}
    for name in ("migrate", "api", "bot"):
        for key in _environment(services[name]):
            assert key in fields, (name, key)
        referenced = {
            v for value in _environment(services[name]).values() for v in _VARIABLE.findall(value)
        }
        assert referenced <= fields | NON_SETTINGS_VARIABLES, name


def test_database_credentials_are_required(services: dict[str, dict[str, Any]]) -> None:
    # Compose stops with an error instead of starting with an empty password or name.
    db = _environment(services["db"])
    for key in ("POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"):
        assert re.fullmatch(rf"\$\{{{key}:\?[^}}]+\}}", db[key]), key
    for name in ("migrate", "api", "bot"):
        assert _environment(services[name])["DATABASE_URL"] == _DATABASE_URL, name
    # Inside the project network the database host is the service name.
    assert "@db:5432/" in _DATABASE_URL


def _password_instruction() -> str:
    """The header comment's instruction for POSTGRES_PASSWORD, as one line of text.

    It runs from "DATABASE_URL is built here" in the "Required" list to the next list
    entry ("Needed by ..."); the leading "#" and indentation are removed.
    """
    lines = []
    for raw in PROD_COMPOSE.read_text(encoding="utf-8").splitlines():
        if not raw.startswith("#"):
            break
        lines.append(raw.lstrip("#").strip())
    header = " ".join(lines)
    match = re.search(r"DATABASE_URL is built here.*?(?=Needed by )", header)
    assert match, "password instruction not found in the header comment"
    return match[0]


# The characters a password may use: RFC 3986 "unreserved", the only ones a URL keeps
# unchanged in its userinfo, so PostgreSQL and the parsed DATABASE_URL see the same value.
_PASSWORD_CHARACTERS = "A-Z a-z 0-9 . _ ~ -"


def test_password_instruction_names_the_allowed_characters() -> None:
    instruction = _password_instruction()
    assert f"only of the characters {_PASSWORD_CHARACTERS} " in instruction
    assert "random hex string" in instruction
    # One value, used unchanged by PostgreSQL and by the application.
    assert "POSTGRES_PASSWORD goes to PostgreSQL" in instruction
    assert "to the application, unchanged" in instruction
    assert "Never encode or escape it" in instruction


def test_password_instruction_never_asks_for_url_encoding() -> None:
    # Encoding the value would give PostgreSQL the encoded text and the application the
    # decoded one: the login would fail.
    comments = " ".join(
        ln.lstrip("#").strip()
        for ln in PROD_COMPOSE.read_text(encoding="utf-8").splitlines()
        if ln.lstrip().startswith("#")
    )
    assert not re.search(r"(?i)(url|percent|%)[\s-]*(en)?cod", comments)
    assert not re.search(r"(?i)special characters", comments)
    assert "(@ : / # %)" not in comments


def test_allowed_password_characters_survive_the_database_url_unchanged() -> None:
    # Every character of the documented set, parsed the way the backend parses
    # DATABASE_URL (app/db/url.py: sqlalchemy make_url), comes back unchanged.
    from sqlalchemy.engine import make_url

    from app.db.url import to_sqlalchemy_url

    ranges = {"A-Z": string.ascii_uppercase, "a-z": string.ascii_lowercase, "0-9": string.digits}
    password = "".join(ranges.get(token, token) for token in _PASSWORD_CHARACTERS.split())
    assert set(password) == set(string.ascii_letters + string.digits + "._~-")
    url = _DATABASE_URL.replace("${POSTGRES_USER:?Set POSTGRES_USER}", "fake_user")
    url = url.replace("${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD}", password)
    url = url.replace("${POSTGRES_DB:?Set POSTGRES_DB}", "fake_db")
    assert make_url(url).password == password
    assert to_sqlalchemy_url(url).password == password


_COMPOSE_COMMAND = "docker compose -f docker-compose.production.yml "


def _documented_commands() -> list[list[str]]:
    """The "docker compose" commands in the file's comments (comment lines that begin
    with one), as argument lists after "-f docker-compose.production.yml"."""
    commands = []
    for raw in PROD_COMPOSE.read_text(encoding="utf-8").splitlines():
        text = raw.lstrip()
        if not text.startswith("#"):
            continue
        text = text.lstrip("#").strip()
        if text.startswith("docker compose"):
            # Always with this file: never the local docker-compose.yml by default.
            assert text.startswith(_COMPOSE_COMMAND), text
            commands.append(text.removeprefix(_COMPOSE_COMMAND).split())
    return commands


def test_no_comment_contains_a_bare_start_command() -> None:
    # Also outside the command lines: no "docker compose ... up -d" without services.
    for raw in PROD_COMPOSE.read_text(encoding="utf-8").splitlines():
        if raw.lstrip().startswith("#"):
            assert not re.search(r"docker compose\b.*\bup(\s+-d)?\s*$", raw), raw


def test_staged_start_commands_are_documented() -> None:
    commands = _documented_commands()
    assert ["build"] in commands
    assert ["up", "-d", "db", "migrate", "api"] in commands
    assert ["up", "-d", "cloudflared"] in commands  # Cloudflare Tunnel
    assert ["up", "-d", "bot"] in commands  # the production bot
    assert ["ps"] in commands
    for name in sorted(SERVICES):
        assert ["logs", "--tail=100", name] in commands, name


def test_no_documented_command_starts_every_service_at_once(
    services: dict[str, dict[str, Any]],
) -> None:
    ups = [c for c in _documented_commands() if c and c[0] in {"up", "start", "create"}]
    assert ups
    for command in ups:
        named = [arg for arg in command[1:] if not arg.startswith("-")]
        # Every start names its services, all of them real ones...
        assert named, command
        assert set(named) <= set(services), command
        # ...and never all five, nor a profile switch that could select them.
        assert set(named) != SERVICES, command
        assert not [arg for arg in command if arg.startswith("--profile")], command
    # The bot and the tunnel each have their own stage: no start command brings them up
    # together with the database and API services or with each other.
    for command in ups:
        named = set(command[2:])
        if named & {"bot", "cloudflared"}:
            assert len(named) == 1, command


# --- diagnostics of restart loops ---------------------------------


def _comment_lines() -> list[str]:
    """Every comment line of the file, without the leading "#" and indentation."""
    return [
        raw.lstrip().lstrip("#").strip()
        for raw in PROD_COMPOSE.read_text(encoding="utf-8").splitlines()
        if raw.lstrip().startswith("#")
    ]


def _comment_text() -> str:
    return " ".join(_comment_lines())


def test_diagnostic_commands_are_documented() -> None:
    commands = _documented_commands()
    assert ["ps", "-a"] in commands  # exited containers too (migrate, a crashed service)
    assert ["logs", "--timestamps", "--tail=200", "<service>"] in commands
    assert ["config", "--quiet"] in commands
    inspects = [ln for ln in _comment_lines() if ln.startswith("docker inspect")]
    assert len(inspects) == 1, inspects
    (inspect,) = inspects
    assert inspect.startswith("docker inspect --format '")
    assert inspect.endswith("' <container>")
    for field in (
        "{{.State.Status}}",
        "exit={{.State.ExitCode}}",
        "oom={{.State.OOMKilled}}",
        "restarts={{.RestartCount}}",
        "{{if .State.Health}}{{.State.Health.Status}}{{end}}",
    ):
        assert field in inspect, field


def test_logs_are_saved_to_an_owner_only_file_before_a_fix() -> None:
    saves = [ln for ln in _comment_lines() if "--no-color" in ln]
    assert saves == [
        "(umask 077; docker compose -f docker-compose.production.yml logs --timestamps "
        "--no-color <service> > <service>-crash.log)"
    ]
    text = _comment_text()
    assert "save the logs BEFORE changing .env" in text
    assert "may recreate the container, and the logs of the old container are lost" in text
    assert "a file only the owner can read" in text


def test_no_diagnostic_instruction_prints_secrets() -> None:
    # A full "docker inspect" prints the container's environment and "docker compose
    # config" prints the configuration with the secrets interpolated from .env.
    for line in _comment_lines():
        assert not re.search(r"docker inspect(?! --format ')", line), line
        assert ".Config.Env" not in line, line
        assert "{{json" not in line, line
        if re.search(r"docker compose\b.*\bconfig\b", line):
            assert re.search(r"\bconfig --quiet\b", line), line
        if line.startswith(("docker ", "(")):  # a command line, not prose
            assert not re.search(r"\b(printenv|exec|run)\b|\benv\b|\.env\b", line), line
    for command in _documented_commands():
        if "config" in command:
            assert command == ["config", "--quiet"], command
    text = _comment_text()
    assert "these commands print no secret" in text
    assert "Always pass --format to inspect" in text
    assert "contains the container's environment variables, secrets included" in text
    assert "Always pass --quiet to config" in text
    assert "contains the secrets interpolated from .env" in text


def test_exit_codes_of_the_bot_match_the_code() -> None:
    from app.bot import __main__ as bot_main

    text = _comment_text()
    assert bot_main.EXIT_CONFIG == 2
    assert "bot 2 = configuration error" in text
    assert bot_main.EXIT_FAILURE == 1
    assert "bot 1 = runtime error" in text
    assert "137 = killed (SIGKILL): check oom= above" in text


def test_api_auth_keys_are_not_described_as_start_requirements() -> None:
    text = _comment_text()
    # The earlier wording said every listed service fails to start.
    assert "the service fails to start without them" not in text
    assert not re.search(r"(?i)\bthe api (fails to|does not|cannot|will not) start", text)
    assert "the bot does not start without it (exit code 2)" in text
    assert "the api still starts and stays healthy" in text
    assert "Telegram Mini App authentication is unavailable" in text
    assert "the api logs a WARNING" in text
    assert "MINIAPP_URL (api, bot; the tunnel's https address): both start without it" in text
    assert "look for its WARNING in the logs and check that the auth endpoint" in text


def test_the_api_runs_without_auth_keys_as_documented() -> None:
    # The behaviour the comment describes: in production, missing auth keys only disable
    # Mini App authentication (the endpoint answers 503); a weak key stops the start.
    from app.core.config import ConfigurationError, load_settings
    from app.modules.auth.router import miniapp_auth_from_settings
    from tests.fakes import FAKE_SECRETS

    without_key = load_settings(
        _env_file=None,
        app_env="production",
        telegram_bot_token=FAKE_SECRETS["telegram_bot_token"],
    )
    assert miniapp_auth_from_settings(without_key) is None
    without_token = load_settings(
        _env_file=None,
        app_env="production",
        session_signing_key=FAKE_SECRETS["session_signing_key"],
    )
    assert miniapp_auth_from_settings(without_token) is None
    with pytest.raises(ConfigurationError, match="SESSION_SIGNING_KEY"):
        load_settings(_env_file=None, app_env="production", session_signing_key="fake-short")
    assert "shorter than 32 characters stops the api in production" in _comment_text()


def test_optional_settings_fall_back_to_the_backend_defaults(
    services: dict[str, dict[str, Any]],
) -> None:
    # "${VAR:-}" gives an empty value when unset; the backend treats it as not set
    # (env_ignore_empty) and uses its default.
    assert Settings.model_config.get("env_ignore_empty") is True
    for name in ("api", "bot"):
        env = _environment(services[name])
        for key in ("TELEGRAM_BOT_TOKEN", "MINIAPP_URL", "SESSION_TTL", "LOG_LEVEL"):
            assert env[key] == f"${{{key}:-}}", (name, key)


def test_production_mode_with_empty_optional_values_is_valid(
    services: dict[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The api environment as Compose would give it with only the database credentials
    # set: every "${VAR:-}" becomes empty. Settings must accept it (defaults apply).
    for key, value in _environment(services["api"]).items():
        if key == "DATABASE_URL":
            value = "postgresql://fake-user:fake-password@db:5432/fake_db"
        elif _ONLY_A_VARIABLE.fullmatch(value):
            value = ""
        elif value.endswith(":-false}"):
            value = "false"
        monkeypatch.setenv(key, value)
    settings = Settings()
    assert settings.flight_amounts_policy == "hidden"
    assert settings.flight_observations_enabled is False
    assert settings.is_production
    assert settings.flights_enabled is False
    assert settings.trains_enabled is False
    assert settings.web_guest_enabled is False
    assert settings.rate_limit_guest_per_minute == 120
    assert settings.rate_limit_guest_search_per_minute == 30
    assert settings.telegram_bot_token is None
    assert settings.rate_limit_trusted_proxies == TRUSTED_PROXY
    assert settings.forwarded_allow_ips == TRUSTED_PROXY


def test_the_build_context_rules_still_apply() -> None:
    # Same context and Dockerfile as the local stack: the root .dockerignore allowlist
    # (checked in test_docker_build.py) keeps .env, .git and tests out of the image.
    assert (REPO / ".dockerignore").is_file()
    assert not (REPO / "backend" / "Dockerfile.dockerignore").exists()
