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

from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/app/core/config.py -> project root is three levels above "core".
PROJECT_ROOT = Path(__file__).resolve().parents[3]
ENV_FILE = PROJECT_ROOT / ".env"

MIN_SIGNING_KEY_LENGTH = 32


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
    DATABASE = "database"


FEATURE_REQUIREMENTS: dict[Feature, tuple[str, ...]] = {
    Feature.TELEGRAM_BOT: ("telegram_bot_token",),
    Feature.TELEGRAM_WEBHOOK: ("telegram_bot_token", "telegram_webhook_secret"),
    Feature.MINIAPP_AUTH: ("telegram_bot_token", "session_signing_key"),
    Feature.FLIGHTS: ("travelpayouts_api_token",),
    Feature.OUTBOUND_LINKS: ("travelpayouts_marker", "outbound_signing_key"),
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

    # --- Travelpayouts ---
    travelpayouts_api_token: SecretStr | None = None
    travelpayouts_marker: str | None = None

    # --- Signing keys ---
    session_signing_key: SecretStr | None = None
    outbound_signing_key: SecretStr | None = None

    # --- Session / initData windows (seconds) ---
    session_ttl: int = Field(default=43_200, gt=0)
    initdata_max_age: int = Field(default=86_400, gt=0)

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

    @field_validator("places_catalog_path")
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
