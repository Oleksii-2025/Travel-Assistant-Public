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
from itertools import combinations
from pathlib import Path
from typing import Final, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/app/core/config.py -> project root is three levels above "core".
PROJECT_ROOT = Path(__file__).resolve().parents[3]
ENV_FILE = PROJECT_ROOT / ".env"

MIN_SIGNING_KEY_LENGTH = 32

# Trusted proxies (FORWARDED_ALLOW_IPS, RATE_LIMIT_TRUSTED_PROXIES). The widest
# network accepted per address family: an IPv4 /24 (256 addresses) or an IPv6 /64 (one
# standard IPv6 subnet). The proxy to trust is one container in one small network of this
# project (cloudflared in "edge"): its own address, or at most that
# network. Anything wider reaches past it into other networks; Docker's default address
# pools hand out whole /16 and /20 blocks, and 10/8, 172.16/12 and 192.168/16 span every
# private network of the host. The address and subnet are set in docker-compose.production.yml.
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
# TRAVELPAYOUTS_TRS and TRAVELPAYOUTS_MARKER as written: decimal
# digits, no sign, no leading zero, no spaces — so the number sent is exactly the one
# configured ("0123" is refused, never 123) — and at most a PostgreSQL ``bigint``
# (``PARTNER_ID_MAX``; the budget stores the marker as one, and the same project bound is
# kept for ``trs``). The length is checked before ``int()``: Python refuses to convert more
# than 4300 digits with a ValueError, which must never replace a configuration error.
_POSITIVE_DECIMAL = re.compile(r"[1-9][0-9]*")
PARTNER_ID_MAX: Final = 2**63 - 1
_PARTNER_ID_DIGITS: Final = len(str(PARTNER_ID_MAX))


def positive_decimal(value: object, maximum: int = PARTNER_ID_MAX) -> int | None:
    """The number written as ``value`` — text of ASCII digits without a sign, spaces or
    leading zero, at most ``maximum`` — else ``None`` (never a corrected value: "0123" is
    ``None``; never an exception)."""
    if (
        isinstance(value, str)
        and value.isascii()
        and len(value) <= _PARTNER_ID_DIGITS
        and _POSITIVE_DECIMAL.fullmatch(value)
    ):
        number = int(value)
        return number if number <= maximum else None
    return None


def is_printable_token(token: str) -> bool:
    """Visible ASCII only (33..126): no space, control character (CR, LF) or non-ASCII, so
    the token can never break or inject an HTTP header."""
    return bool(token) and all(33 <= ord(char) <= 126 for char in token)


# FLIGHT_AMOUNTS_POLICY: the only two values. "hidden" is the default and
# the meaning of every other value; "t1t2-v1" is the one value that keeps flight amounts.
FlightAmountsPolicy = Literal["hidden", "t1t2-v1"]
FLIGHT_AMOUNTS_HIDDEN: Final = "hidden"
FLIGHT_AMOUNTS_T1T2_V1: Final = "t1t2-v1"

