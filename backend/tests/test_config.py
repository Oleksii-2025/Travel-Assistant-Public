from __future__ import annotations

from pathlib import Path

import pytest

from app.core.config import (
    ENV_FILE,
    FEATURE_REQUIREMENTS,
    PARTNER_LINKS_PROJECTS,
    ConfigurationError,
    Environment,
    Feature,
    Settings,
    get_settings,
    load_settings,
    positive_decimal,
)
from tests.fakes import FAKE_DB_PASSWORD, FAKE_MARKER, FAKE_OJP_REQUESTOR_REF, FAKE_SECRETS

FAKE_DB_URL = FAKE_SECRETS["database_url"]

ALL_VALUES = {
    **FAKE_SECRETS,
    "travelpayouts_marker": FAKE_MARKER,
    "ojp_requestor_ref": FAKE_OJP_REQUESTOR_REF,
}


# --- Isolation from the real .env -----------------------------------------------------


def test_default_env_file_points_to_project_root() -> None:
    assert ENV_FILE.name == ".env"
    assert (ENV_FILE.parent / "miniapp").is_dir()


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


# --- Partner Links projects --------------
# Each traffic source is its own Travelpayouts project: PARTNER_LINKS_<P>_ENABLED,
# TRAVELPAYOUTS_<P>_TRS and TRAVELPAYOUTS_<P>_MARKER for P = BOT and MINIAPP. Every check of
# the former single project is run for each of them.

INVALID_NUMBERS = [
    "0",
    "-1",
    "abc",
    "0123",
    " 123",
    "123 ",
    "+123",
    "1e3",
    "12.0",
    "١٢٣",
    "9223372036854775808",  # bigint + 1
    "1" * 5000,  # longer than int() accepts: never a ValueError
    0,
    -1,
    True,
]

PROJECTS = list(PARTNER_LINKS_PROJECTS)
KINDS = ["trs", "marker"]
# Test values only; different per project.
TRS_OF = {"bot": "4242", "miniapp": "4343", "web": "4444"}
MARKER_OF = {"bot": "777001", "miniapp": "777002", "web": "777003"}


def field(project: str, kind: str) -> str:
    return f"travelpayouts_{project}_{kind}"


def env(project: str, kind: str) -> str:
    return field(project, kind).upper()


def switch(project: str) -> str:
    return f"partner_links_{project}_enabled"


def partner_links(project: str, **changes: object) -> dict[str, object]:
    """A complete configuration of ``project`` (switch on); the other project is off."""
    values: dict[str, object] = {
        switch(project): True,
        "travelpayouts_api_token": FAKE_SECRETS["travelpayouts_api_token"],
        field(project, "trs"): TRS_OF[project],
        field(project, "marker"): MARKER_OF[project],
        "database_url": FAKE_DB_URL,
        **changes,
    }
    return {name: value for name, value in values.items() if value is not None}


def both(**changes: object) -> dict[str, object]:
    values = {**partner_links("bot"), **partner_links("miniapp"), **changes}
    return {name: value for name, value in values.items() if value is not None}


def partner_links_only(project: str) -> dict[str, object]:
    """Only the values of ``project`` (to add to ``both``)."""
    return {name: value for name, value in partner_links(project).items() if project in name}


def listed_names(message: str, project: str) -> list[str]:
    """The variable names one project's sentence lists (never values)."""
    sentence = next(
        part
        for part in message.split("; ")
        if f"PARTNER_LINKS_{project.upper()}_ENABLED is on" in part
    )
    return sentence.split("missing or invalid: ", 1)[1].split(" (", 1)[0].split(", ")


