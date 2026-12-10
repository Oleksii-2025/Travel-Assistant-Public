from __future__ import annotations

from pathlib import Path

import pytest

from app.core.config import (
    ENV_FILE,
    FEATURE_REQUIREMENTS,
    ConfigurationError,
    Environment,
    Feature,
    Settings,
    get_settings,
    load_settings,
)
from tests.fakes import FAKE_DB_PASSWORD, FAKE_MARKER, FAKE_OJP_REQUESTOR_REF, FAKE_SECRETS

ALL_VALUES = {
    **FAKE_SECRETS,
    "travelpayouts_marker": FAKE_MARKER,
    "ojp_requestor_ref": FAKE_OJP_REQUESTOR_REF,
}


# --- Isolation from the real .env -----------------------------------------------------


def test_default_env_file_points_to_project_root() -> None:
    assert ENV_FILE.name == ".env"
    assert (ENV_FILE.parent / "backend").is_dir()


def test_tests_never_read_the_real_env_file() -> None:
    assert Settings.model_config["env_file"] is None
    settings = get_settings()
    assert settings.app_env is Environment.DEVELOPMENT
    assert settings.telegram_bot_token is None
    assert settings.travelpayouts_api_token is None


def test_reads_values_from_an_explicit_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "APP_ENV=test\n"
        "DEFAULT_LANGUAGE=fr\n"
        "TELEGRAM_BOT_TOKEN=fake-from-file\n"
        "POSTGRES_DB=ignored-extra-variable\n",
        encoding="utf-8",
    )

    settings = load_settings(_env_file=env_file)

    assert settings.app_env is Environment.TEST
    assert settings.default_language == "fr"
    assert settings.telegram_bot_token is not None
    assert settings.telegram_bot_token.get_secret_value() == "fake-from-file"


# --- Defaults and types -----------------------------------------------------------------


def test_development_defaults_need_no_secrets() -> None:
    settings = load_settings(_env_file=None)

    assert settings.app_env is Environment.DEVELOPMENT
    assert settings.default_currency == "CHF"
    assert settings.default_language == "en"
    for name in FAKE_SECRETS:
        assert getattr(settings, name) is None


def test_session_and_initdata_windows_follow_the_project_decision() -> None:
    # InitData at most one hour old; the session TTL unchanged.
    settings = load_settings(_env_file=None)

    assert settings.initdata_max_age == 3600
    assert settings.session_ttl == 43_200


def test_env_example_matches_the_window_defaults() -> None:
    lines = (ENV_FILE.parent / ".env.example").read_text(encoding="utf-8").splitlines()
    values = dict(line.split("=", 1) for line in lines if "=" in line and line[0] != "#")

    assert values["INITDATA_MAX_AGE"] == "3600"
    assert values["SESSION_TTL"] == "43200"


@pytest.mark.parametrize("bad_value", [0, -1])
def test_initdata_max_age_must_be_positive(bad_value: int) -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_settings(_env_file=None, initdata_max_age=bad_value)

    assert "INITDATA_MAX_AGE" in str(excinfo.value)


def test_empty_env_value_means_not_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")

    assert load_settings(_env_file=None).telegram_bot_token is None


def test_currency_is_restricted_to_chf() -> None:
    with pytest.raises(ConfigurationError):
        load_settings(_env_file=None, default_currency="EUR")


def test_invalid_value_error_does_not_echo_input() -> None:
    bad_value = "not-a-number-but-maybe-a-secret"

    with pytest.raises(ConfigurationError) as excinfo:
        load_settings(_env_file=None, session_ttl=bad_value)

    assert "SESSION_TTL" in str(excinfo.value)
    assert bad_value not in str(excinfo.value)
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__ is True


def test_secrets_are_masked_in_repr() -> None:
    settings = load_settings(_env_file=None, **FAKE_SECRETS)

    text = repr(settings) + str(settings)
    for secret in FAKE_SECRETS.values():
        assert secret not in text


# --- Production -------------------------------------------------------------------------


def test_production_skeleton_starts_without_feature_secrets() -> None:
    settings = load_settings(_env_file=None, app_env="production")

    assert settings.is_production


def test_production_rejects_weak_signing_key_without_echoing_it() -> None:
    weak_key = "short-key-123"

    with pytest.raises(ConfigurationError) as excinfo:
        load_settings(_env_file=None, app_env="production", session_signing_key=weak_key)

    assert "SESSION_SIGNING_KEY" in str(excinfo.value)
    assert weak_key not in str(excinfo.value)


def test_weak_signing_key_is_allowed_to_load_in_development() -> None:
    settings = load_settings(_env_file=None, session_signing_key="short-dev-key")

    assert settings.session_signing_key is not None


# --- Feature requirements ---------------------------------------------------------------


def test_every_feature_declares_requirements() -> None:
    assert set(FEATURE_REQUIREMENTS) == set(Feature)
    for names in FEATURE_REQUIREMENTS.values():
        for name in names:
            assert name in Settings.model_fields