# Partner Links projects: one Travelpayouts project per traffic source, each
# with its own switch, ``trs`` and marker: PARTNER_LINKS_<P>_ENABLED,
# TRAVELPAYOUTS_<P>_TRS, TRAVELPAYOUTS_<P>_MARKER. No project falls back on another's
# values or on TRAVELPAYOUTS_MARKER (the Data API / ``/out`` marker). The flights module
# maps its ``TrafficSource`` onto these names.
# "web" is the public website.
PARTNER_LINKS_PROJECTS: Final[tuple[str, ...]] = ("bot", "miniapp", "web")


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class Feature(StrEnum):
    """Features that need secrets. Each one is checked only when it is enabled."""

    TELEGRAM_BOT = "telegram_bot"
    TELEGRAM_WEBHOOK = "telegram_webhook"
    MINIAPP_AUTH = "miniapp_auth"
    WEB_GUEST = "web_guest"  # guest sessions of the website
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
    Feature.WEB_GUEST: ("session_signing_key",),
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
    # Website guests, per client network (IPv4 address, IPv6 /64): a guest
    # session costs nothing to get, so the limits do not count sessions. All requests, and
    # within them the searches that may reach an external provider.
    rate_limit_guest_per_minute: int = Field(default=120, ge=1, le=100_000)
    rate_limit_guest_search_per_minute: int = Field(default=30, ge=1, le=100_000)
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
    # Former single Partner Links project id. No longer
    # read by anything — each project has TRAVELPAYOUTS_<P>_TRS. Kept as written; while a
    # Partner Links project is on, a value here stops the start (never used as a fallback).
    travelpayouts_trs: str | None = None
    # Data API market (not a secret). No default and no automatic choice: the
    # operator sets exactly one value. Here only its form is checked (two lower-case letters,
    # unchanged); FlightsService.from_settings also requires the project's market "ch"
    # (flights/markets.py ACCEPTED_MARKETS). Unset or any other value: no
    # flights service is built.
    travelpayouts_market: str | None = None
    # Flight estimates switch. Off by default: a missing or empty
    # FLIGHTS_ENABLED means false. While off, no FlightsService (Travelpayouts client) is
    # built and POST /api/v1/flights/estimates answers 503 service_unavailable
    # (retryable: false). On: TRAVELPAYOUTS_API_TOKEN and TRAVELPAYOUTS_MARKET are still
    # required (else the same 503). Not a decision to show prices to users.
    flights_enabled: bool = False
    # Flight amounts policy (not a secret), independent of FLIGHTS_ENABLED:
    # whether FlightsService.estimate keeps the amounts of the estimates. Only the exact
    # value "t1t2-v1" keeps them, and then only for T1/T2 observations
    # (flights/freshness.py: found_at at most 72 h old on the backend's clock; preliminary
    # thresholds); anything else (unset, empty, "true", another case or spacing, an
    # unknown value) means "hidden": every amount is None, the API sends "amount": null.
    flight_amounts_policy: FlightAmountsPolicy = FLIGHT_AMOUNTS_HIDDEN
    # Flight observations from Travelpayouts GraphQL (not a secret), separate
    # from FLIGHTS_ENABLED and the estimates. Off by default: a missing or empty value
    # means false; while off no GraphQL client is built and POST
    # /api/v1/flights/observations answers 503 (retryable: false). On, it still needs
    # TRAVELPAYOUTS_API_TOKEN, TRAVELPAYOUTS_MARKET and its own request budget
    # (migration 0006 applied to the database in use): without them the same 503.
    # FLIGHT_AMOUNTS_POLICY applies to its amounts as well. Not an approval to show prices to users.
    flight_observations_enabled: bool = False
    # Plain Aviasales search link of the website (not a secret): POST
    # /api/v1/flights/search-link gives a guest a signed /out link to the documented search
    # page of www.aviasales.com. Off by default; also needs FLIGHTS_ENABLED,
    # OUTBOUND_SIGNING_KEY and MINIAPP_URL (else 503). While PARTNER_LINKS_WEB_ENABLED
    # (below) is off it is the plain search page: no Links API, no marker, no commission.
    # With it on a verified partner link is given when one can be had, otherwise the plain
    # search page; a partner link is never guaranteed.
    aviasales_search_links_enabled: bool = False
    # Former single Partner Links switch, replaced by
    # one switch per project (below). Kept only to refuse it: a true value stops the start
    # (ConfigurationError) — never mapped onto a project and never a silent switch-off.
    partner_links_enabled: bool = False
    # Partner Links per project (none of these is a secret). Off by default: a
    # missing or empty switch means false; while a project is off nothing of it is checked
    # or built. A project that is on needs TRAVELPAYOUTS_API_TOKEN, its own TRS and marker
    # (plain positive decimal numbers, at most a bigint, kept exactly as written: "0123" is
    # refused, never 123) and DATABASE_URL; anything missing or invalid stops the start,
    # naming variables only. The TRS of all projects that are on must differ (one project per
    # traffic source). They may have one marker: it is the id of the Travelpayouts account,
    # and projects with one marker then share its request budget and pause, as the Links API
    # counts per marker. A switch alone sends no request and shows no link: the hosts of
    # partner links must also be approved in the code.
    partner_links_bot_enabled: bool = False
    partner_links_miniapp_enabled: bool = False
    partner_links_web_enabled: bool = False
    travelpayouts_bot_trs: str | None = None
    travelpayouts_bot_marker: str | None = None
    travelpayouts_miniapp_trs: str | None = None
    travelpayouts_miniapp_marker: str | None = None
    travelpayouts_web_trs: str | None = None
    travelpayouts_web_marker: str | None = None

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

    # --- Website without Telegram ---
    # Guest sessions for an ordinary browser: POST /api/v1/auth/guest. Off by default (a
    # missing or empty value means false): the endpoint answers 403 guest_access_disabled,
    # guest tokens are refused and the site asks to open the app in Telegram. On: needs
    # SESSION_SIGNING_KEY (else 503), no bot token and no user record.
    web_guest_enabled: bool = False

    # --- Session / initData windows (seconds) ---
    session_ttl: int = Field(default=43_200, gt=0)
    # Project decision: one hour; future auth_date allowed up to 60 s.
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

    @field_validator(
        "travelpayouts_trs",
        "travelpayouts_bot_trs",
        "travelpayouts_bot_marker",
        "travelpayouts_miniapp_trs",
        "travelpayouts_miniapp_marker",
        "travelpayouts_web_trs",
        "travelpayouts_web_marker",
        mode="before",
    )
    @classmethod
    def _keep_travelpayouts_trs_as_written(cls, value: object) -> object:
        # Never an error here and never a changed value: text is kept as written (empty
        # means "not set", as for every other setting). A value given in code that is not
        # text becomes its text (4242 -> "4242"; 0, -1, True, 12.0 stay invalid). The form
        # is checked only while the project is on (_validate_partner_links).
        if value is None or isinstance(value, str):
            return None if value == "" else value
        return str(value)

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
    def _validate_partner_links(self) -> Settings:
        # Every project that is on must have
        # everything it needs, set and valid, or the start stops with a ConfigurationError
        # naming the variables (never the values) — never a silent switch-off and never a
        # value borrowed from the other project. A project that is off is not checked, so
        # its optional values can never stop the application.
        errors = self.partner_links_errors()
        if errors:
            raise ValueError("; ".join(errors))
        return self

    def partner_links_on(self, project: str) -> bool:
        """Whether the Partner Links switch of ``project`` ("bot", "miniapp" or "web") is on."""
        return getattr(self, f"partner_links_{_partner_project(project)}_enabled") is True

    def partner_links_trs_number(self, project: str) -> int | None:
        """TRAVELPAYOUTS_<P>_TRS as a number by the strict rule, else ``None``."""
        return positive_decimal(getattr(self, f"travelpayouts_{_partner_project(project)}_trs"))

    def partner_links_marker_number(self, project: str) -> int | None:
        """TRAVELPAYOUTS_<P>_MARKER as a number by the strict rule, else ``None``."""
        return positive_decimal(getattr(self, f"travelpayouts_{_partner_project(project)}_marker"))

    def partner_links_project_problems(self, project: str) -> list[str]:
        """Names of the settings ``project`` needs that are missing or invalid (never
        values). Says nothing about whether the project is on."""
        upper = _partner_project(project).upper()
        token = self.travelpayouts_api_token
        checks = (
            (
                "TRAVELPAYOUTS_API_TOKEN",
                token is not None and is_printable_token(token.get_secret_value()),
            ),
            (f"TRAVELPAYOUTS_{upper}_TRS", self.partner_links_trs_number(project) is not None),
            (
                f"TRAVELPAYOUTS_{upper}_MARKER",
                self.partner_links_marker_number(project) is not None,
            ),
            ("DATABASE_URL", _is_set(self.database_url)),
        )
        return [name for name, valid in checks if not valid]

    def partner_links_errors(self) -> list[str]:
        """Why this Partner Links configuration may not start (names only, never values);
        empty when it may."""
        errors: list[str] = []
        if self.partner_links_enabled:
            errors.append(
                "PARTNER_LINKS_ENABLED is no longer read: set "
                "PARTNER_LINKS_BOT_ENABLED, PARTNER_LINKS_MINIAPP_ENABLED and/or "
                "PARTNER_LINKS_WEB_ENABLED instead"
            )
        on = [project for project in PARTNER_LINKS_PROJECTS if self.partner_links_on(project)]
        for project in on:
            problems = self.partner_links_project_problems(project)
            if problems:
                upper = project.upper()
                errors.append(
                    f"PARTNER_LINKS_{upper}_ENABLED is on, but these are missing or invalid: "
                    + ", ".join(problems)
                    + f" (TRAVELPAYOUTS_{upper}_TRS and TRAVELPAYOUTS_{upper}_MARKER: a "
                    "positive whole number written without a sign, spaces or leading zero)"
                )
        if on and _is_set(self.travelpayouts_trs):
            errors.append(
                "TRAVELPAYOUTS_TRS is no longer read: each Partner Links project "
                "has its own TRAVELPAYOUTS_<P>_TRS; remove TRAVELPAYOUTS_TRS"
            )
        for first, second in combinations(on, 2) if not errors else ():
            # One marker for both is fine: they share its budget (links_budget, per marker).
            if self.partner_links_trs_number(first) == self.partner_links_trs_number(second):
                one, two = first.upper(), second.upper()
                errors.append(
                    f"PARTNER_LINKS_{one}_ENABLED and PARTNER_LINKS_{two}_ENABLED are on, but "
                    f"these must differ: TRAVELPAYOUTS_{one}_TRS and TRAVELPAYOUTS_{two}_TRS "
                    "(each project needs its own trs)"
                )
        return errors

    @property
    def travelpayouts_marker_number(self) -> int | None:
        """``TRAVELPAYOUTS_MARKER`` as a number by the same rule as the TRS, else ``None``."""
        return positive_decimal(self.travelpayouts_marker)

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
            elif name in _MASKED_IDENTIFIERS and field_value:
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


# Not secrets, but masked in logs: the Data API / ``/out`` marker and, the
# marker and ``trs`` of each Partner Links project (and the former single ``trs``).
_MASKED_IDENTIFIERS: Final = frozenset(
    {
        "travelpayouts_marker",
        "travelpayouts_trs",
        "travelpayouts_bot_trs",
        "travelpayouts_bot_marker",
        "travelpayouts_miniapp_trs",
        "travelpayouts_miniapp_marker",
        "travelpayouts_web_trs",
        "travelpayouts_web_marker",
    }
)


def _partner_project(project: object) -> str:
    """``project`` if it is one of ``PARTNER_LINKS_PROJECTS`` (exact text), else an error:
    never a guess and never another project."""
    if type(project) is not str or project not in PARTNER_LINKS_PROJECTS:
        raise ValueError("unknown Partner Links project")
    return project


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


def main() -> None:
    """``python -m app.core.config``: would the application accept this environment?
    Starts nothing and prints the names of wrong variables only, never a value."""
    try:
        load_settings()
    except ConfigurationError as problem:
        raise SystemExit(str(problem)) from None
    print("configuration OK")


if __name__ == "__main__":
    main()