@pytest.mark.parametrize("value", INVALID_NUMBERS)
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("project", PROJECTS)
def test_an_invalid_number_never_stops_the_start_while_the_project_is_off(
    project: str, kind: str, value: object
) -> None:
    """The project is off (the default), so an invalid optional value cannot
    block the shared settings; it is kept as written (never corrected: "0123" is not 123)
    and has no number."""
    settings = load_settings(_env_file=None, **{field(project, kind): value})
    assert settings.partner_links_on(project) is False
    assert getattr(settings, field(project, kind)) == str(value)
    number = getattr(settings, f"partner_links_{kind}_number")(project)
    assert number is None


@pytest.mark.parametrize("value", INVALID_NUMBERS)
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("project", PROJECTS)
def test_an_invalid_number_is_an_explicit_error_while_the_project_is_on(
    project: str, kind: str, value: object
) -> None:
    with pytest.raises(ConfigurationError, match=env(project, kind)) as caught:
        load_settings(_env_file=None, **partner_links(project, **{field(project, kind): value}))
    message = str(caught.value)
    assert f"PARTNER_LINKS_{project.upper()}_ENABLED" in message
    if isinstance(value, str) and value.strip():
        assert value.strip()[:40] not in message  # the value is never echoed


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(("value", "number"), [("123", 123), ("4242", 4242), (4242, 4242)])
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("project", PROJECTS)
def test_a_plain_positive_number_is_its_number(
    project: str, kind: str, value: object, number: int, enabled: bool
) -> None:
    other = {"trs": "5555", "marker": "888888"}["marker" if kind == "trs" else "trs"]
    changes = {
        switch(project): enabled,
        field(project, kind): value,
        field(project, "marker" if kind == "trs" else "trs"): other,
    }
    settings = load_settings(_env_file=None, **partner_links(project, **changes))
    assert getattr(settings, field(project, kind)) == str(number)
    assert getattr(settings, f"partner_links_{kind}_number")(project) == number


