"""Centralised application configuration.

Settings are read from environment variables and from the project-level ``.env`` file
(never committed). Secrets are typed as ``SecretStr`` so they are masked in ``repr``
and never echoed in error messages.

Validation is split in two levels so that unfinished features never block startup,
while real integrations can never run without their secrets:

1. ``Settings`` itself validates types and, when a signing key is set in production,
   its minimum length. The current backend skeleton needs no secrets at all.
2. Each feature calls ``settings.require(Feature.X)`` when it is initialised
   (e.g. the bot on start, the Travelpayouts client on creation). Missing or weak
   values raise ``ConfigurationError`` naming the variables, never their values.
"""

from __future__ import annotations

import ipaddress
import re
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Final, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/app/core/config.py -> project root is three levels above "core".
PROJECT_ROOT = Path(__file__).resolve().parents[3]
ENV_FILE = PROJECT_ROOT / ".env"

MIN_SIGNING_KEY_LENGTH = 32

# Trusted proxies (FORWARDED_ALLOW_IPS, RATE_LIMIT_TRUSTED_PROXIES). The widest network
# accepted per address family: an IPv4 /24 (256 addresses) or an IPv6 /64 (one standard IPv6
# subnet). The proxy to trust is one container in one small network of this project
# (cloudflared in "edge"): its own address, or at most that network. Anything wider reaches
# past it into other networks; Docker's default address pools hand out whole /16 and /20
# blocks, and 10/8, 172.16/12 and 192.168/16 span every private network of the host.
MAX_PROXY_PREFIX: Final[dict[int, int]] = {4: 24, 6: 64}

# One https origin for CSP: lower-case host name (labels of letters, digits and hyphens),
# optional port; no wildcard, path, query or credentials.
_HTTPS_ORIGIN = re.compile(
    r"https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(?::(?P<port>[0-9]{1,5}))?"
)


_REQUESTOR_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,58}_(?:test|int|prod)")

# Form of a Travelpayouts market code. Which code is accepted is decided in the flights
# module (ACCEPTED_MARKETS: only "ch"), not here.
_MARKET = re.compile(r"[a-z]{2}")

# FLIGHT_AMOUNTS_POLICY: the only two values. "hidden" is the default and
# the meaning of every other value; "t1t2-v1" is the one value that keeps flight amounts.
FlightAmountsPolicy = Literal["hidden", "t1t2-v1"]
FLIGHT_AMOUNTS_HIDDEN: Final = "hidden"
FLIGHT_AMOUNTS_T1T2_V1: Final = "t1t2-v1"


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class Feature(StrEnum):
    """Features that need secrets. Each one is checked only when it is enabled."""

    TELEGRAM_BOT = "telegram_bot"
    TELEGRAM_WEBHOOK = "telegram_webhook"
    MINIAPP_AUTH = "miniapp_auth"
    FLIGHTS = "flights"
    OUTBOUND_LINKS = "outbound_links"
    # The shared signed redirect GET /out. Independent of Travelpayouts: it
    # needs only its signing key, never TRAVELPAYOUTS_* or an aviation marker.
    OUTBOUND_REDIRECT = "outbound_redirect"
    # Station and connection search through OJP 2.0.
    TRAINS = "trains"
    DATABASE = "database"


FEATURE_REQUIREMENTS: dict[Feature, tuple[str, ...]] = {
    Feature.TELEGRAM_BOT: ("telegram_bot_token",),
    Feature.TELEGRAM_WEBHOOK: ("telegram_bot_token", "telegram_webhook_secret"),
    Feature.MINIAPP_AUTH: ("telegram_bot_token", "session_signing_key"),
    Feature.FLIGHTS: ("travelpayouts_api_token",),
    Feature.OUTBOUND_LINKS: ("travelpayouts_marker", "outbound_signing_key"),
    Feature.OUTBOUND_REDIRECT: ("outbound_signing_key",),
    Feature.TRAINS: ("ojp_api_key", "ojp_requestor_ref"),
    Feature.DATABASE: ("database_url",),
}