@pytest.mark.parametrize("feature", list(Feature))
def test_feature_without_secrets_is_refused(feature: Feature) -> None:
    settings = load_settings(_env_file=None, app_env="production")

    with pytest.raises(ConfigurationError) as excinfo:
        settings.require(feature)

    for name in FEATURE_REQUIREMENTS[feature]:
        assert name.upper() in str(excinfo.value)


@pytest.mark.parametrize("feature", list(Feature))
def test_feature_with_all_secrets_is_allowed(feature: Feature) -> None:
    settings = load_settings(_env_file=None, app_env="production", **ALL_VALUES)

    settings.require(feature)


def test_feature_error_names_only_missing_variables_and_no_values() -> None:
    token = FAKE_SECRETS["telegram_bot_token"]
    settings = load_settings(_env_file=None, telegram_bot_token=token)

    with pytest.raises(ConfigurationError) as excinfo:
        settings.require(Feature.MINIAPP_AUTH)

    message = str(excinfo.value)
    assert "SESSION_SIGNING_KEY" in message
    assert "TELEGRAM_BOT_TOKEN" not in message
    assert token not in message


def test_feature_refuses_weak_signing_key_in_any_environment() -> None:
    weak_key = "short-dev-key"
    settings = load_settings(
        _env_file=None,
        travelpayouts_marker=FAKE_MARKER,
        outbound_signing_key=weak_key,
    )

    with pytest.raises(ConfigurationError) as excinfo:
        settings.require(Feature.OUTBOUND_LINKS)

    assert "OUTBOUND_SIGNING_KEY" in str(excinfo.value)
    assert weak_key not in str(excinfo.value)


def test_outbound_redirect_needs_only_its_signing_key() -> None:
    # /out is independent of every TRAVELPAYOUTS_* setting.
    assert FEATURE_REQUIREMENTS[Feature.OUTBOUND_REDIRECT] == ("outbound_signing_key",)
    settings = load_settings(
        _env_file=None,
        app_env="production",
        outbound_signing_key=FAKE_SECRETS["outbound_signing_key"],
    )

    settings.require(Feature.OUTBOUND_REDIRECT)
    with pytest.raises(ConfigurationError) as excinfo:
        settings.require(Feature.OUTBOUND_LINKS)  # the aviation feature still needs its marker
    assert "TRAVELPAYOUTS_MARKER" in str(excinfo.value)


def test_outbound_redirect_refuses_a_missing_or_weak_key_without_naming_travelpayouts() -> None:
    weak_key = "short-dev-key"

    for settings in (
        load_settings(_env_file=None),
        load_settings(_env_file=None, outbound_signing_key=weak_key),
    ):
        with pytest.raises(ConfigurationError) as excinfo:
            settings.require(Feature.OUTBOUND_REDIRECT)
        message = str(excinfo.value)
        assert "OUTBOUND_SIGNING_KEY" in message
        assert "TRAVELPAYOUTS" not in message
        assert weak_key not in message


def test_env_example_lists_the_out_limit_with_its_default() -> None:
    example = (ENV_FILE.parent / ".env.example").read_text(encoding="utf-8")

    assert "# RATE_LIMIT_OUT_IP_PER_MINUTE=60\n" in example
    assert load_settings(_env_file=None).rate_limit_out_ip_per_minute == 60


# --- Masking support --------------------------------------------------------------------


def test_secret_values_include_secrets_marker_and_db_password() -> None:
    values = load_settings(_env_file=None, **ALL_VALUES).secret_values()

    for secret in FAKE_SECRETS.values():
        assert secret in values
    assert FAKE_MARKER in values
    assert FAKE_DB_PASSWORD in values


# --- Mini App URL -----------------------------------------------------------------------


def test_miniapp_url_is_optional() -> None:
    assert load_settings(_env_file=None).miniapp_url is None


def test_miniapp_url_accepts_https() -> None:
    settings = load_settings(_env_file=None, miniapp_url=" https://app.example.test/miniapp ")
    assert settings.miniapp_url == "https://app.example.test/miniapp"
    assert settings.miniapp_url not in settings.secret_values()


@pytest.mark.parametrize(
    "url",
    [
        "http://app.example.test/",
        "https://",
        "ftp://app.example.test/",
        "app.example.test",
        "https://user:fake-pw-0008@app.example.test/",
        "https://app.example.test/?token=fake-0009",
        "https://app.example.test/#fake-0010",
        "https://app.example.test:99999/",
    ],
)
def test_miniapp_url_rejects_unsafe_values_without_echoing_them(url: str) -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_settings(_env_file=None, miniapp_url=url)

    message = str(excinfo.value)
    assert "MINIAPP_URL" in message
    for fragment in ("app.example.test", "fake-pw-0008", "fake-0009", "fake-0010", "99999"):
        assert fragment not in message