@pytest.mark.parametrize("enabled", ["", "false"])
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("project", PROJECTS)
def test_a_missing_or_empty_value_is_not_set_and_no_error_while_off(
    project: str, kind: str, enabled: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(switch(project).upper(), enabled)
    for written in (None, ""):
        if written is None:
            monkeypatch.delenv(env(project, kind), raising=False)
        else:
            monkeypatch.setenv(env(project, kind), written)
        settings = load_settings(_env_file=None)
        assert getattr(settings, field(project, kind)) is None
        assert getattr(settings, f"partner_links_{kind}_number")(project) is None


@pytest.mark.parametrize("written", [None, ""])
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("project", PROJECTS)
def test_a_missing_or_empty_value_stops_the_start_while_on(
    project: str, kind: str, written: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never a silent switch-off (empty is the same as missing)."""
    if written is not None:
        monkeypatch.setenv(env(project, kind), written)
    with pytest.raises(ConfigurationError, match=env(project, kind)):
        load_settings(_env_file=None, **partner_links(project, **{field(project, kind): None}))


@pytest.mark.parametrize("project", PROJECTS)
def test_values_from_the_environment_follow_the_switch(
    project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(env(project, "trs"), "0123")
    settings = load_settings(_env_file=None)
    assert getattr(settings, field(project, "trs")) == "0123"  # off: starts, unchanged
    monkeypatch.setenv(switch(project).upper(), "true")
    with pytest.raises(ConfigurationError, match=env(project, "trs")):
        load_settings(_env_file=None, **partner_links(project, **{field(project, "trs"): None}))
    monkeypatch.setenv(env(project, "trs"), "123")
    settings = load_settings(
        _env_file=None, **partner_links(project, **{field(project, "trs"): None})
    )
    assert settings.partner_links_trs_number(project) == 123


@pytest.mark.parametrize(
    ("value", "number"),
    [
        ("1", 1),
        ("777001", 777001),
        ("9223372036854775807", 2**63 - 1),  # bigint: the largest accepted
        ("9223372036854775808", None),
        ("1" * 5000, None),  # no ValueError from int()
        ("0", None),
        ("007", None),
        ("", None),
        (None, None),
        ("٣", None),
        ("12 ", None),
        (12, None),
    ],
)
def test_positive_decimal_never_corrects_a_value(value: object, number: int | None) -> None:
    assert positive_decimal(value) == number


# --- Partner Links configuration states (per project) -----------


def _off_changes(project: str) -> list[dict[str, object]]:
    return [
        {name: None for name in partner_links(project) if name != switch(project)},  # 1.
        {field(project, "trs"): "0123"},  # 2.
        {"travelpayouts_api_token": None},  # 3.
        {field(project, "marker"): "fake-marker-0007"},  # 9.
        {"database_url": None},
    ]


@pytest.mark.parametrize("case", range(5))
@pytest.mark.parametrize("project", PROJECTS)
def test_partner_links_off_never_stops_the_start(project: str, case: int) -> None:
    changes = _off_changes(project)[case]
    settings = load_settings(
        _env_file=None, **partner_links(project, **{switch(project): None}, **changes)
    )
    assert settings.partner_links_on(project) is False


@pytest.mark.parametrize("project", PROJECTS)
def test_partner_links_on_with_a_complete_configuration_loads(project: str) -> None:  # 4.
    settings = load_settings(_env_file=None, **partner_links(project))
    assert settings.partner_links_on(project) is True
    assert settings.partner_links_project_problems(project) == []
    assert settings.partner_links_errors() == []
    assert (
        settings.partner_links_trs_number(project),
        settings.partner_links_marker_number(project),
    ) == (int(TRS_OF[project]), int(MARKER_OF[project]))


# (changes, names) with "{p}" standing for the project; "{P}" in names for its capitals.
_INVALID = [
    ({"travelpayouts_{p}_trs": None}, ["TRAVELPAYOUTS_{P}_TRS"]),  # 5.
    ({"travelpayouts_{p}_trs": "+4242"}, ["TRAVELPAYOUTS_{P}_TRS"]),  # 6.
    ({"travelpayouts_api_token": None}, ["TRAVELPAYOUTS_API_TOKEN"]),  # 7.
    ({"travelpayouts_api_token": "fake token"}, ["TRAVELPAYOUTS_API_TOKEN"]),  # a space
    ({"travelpayouts_api_token": "fake-\r\nX-Evil: 1"}, ["TRAVELPAYOUTS_API_TOKEN"]),
    ({"travelpayouts_{p}_marker": None}, ["TRAVELPAYOUTS_{P}_MARKER"]),
    ({"travelpayouts_{p}_marker": "0777001"}, ["TRAVELPAYOUTS_{P}_MARKER"]),  # 9.
    ({"travelpayouts_{p}_marker": "fake-marker-0007"}, ["TRAVELPAYOUTS_{P}_MARKER"]),  # 9.
    ({"travelpayouts_{p}_marker": "-777001"}, ["TRAVELPAYOUTS_{P}_MARKER"]),  # 9.
    ({"travelpayouts_{p}_marker": "9" * 30}, ["TRAVELPAYOUTS_{P}_MARKER"]),  # 9.
    ({"database_url": None}, ["DATABASE_URL"]),
    (
        {"travelpayouts_api_token": None, "travelpayouts_{p}_trs": None},
        ["TRAVELPAYOUTS_API_TOKEN", "TRAVELPAYOUTS_{P}_TRS"],
    ),
]


@pytest.mark.parametrize("case", range(len(_INVALID)))
@pytest.mark.parametrize("project", PROJECTS)
def test_partner_links_on_with_a_missing_or_invalid_value_stops_the_start(
    project: str, case: int
) -> None:
    """With the switch on, an incomplete configuration is an explicit
    ConfigurationError at load (never a silent switch-off), naming variables only."""
    template, names_template = _INVALID[case]
    changes = {name.format(p=project): value for name, value in template.items()}
    names = [name.format(P=project.upper()) for name in names_template]
    with pytest.raises(ConfigurationError) as caught:
        load_settings(_env_file=None, **partner_links(project, **changes))
    message = str(caught.value)
    assert f"PARTNER_LINKS_{project.upper()}_ENABLED is on, but these are missing or invalid: " in (
        message
    )
    assert listed_names(message, project) == names
    for secret in (FAKE_SECRETS["travelpayouts_api_token"], "fake token", "X-Evil", "0777001"):
        assert secret not in message


@pytest.mark.parametrize("project", PROJECTS)
def test_partner_links_switch_is_off_by_default(
    project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert load_settings(_env_file=None).partner_links_on(project) is False
    monkeypatch.setenv(switch(project).upper(), "")
    assert load_settings(_env_file=None).partner_links_on(project) is False
    monkeypatch.setenv(switch(project).upper(), "true")
    settings = load_settings(_env_file=None, **partner_links(project, **{switch(project): None}))
    assert settings.partner_links_on(project) is True


# --- the two projects stay apart ----------------------------------------------


def test_one_project_never_reads_the_other_projects_values() -> None:
    """The bot's project is on and complete; the Mini App's values are invalid but its
    project is off: they are not checked, and nothing of them becomes the bot's."""
    settings = load_settings(
        _env_file=None,
        **partner_links(
            "bot", travelpayouts_miniapp_trs="0123", travelpayouts_miniapp_marker="abc"
        ),
    )
    assert settings.partner_links_errors() == []
    assert settings.partner_links_trs_number("bot") == int(TRS_OF["bot"])
    assert settings.partner_links_marker_number("bot") == int(MARKER_OF["bot"])
    assert settings.partner_links_on("miniapp") is False


@pytest.mark.parametrize("project", PROJECTS)
@pytest.mark.parametrize("kind", KINDS)
def test_no_fallback_to_the_shared_marker_or_the_other_project(project: str, kind: str) -> None:
    """A project without its own TRS or marker stops the start, even when the Data API
    marker (TRAVELPAYOUTS_MARKER), the former TRAVELPAYOUTS_TRS and the other project's
    values are all set: none of them is ever used instead."""
    other = "miniapp" if project == "bot" else "bot"
    changes = {
        field(project, kind): None,
        "travelpayouts_marker": "777009",
        field(other, "trs"): TRS_OF[other],
        field(other, "marker"): MARKER_OF[other],
    }
    with pytest.raises(ConfigurationError) as caught:
        load_settings(_env_file=None, **partner_links(project, **changes))
    assert listed_names(str(caught.value), project) == [env(project, kind)]
    unchecked = load_settings(_env_file=None).model_copy(update=partner_links(project, **changes))
    assert getattr(unchecked, f"partner_links_{kind}_number")(project) is None


def test_all_projects_on_with_their_own_values_load() -> None:
    settings = load_settings(_env_file=None, **both(), **partner_links_only("web"))
    assert settings.partner_links_errors() == []
    for project in PROJECTS:
        assert settings.partner_links_on(project) is True
        assert settings.partner_links_trs_number(project) == int(TRS_OF[project])
        assert settings.partner_links_marker_number(project) == int(MARKER_OF[project])


@pytest.mark.parametrize("changes", [{}, {"travelpayouts_miniapp_marker": "777001"}])
def test_both_projects_on_with_a_shared_trs_stop_the_start(changes: dict[str, object]) -> None:
    """One project per source: a shared trs would merge them, whatever the markers are."""
    with pytest.raises(ConfigurationError) as caught:
        load_settings(_env_file=None, **both(travelpayouts_miniapp_trs="4242", **changes))
    message = str(caught.value)
    listed = message.split("these must differ: ", 1)[1].split(" (", 1)[0]
    assert listed == "TRAVELPAYOUTS_BOT_TRS and TRAVELPAYOUTS_MINIAPP_TRS"
    for value in ("4242", "777001"):
        assert value not in message


@pytest.mark.parametrize("other", ["bot", "miniapp"])
def test_the_website_never_shares_a_trs_with_a_project_that_is_on(other: str) -> None:
    shared = TRS_OF[other]
    values = {**partner_links(other), **partner_links("web", travelpayouts_web_trs=shared)}
    with pytest.raises(ConfigurationError, match="these must differ") as caught:
        load_settings(_env_file=None, **values)
    assert f"{env(other, 'trs')} and {env('web', 'trs')}" in str(caught.value)
    assert shared not in str(caught.value)


def test_all_projects_may_have_the_one_marker_of_the_account() -> None:
    marker = {field(project, "marker"): "777001" for project in PROJECTS}
    settings = load_settings(_env_file=None, **(both() | partner_links_only("web") | marker))
    assert settings.partner_links_errors() == []
    assert {settings.partner_links_marker_number(project) for project in PROJECTS} == {777001}
    assert len({settings.partner_links_trs_number(project) for project in PROJECTS}) == 3


@pytest.mark.parametrize("project", PROJECTS)
def test_a_shared_value_is_allowed_while_only_one_project_is_on(project: str) -> None:
    other = "miniapp" if project == "bot" else "bot"
    same = {
        field(other, "trs"): TRS_OF[project],
        field(other, "marker"): MARKER_OF[project],
    }
    settings = load_settings(_env_file=None, **partner_links(project, **same))
    assert settings.partner_links_errors() == []


@pytest.mark.parametrize("projects", [[], ["bot"], ["miniapp"], ["bot", "miniapp"]])
def test_the_former_switch_stops_the_start_and_is_never_mapped(projects: list[str]) -> None:
    """PARTNER_LINKS_ENABLED is refused: it never turns a project
    on and is never silently ignored."""
    values: dict[str, object] = {"partner_links_enabled": True}
    for project in projects:
        values.update(partner_links(project))
    with pytest.raises(ConfigurationError) as caught:
        load_settings(_env_file=None, **values)
    message = str(caught.value)
    assert "PARTNER_LINKS_ENABLED is no longer read" in message
    assert "PARTNER_LINKS_BOT_ENABLED" in message and "PARTNER_LINKS_MINIAPP_ENABLED" in message
    unchecked = load_settings(_env_file=None).model_copy(update={"partner_links_enabled": True})
    for project in PARTNER_LINKS_PROJECTS:
        assert unchecked.partner_links_on(project) is False


@pytest.mark.parametrize("project", PROJECTS)
def test_the_former_trs_stops_the_start_only_while_a_project_is_on(project: str) -> None:
    settings = load_settings(_env_file=None, travelpayouts_trs="4242")
    assert settings.travelpayouts_trs == "4242" and settings.partner_links_errors() == []
    with pytest.raises(ConfigurationError) as caught:
        load_settings(_env_file=None, **partner_links(project, travelpayouts_trs="4242"))
    message = str(caught.value)
    assert "TRAVELPAYOUTS_TRS is no longer read" in message and "4242" not in message


@pytest.mark.parametrize(
    "name", ["website", "Web", "Bot", "MINIAPP", "bot ", "", None, 1, "telegram_bot"]
)
def test_an_unknown_project_is_refused_never_guessed(name: object) -> None:
    settings = load_settings(_env_file=None, **both())
    for method in (
        settings.partner_links_on,
        settings.partner_links_trs_number,
        settings.partner_links_marker_number,
        settings.partner_links_project_problems,
    ):
        with pytest.raises(ValueError, match="unknown Partner Links project"):
            method(name)  # type: ignore[arg-type]


def test_project_identifiers_are_masked_in_logs() -> None:
    values = load_settings(
        _env_file=None,
        **both(),
        **partner_links_only("web"),
        travelpayouts_marker=FAKE_MARKER,
    )
    masked = values.secret_values()
    for project in PROJECTS:
        assert TRS_OF[project] in masked and MARKER_OF[project] in masked
    assert FAKE_MARKER in masked