SIGNING_KEYS: frozenset[str] = frozenset({"session_signing_key", "outbound_signing_key"})


class ConfigurationError(RuntimeError):
    """Raised when settings are invalid. The message names variables, never values."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        env_ignore_empty=True,  # "TOKEN=" in .env means "not set", not an empty secret
        extra="ignore",  # .env also holds variables for other services (e.g. POSTGRES_*)
        case_sensitive=False,
    )

    # --- Application ---
    app_env: Environment = Environment.DEVELOPMENT
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    default_language: Literal["fr", "de", "it", "en", "ru"] = "en"
    default_currency: Literal["CHF"] = "CHF"

    # --- Telegram ---
    telegram_bot_token: SecretStr | None = None
    telegram_webhook_secret: SecretStr | None = None
    # Public HTTPS address of the Mini App (not a secret). Unset -> the bot shows
    # no Mini App button. Telegram accepts only https:// Web App URLs.
    miniapp_url: str | None = None

    # --- Places catalog ---
    # Absolute path of places.json. Unset -> the repository's data/places/places.json
    # (local runs). The Docker image sets it to the copy baked into the image.
    places_catalog_path: Path | None = None

    # --- Mini App static build ---
    # Absolute path of the built Mini App (miniapp/dist). Unset -> the backend serves no
    # frontend (API and health only). The Docker image sets it to its own copy.
    miniapp_dist_path: Path | None = None

    # --- Security headers ---
    # CSP starts in report-only mode; "enforce" only by an explicit decision.
    csp_mode: Literal["report-only", "enforce"] = "report-only"
    # Who may embed the Mini App in a frame (CSP frame-ancestors): space-separated https
    # origins (no wildcards, no paths) or 'none'. Telegram Web runs Mini Apps in a frame on
    # web.telegram.org; the mobile and desktop apps use a top-level webview.
    csp_frame_ancestors: str = "https://web.telegram.org"
    # Strict-Transport-Security max-age in seconds; 0 = off (default). Only for a stable
    # HTTPS domain, never for a temporary tunnel; sent only on https requests.
    hsts_max_age: int = Field(default=0, ge=0, le=63_072_000)

    # --- Rate limiting ---
    # In-memory, ONE process only: with several workers/instances each counts separately.
    rate_limit_enabled: bool = True
    # Requests per minute (token bucket: this many at once, then one per 60/N seconds).
    rate_limit_api_per_minute: int = Field(default=120, ge=1, le=100_000)  # per users.id
    rate_limit_auth_ip_per_minute: int = Field(default=30, ge=1, le=100_000)  # per client IP
    rate_limit_auth_user_per_minute: int = Field(default=10, ge=1, le=100_000)  # per Telegram ID
    rate_limit_out_ip_per_minute: int = Field(default=60, ge=1, le=100_000)  # GET /out, per IP
    # Bound on the keys each limiter keeps in memory (least recently used are evicted).
    rate_limit_max_keys: int = Field(default=10_000, ge=100, le=1_000_000)
    # Proxies whose X-Forwarded-For is trusted for the client IP: IPs or CIDRs separated
    # by spaces or commas. Empty (default): the header is ignored, the peer address counts.
    rate_limit_trusted_proxies: str = ""
    # The same variable uvicorn reads for --proxy-headers (it rewrites the client address
    # and the scheme only for these peers). Read here only to be checked: comma-separated
    # IPs or CIDRs, never "*" or a wide network, and the same proxies as
    # RATE_LIMIT_TRUSTED_PROXIES (loopback aside). Either way no external proxy is
    # trusted by default: when the variable is absent, uvicorn trusts its own default,
    # 127.0.0.1 and ::1 (processes inside the container only); when it is set to an empty
    # string, uvicorn trusts no address at all.
    forwarded_allow_ips: str = ""
    # uvicorn's command line also takes --forwarded-allow-ips from UVICORN_FORWARDED_ALLOW_IPS
    # (its auto_envvar_prefix "UVICORN"), and that value goes to uvicorn instead of
    # FORWARDED_ALLOW_IPS, past the checks above ("*" would trust every peer). Read here
    # only to refuse it: any non-empty value stops the start. Empty is the same as unset
    # (the command line ignores an empty variable).
    uvicorn_forwarded_allow_ips: str = ""

    # --- Travelpayouts ---
    travelpayouts_api_token: SecretStr | None = None
    travelpayouts_marker: str | None = None
    # Data API market (not a secret). Here only its form is checked (two lower-case letters,
    # unchanged); FlightsService.from_settings also requires the project's market "ch"
    # (flights/markets.py ACCEPTED_MARKETS). Unset or any other value: no flights service is
    # built.
    travelpayouts_market: str | None = None
    # Flight estimates switch. Off by default: a missing or empty
    # FLIGHTS_ENABLED means false. While off, no FlightsService (Travelpayouts client) is
    # built and POST /api/v1/flights/estimates answers 503 service_unavailable
    # (retryable: false). On: TRAVELPAYOUTS_API_TOKEN and TRAVELPAYOUTS_MARKET are still
    # required (else the same 503). Not a decision to show prices to users.
    flights_enabled: bool = False
    # Flight amounts policy (not a secret), independent of FLIGHTS_ENABLED: whether
    # FlightsService.estimate keeps the amounts of the estimates.
    flight_amounts_policy: FlightAmountsPolicy = FLIGHT_AMOUNTS_HIDDEN

    # --- Train search ---
    # Off by default: a missing or empty TRAINS_ENABLED means false. While off, no
    # TrainsService (OJP client, request budget) is built and every /api/v1/trains/*
    # endpoint answers 503 service_unavailable (retryable: false). On: unchanged behaviour,
    # with OJP_* settings and a database still required.
    trains_enabled: bool = False

    # --- OJP 2.0, opentransportdata.swiss ---
    # API key from the API Manager (one key per API); sent only as "Authorization: Bearer".
    ojp_api_key: SecretStr | None = None
    # siri:RequestorRef of every request (not a secret). The operator asks for a suffix
    # "_test", "_int" or "_prod".
    ojp_requestor_ref: str | None = None

    # --- Signing keys ---
    session_signing_key: SecretStr | None = None
    outbound_signing_key: SecretStr | None = None

    # --- Session / initData windows (seconds) ---
    session_ttl: int = Field(default=43_200, gt=0)
    initdata_max_age: int = Field(default=3_600, gt=0)

    # --- Database (may contain a password, hence SecretStr) ---
    database_url: SecretStr | None = None
    # Seconds to establish a PostgreSQL connection / to wait for the /ready probe.
    # libpq treats connect_timeout values below 2 as 2, so 2 is the honest minimum.
    db_connect_timeout: int = Field(default=5, ge=2, le=60)
    ready_check_timeout: float = Field(default=2.0, gt=0, le=30)

    @property
    def is_production(self) -> bool:
        return self.app_env is Environment.PRODUCTION

    @field_validator("miniapp_url")
    @classmethod
    def _validate_miniapp_url(cls, value: str | None) -> str | None:
        # Messages never echo the value.
        if value is None:
            return None
        value = value.strip()
        try:
            parts = urlsplit(value)
            parts.port  # noqa: B018 - raises ValueError for an invalid port
        except ValueError:
            raise ValueError("must be a valid https:// URL") from None
        if parts.scheme != "https" or not parts.hostname:
            raise ValueError("must be an https:// URL with a host")
        if parts.username or parts.password:
            raise ValueError("must not contain credentials")
        if parts.query or parts.fragment:
            raise ValueError("must not contain a query string or fragment")
        return value

    @field_validator("ojp_requestor_ref")
    @classmethod
    def _validate_ojp_requestor_ref(cls, value: str | None) -> str | None:
        # Messages never echo the value.
        if value is None:
            return None
        value = value.strip()
        if not _REQUESTOR_REF.fullmatch(value):
            raise ValueError(
                "must be letters, digits, '.', '-' or '_' ending in _test, _int or _prod"
            )
        return value

    @field_validator("flight_amounts_policy", mode="before")
    @classmethod
    def _validate_flight_amounts_policy(cls, value: object) -> str:
        # Fails closed: never an error (the app starts), never a guess from a near value.
        if isinstance(value, str) and value == FLIGHT_AMOUNTS_T1T2_V1:
            return FLIGHT_AMOUNTS_T1T2_V1
        return FLIGHT_AMOUNTS_HIDDEN

    @field_validator("travelpayouts_market")
    @classmethod
    def _validate_travelpayouts_market(cls, value: str | None) -> str | None:
        # Messages never echo the value. Kept exactly as given: never trimmed, lower-cased
        # or replaced, so the market sent is the one configured.
        if value is None:
            return None
        if not _MARKET.fullmatch(value):
            raise ValueError("must be two lower-case latin letters")
        return value

    @field_validator("csp_frame_ancestors")
    @classmethod
    def _validate_frame_ancestors(cls, value: str) -> str:
        # Messages never echo the value.
        sources = value.replace(",", " ").split()
        if not sources or sources == ["'none'"]:
            return "'none'"
        for source in sources:
            match = _HTTPS_ORIGIN.fullmatch(source)
            port = match["port"] if match else None
            if match is None or (port is not None and not 0 < int(port) <= 65535):
                raise ValueError(
                    "must be 'none' or lower-case https origins (no wildcard, path or"
                    " query), separated by spaces"
                )
        return " ".join(dict.fromkeys(sources))

    @field_validator("rate_limit_trusted_proxies")
    @classmethod
    def _validate_trusted_proxies(cls, value: str) -> str:
        # Messages never echo the value.
        items = value.replace(",", " ").split()
        for item in items:
            _proxy_network(item)
        return " ".join(items)

    @field_validator("forwarded_allow_ips")
    @classmethod
    def _validate_forwarded_allow_ips(cls, value: str) -> str:
        # Exactly the form uvicorn understands: items separated by commas, spaces around
        # them allowed. uvicorn keeps anything else as a literal that matches no peer, so
        # a typo would silently trust nothing, and "*" would trust every peer.
        if not value.strip():
            return ""
        items = [item.strip() for item in value.split(",")]
        for item in items:
            if not item or any(char.isspace() for char in item):
                raise ValueError("must be IP addresses or CIDR networks separated by commas")
            _proxy_network(item)
        return ",".join(items)

    @field_validator("uvicorn_forwarded_allow_ips")
    @classmethod
    def _refuse_uvicorn_forwarded_allow_ips(cls, value: str) -> str:
        # Never echo the value; whitespace only is refused too (uvicorn would get it).
        if value != "":
            raise ValueError(
                "must not be set: trusted proxies go in FORWARDED_ALLOW_IPS and"
                " RATE_LIMIT_TRUSTED_PROXIES, where they are checked"
            )
        return value

    @model_validator(mode="after")
    def _validate_proxy_lists_match(self) -> Settings:
        # uvicorn (client address and scheme) and the rate limits (client_ip) must trust
        # the same proxies, or the two would disagree about who the client is. Loopback
        # is left aside: it is uvicorn's own default and never an external proxy.
        if _external_proxies(self.forwarded_allow_ips) != _external_proxies(
            self.rate_limit_trusted_proxies
        ):
            raise ValueError(
                "FORWARDED_ALLOW_IPS and RATE_LIMIT_TRUSTED_PROXIES must list the same"
                " proxies (loopback aside)"
            )
        return self

    @field_validator("places_catalog_path", "miniapp_dist_path")
    @classmethod
    def _validate_places_catalog_path(cls, value: Path | None) -> Path | None:
        # Absolute only: a relative path would depend on the working directory.
        if value is not None and not value.is_absolute():
            raise ValueError("must be an absolute path")
        return value

    @model_validator(mode="after")
    def _validate_signing_keys_in_production(self) -> Settings:
        # A weak key that is set is never acceptable in production, even before its
        # feature is enabled. Absent keys are checked by require().
        if self.is_production:
            configured = [n for n in sorted(SIGNING_KEYS) if _is_set(self._value(n))]
            weak = [n for n in configured if _is_weak(self._value(n))]
            if weak:
                raise ValueError(_weak_keys_message(weak))
        return self

    def require(self, feature: Feature) -> None:
        """Fail fast if ``feature`` cannot run with the current settings."""
        names = FEATURE_REQUIREMENTS[feature]
        missing = [n for n in names if not _is_set(self._value(n))]
        if missing:
            raise ConfigurationError(
                f"Feature '{feature}' requires: " + ", ".join(n.upper() for n in missing)
            )
        weak = [n for n in names if n in SIGNING_KEYS and _is_weak(self._value(n))]
        if weak:
            raise ConfigurationError(f"Feature '{feature}': " + _weak_keys_message(weak))

    def secret_values(self) -> list[str]:
        """Plain values worth masking in logs (secrets, DB password, marker)."""
        values: list[str] = []
        for name, field_value in self:
            if isinstance(field_value, SecretStr):
                values.append(field_value.get_secret_value())
            elif name == "travelpayouts_marker" and field_value:
                values.append(str(field_value))
        if self.database_url is not None:
            password = _url_password(self.database_url.get_secret_value())
            if password:
                values.append(password)
        return [v for v in values if v]

    def _value(self, name: str) -> SecretStr | str | None:
        value: SecretStr | str | None = getattr(self, name)
        return value


def _plain(value: SecretStr | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    return value


def _is_set(value: SecretStr | str | None) -> bool:
    return bool(_plain(value).strip())


def _is_weak(value: SecretStr | str | None) -> bool:
    return len(_plain(value)) < MIN_SIGNING_KEY_LENGTH


def _weak_keys_message(names: list[str]) -> str:
    return f"signing keys must be at least {MIN_SIGNING_KEY_LENGTH} characters: " + ", ".join(
        n.upper() for n in names
    )


def _proxy_network(item: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    """One trusted proxy: an IP address or a narrow CIDR network. Messages never echo it.

    Parsed strictly (no host bits), as uvicorn parses FORWARDED_ALLOW_IPS: "10.0.0.5/24"
    would be a literal to uvicorn, matching nothing, but a network to a lenient parser.
    """
    try:
        network = ipaddress.ip_network(item, strict=True)
    except ValueError:
        raise ValueError("must be IP addresses or CIDR networks without host bits") from None
    if network.network_address.is_unspecified:
        raise ValueError("must not include an unspecified address (0.0.0.0, ::)")
    if network.prefixlen < MAX_PROXY_PREFIX[network.version]:
        raise ValueError(
            "networks must be no wider than /"
            f"{MAX_PROXY_PREFIX[4]} (IPv4) or /{MAX_PROXY_PREFIX[6]} (IPv6)"
        )
    return network


def _external_proxies(value: str) -> frozenset[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """The non-loopback networks of an already validated proxy list."""
    networks = (_proxy_network(item) for item in value.replace(",", " ").split())
    return frozenset(network for network in networks if not network.is_loopback)


def _url_password(url: str) -> str | None:
    try:
        return urlsplit(url).password
    except ValueError:
        return None


def load_settings(**overrides: object) -> Settings:
    """Build settings, converting validation errors into a value-free message."""
    try:
        return Settings(**overrides)  # type: ignore[arg-type]
    except ValidationError as exc:
        problems = []
        for error in exc.errors(include_url=False, include_input=False, include_context=False):
            location = ".".join(str(part) for part in error["loc"]).upper() or "SETTINGS"
            problems.append(f"{location}: {error['msg']}")
        # "from None" drops the original exception, whose repr could include input values.
        raise ConfigurationError("Invalid configuration. " + "; ".join(problems)) from None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
