"""Static checks of the .env.example template.

Only the template in the repository is read: never a real .env, no network, no database.
"""

from __future__ import annotations

import re
import string

import pytest

from app.core.config import Settings, load_settings
from tests.test_docker_build import REPO
from tests.test_docker_compose_production import _DATABASE_URL, _PASSWORD_CHARACTERS

ENV_EXAMPLE = REPO / ".env.example"

# Every secret setting of the backend, plus PostgreSQL's password and the tunnel token.
SECRET_VARIABLES = {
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

# Switches that stay off by default: each only as a commented example.
OFF_SWITCHES = {
    "FLIGHTS_ENABLED": "false",
    "AVIASALES_SEARCH_LINKS_ENABLED": "false",
    "TRAINS_ENABLED": "false",
    "WEB_GUEST_ENABLED": "false",
    "VITE_FLIGHTS_ENABLED": "false",
    "VITE_TRAINS_ENABLED": "false",
    "FLIGHT_AMOUNTS_POLICY": "hidden",
    "PARTNER_LINKS_BOT_ENABLED": "false",
    "PARTNER_LINKS_MINIAPP_ENABLED": "false",
    "PARTNER_LINKS_WEB_ENABLED": "false",
    "VITE_PARTNER_LINKS_ENABLED": "false",
    "FLIGHT_OBSERVATIONS_ENABLED": "false",
    "VITE_FLIGHT_OBSERVATIONS_ENABLED": "false",
}


# One NAME=value line in any form a .env reader accepts: spaces or tabs before the name
# or around "=", "export ", quotes. "#" or "# " in front marks it commented out. An
# active name in any case counts (settings ignore case: ojp_api_key=… sets OJP_API_KEY);
# a commented one only in capitals, so prose such as "# empty = the header is ignored."
# is not taken for a variable.
_ACTIVE_LINE = re.compile(r"^[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=(.*)$")
_COMMENTED_LINE = re.compile(r"^[ \t]*#[ \t]*(?:export[ \t]+)?([A-Z][A-Z0-9_]*)[ \t]*=(.*)$")


def _unquoted(value: str) -> str:
    value = value.strip(" \t")
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


# A failing test must never show a value from the template: pytest prints the arguments
# of helper functions, the locals of a test (-l) and the operands of a bare assert. So the
# template text is read and searched only in helpers hidden from the traceback
# (__tracebackhide__), and the tests compare only names, line numbers, problem lists and
# booleans.


def _template() -> str:
    __tracebackhide__ = True
    return ENV_EXAMPLE.read_text(encoding="utf-8")


def _lines() -> list[str]:
    __tracebackhide__ = True
    return _template().splitlines()


def _comments() -> str:
    __tracebackhide__ = True
    return " ".join(ln.lstrip("#").strip() for ln in _lines() if ln.startswith("#"))


def _missing_from_comments(*phrases: str) -> list[str]:
    __tracebackhide__ = True
    comments = _comments()
    return [phrase for phrase in phrases if phrase not in comments]


def _found_in_comments(*patterns: str) -> list[str]:
    __tracebackhide__ = True
    comments = _comments()
    return [pattern for pattern in patterns if re.search(pattern, comments)]


def _line_number(line: str) -> int:
    """Number of an exact line of the template; -1 if there is none."""
    __tracebackhide__ = True
    lines = _lines()
    return lines.index(line) + 1 if line in lines else -1


def _mutated_template(old: str, new: str) -> str:
    """A copy of the template with one line changed (old is test data, never a value);
    an empty old puts new in front of the first line."""
    __tracebackhide__ = True
    text = _template()
    if old not in text:
        raise AssertionError(f"line to change not found in the template: {old!r}")
    return text.replace(old, new, 1)


# --- PostgreSQL password ---------------------------------------------------------------


def test_password_instruction_matches_the_compose_files() -> None:
    missing = _missing_from_comments(
        f"Use only the characters {_PASSWORD_CHARACTERS} ",
        "random hex string",
        "never URL-encode it",
        "the same original value goes to PostgreSQL and into DATABASE_URL",
    )
    assert missing == []
    # The earlier advice (encode @ : / # %) must not come back.
    earlier = _found_in_comments(r"(?i)encode it if", r"(?i)special characters|@ : / # %")
    assert earlier == []
    # Nor any other positive advice to encode, even next to the correct sentence.
    advice = _template_encoding_advice()
    assert advice == []


# Words that name encoding or escaping the password: "URL-encode", "percent-encoded",
# "URL encoding", "encode", "escape", "urllib.parse.quote".
_ENCODING_WORD = re.compile(
    r"(?i)\b(?:(?:url|percent)[\s-]*)?encod\w*|\bescap\w*|\burllib\.parse\.quote\w*"
)
# A mention is allowed only when a negation stands right in front of it, with at most two
# of the words "be", "to", "ever" in between: "never URL-encode it", "should never be
# URL-encoded", "is not to be URL-encoded", "without URL-encoding", "No URL-encoding".
# Any other word or punctuation in between keeps the mention positive: "Do not forget to
# URL-encode it", "never paste it raw; escape it". Each mention is judged on its own, so a
# correct negated sentence never hides another advice in the same text.
_NEGATED_BEFORE = re.compile(r"(?i)\b(?:never|not|don't|no|without)(?:\s+(?:be|to|ever)){0,2}\s+$")


def _encoding_advice(text: str) -> list[str]:
    """Positive advice to encode or escape the password: every mention not negated."""
    __tracebackhide__ = True
    # Comment lines joined into one text, so a sentence wrapped over lines stays whole.
    prose = " ".join(line.lstrip("#").strip() for line in text.splitlines())
    return [
        m[0]
        for m in _ENCODING_WORD.finditer(prose)
        if not _NEGATED_BEFORE.search(prose[: m.start()])
    ]


def _template_encoding_advice(appended: str = "") -> list[str]:
    """Encoding advice in the template, with a line appended to a copy of it."""
    __tracebackhide__ = True
    text = _template()
    if "never URL-encode it" not in text:
        raise AssertionError("the correct password instruction is missing")
    return _encoding_advice(text + appended)


@pytest.mark.parametrize(
    "allowed",
    [
        "# never URL-encode it: the same original value goes to PostgreSQL",
        "# Never URL-encode it.",
        "# Do not URL-encode it.",
        "# do not percent-encode the password",
        "# The password should never be URL-encoded.",
        "# Put it into DATABASE_URL without URL-encoding.",
        "# No URL-encoding.",
        "# The password is not to be URL-encoded.",
        "# Use the value as it is and never\n# URL-encode it.",
    ],
)
def test_negated_encoding_mentions_are_allowed(allowed: str) -> None:
    assert _encoding_advice(allowed) == []


_POSITIVE_ADVICE = [
    "# URL-encode the password when it has @ or : characters.",
    "# Percent-encode POSTGRES_PASSWORD if needed.",
    "# The password must be URL-encoded.",
    "# A password with special characters (@ : / # %) must be URL-encoded.",
    "# Use URL encoding for the password in DATABASE_URL.",
    "# The password must be encoded before it goes into DATABASE_URL.",
    "# Encode the password with urllib.parse.quote.",
    "# Escape the password before putting it into DATABASE_URL.",
    "# Always url-encode it; never paste it raw.",
    "# Do not forget to URL-encode it.",
    # A correct negation in the same line does not hide the advice after it.
    "# Never paste it raw; escape it instead.",
    "# Do not URL-encode the user name, but percent-encode the password.",
]


@pytest.mark.parametrize("advice", _POSITIVE_ADVICE)
def test_positive_encoding_advice_is_found(advice: str) -> None:
    assert _encoding_advice(advice)


@pytest.mark.parametrize("advice", _POSITIVE_ADVICE)
def test_positive_encoding_advice_is_found_next_to_the_correct_instruction(advice: str) -> None:
    # A copy of the real template with one contradicting line appended: the correct
    # "never URL-encode it" sentence stays, and the advice is still reported.
    found = _template_encoding_advice(advice + "\n")
    assert found


def test_documented_password_characters_survive_the_database_url_unchanged() -> None:
    # The characters named in .env.example, put into the DATABASE_URL that the compose
    # files build, come back unchanged from the backend's parser (app/db/url.py).
    from app.db.url import to_sqlalchemy_url

    ranges = {"A-Z": string.ascii_uppercase, "a-z": string.ascii_lowercase, "0-9": string.digits}
    match = re.search(r"Use only the characters (.+?) \(", _comments())
    assert match, "password instruction not found"
    password = "".join(ranges.get(token, token) for token in match[1].split())
    assert set(password) == set(string.ascii_letters + string.digits + "._~-")
    url = _DATABASE_URL.replace("${POSTGRES_USER:?Set POSTGRES_USER}", "fake_user")
    url = url.replace("${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD}", password)
    url = url.replace("${POSTGRES_DB:?Set POSTGRES_DB}", "fake_db")
    assert to_sqlalchemy_url(url).password == password


# --- no secrets ------------------------------------------------------------------------


# Strings that look like credentials, by category. Telegram bot tokens, long base64/hex
# runs (JWT-like tunnel tokens), and connection URLs other than the placeholder template.
_TOKEN_PATTERNS = {
    "Telegram-token-like string": re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}"),
    "long token-like string": re.compile(r"[A-Za-z0-9+/_=-]{40,}"),
}
_CONNECTION_URL = re.compile(r"postgres(?:ql)?://\S+")
_URL_TEMPLATE = "postgresql://<user>:<password>@localhost:5432/<database>"


def _credential_problems(text: str) -> list[str]:
    """Where the text holds something credential-like: the line number, the variable
    name when the line assigns one, and the category. Never the value itself."""
    __tracebackhide__ = True
    problems: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        match = _ACTIVE_LINE.match(line) or _COMMENTED_LINE.match(line)
        where = f"line {number} ({match[1].upper()})" if match else f"line {number}"
        for category, pattern in _TOKEN_PATTERNS.items():
            if pattern.search(line):
                problems.append(f"{where}: {category}")
        if any(url != _URL_TEMPLATE for url in _CONNECTION_URL.findall(line)):
            problems.append(f"{where}: connection URL other than the placeholder template")
    return problems


def _assert_no_credentials(text: str) -> None:
    # A plain raise, not a bare assert: pytest would print the compared values.
    __tracebackhide__ = True
    problems = _credential_problems(text)
    if problems:
        raise AssertionError("credential-like content in .env.example: " + "; ".join(problems))


def test_no_token_like_strings_or_credentials_in_the_file() -> None:
    _assert_no_credentials(_template())


def test_tunnel_token_is_a_production_only_empty_entry() -> None:
    header = _line_number("# Production server only (docker-compose.production.yml)")
    token = _line_number("TUNNEL_TOKEN=")
    assert header > 0
    assert token > header
    missing = _missing_from_comments("used only by the", "Not set locally")
    assert missing == []


# --- integrations and switches ---------------------------------------------------------


_INTEGRATION_SETTINGS = (
    "travelpayouts_api_token",
    "travelpayouts_market",
    "ojp_api_key",
    "ojp_requestor_ref",
)


def _template_settings(**overrides: str) -> dict[str, object]:
    """The template loaded as a .env: switches, mode and the names of filled integration
    settings. No Settings object reaches a test: its repr carries plain values. An invalid
    template fails in load_settings with ConfigurationError, which names fields only."""
    __tracebackhide__ = True
    settings = load_settings(_env_file=ENV_EXAMPLE, **overrides)
    return {
        "production": settings.is_production,
        "flights_enabled": settings.flights_enabled,
        "trains_enabled": settings.trains_enabled,
        "flight_amounts_policy": settings.flight_amounts_policy,
        "filled": [name for name in _INTEGRATION_SETTINGS if getattr(settings, name) is not None],
    }


def test_template_values_load_with_the_integrations_off() -> None:
    # The template as a .env, unchanged: the integrations stay off, and they need none of
    # their secrets (all empty) to load; settings do not fail on missing ones.
    loaded = _template_settings()
    assert loaded["flights_enabled"] is False
    assert loaded["trains_enabled"] is False
    assert loaded["flight_amounts_policy"] == "hidden"
    assert loaded["filled"] == []


def test_production_mode_needs_no_integration_secrets() -> None:
    # As on the server: production, integrations off, no Travelpayouts or OJP value.
    loaded = _template_settings(app_env="production")
    assert loaded["production"] is True
    assert loaded["flights_enabled"] is False
    assert loaded["trains_enabled"] is False
    assert loaded["filled"] == []


# --- inventory of every variable in the template ---------------------------------------

SECRET = "secret"  # must stay empty: a real value would be a leak
EMPTY = "empty"  # not secret, but specific to one account or deployment: no example value
DEMO = "demo"  # not secret: the template shows a fixed example (the backend default)

# name: (kind, value in the template, commented out). Every variable of .env.example is
# listed: a new one must be classified here before the tests pass.
VARIABLES: dict[str, tuple[str, str, bool]] = {
    # Telegram and the Mini App
    "TELEGRAM_BOT_TOKEN": (SECRET, "", False),
    "TELEGRAM_WEBHOOK_SECRET": (SECRET, "", False),
    # Public https address, not secret, but each deployment has its own.
    "MINIAPP_URL": (EMPTY, "", False),
    # Travelpayouts (flights, off)
    "TRAVELPAYOUTS_API_TOKEN": (SECRET, "", False),
    # Not secret (it is part of every partner link), but it identifies
    # the operator's partner account: no example value, and none until flights are enabled.
    "TRAVELPAYOUTS_MARKER": (EMPTY, "", False),
    # Not secret; there is no default.
    "TRAVELPAYOUTS_MARKET": (EMPTY, "", False),
    "FLIGHTS_ENABLED": (DEMO, "false", True),
    "FLIGHT_AMOUNTS_POLICY": (DEMO, "hidden", True),
    "VITE_FLIGHTS_ENABLED": (DEMO, "false", True),
    "FLIGHT_OBSERVATIONS_ENABLED": (DEMO, "false", True),
    "VITE_FLIGHT_OBSERVATIONS_ENABLED": (DEMO, "false", True),
    # Partner Links, one project per traffic source. Not secret, but each
    # identifies one of the operator's Travelpayouts projects: no example value.
    "PARTNER_LINKS_BOT_ENABLED": (DEMO, "false", True),
    "TRAVELPAYOUTS_BOT_TRS": (EMPTY, "", False),
    "TRAVELPAYOUTS_BOT_MARKER": (EMPTY, "", False),
    "PARTNER_LINKS_MINIAPP_ENABLED": (DEMO, "false", True),
    "TRAVELPAYOUTS_MINIAPP_TRS": (EMPTY, "", False),
    "TRAVELPAYOUTS_MINIAPP_MARKER": (EMPTY, "", False),
    "PARTNER_LINKS_WEB_ENABLED": (DEMO, "false", True),
    "TRAVELPAYOUTS_WEB_TRS": (EMPTY, "", False),
    "TRAVELPAYOUTS_WEB_MARKER": (EMPTY, "", False),
    "VITE_PARTNER_LINKS_ENABLED": (DEMO, "false", True),  # build time only
    # OJP 2.0 (trains, off)
    "OJP_API_KEY": (SECRET, "", False),
    # Not secret, but registered for one key (suffix _test, _int or _prod): no example.
    "OJP_REQUESTOR_REF": (EMPTY, "", False),
    "TRAINS_ENABLED": (DEMO, "false", True),
    "VITE_TRAINS_ENABLED": (DEMO, "false", True),
    # Signing keys and session windows
    "SESSION_SIGNING_KEY": (SECRET, "", False),
    "OUTBOUND_SIGNING_KEY": (SECRET, "", False),
    "WEB_GUEST_ENABLED": (DEMO, "false", True),
    "AVIASALES_SEARCH_LINKS_ENABLED": (DEMO, "false", True),
    "SESSION_TTL": (DEMO, "43200", False),
    "INITDATA_MAX_AGE": (DEMO, "3600", False),
    # Database. The local database and role name are not secret (same in docker-compose.yml).
    "POSTGRES_DB": (DEMO, "travel_assistant", False),
    "POSTGRES_USER": (DEMO, "travel_assistant", False),
    "POSTGRES_PASSWORD": (SECRET, "", False),
    "DATABASE_URL": (SECRET, "", False),
    "DB_CONNECT_TIMEOUT": (DEMO, "5", False),
    "READY_CHECK_TIMEOUT": (DEMO, "2", False),
    # A URL with a password of a throwaway test database.
    "TEST_DATABASE_URL": (SECRET, "", True),
    # Absolute paths of one machine: never an example path in the template.
    "PLACES_CATALOG_PATH": (EMPTY, "", True),
    "MINIAPP_DIST_PATH": (EMPTY, "", True),
    # Security headers and rate limits: the backend defaults.
    "CSP_MODE": (DEMO, "report-only", True),
    "CSP_FRAME_ANCESTORS": (DEMO, "https://web.telegram.org", True),
    "HSTS_MAX_AGE": (DEMO, "0", True),
    "RATE_LIMIT_ENABLED": (DEMO, "true", True),
    "RATE_LIMIT_API_PER_MINUTE": (DEMO, "120", True),
    "RATE_LIMIT_AUTH_IP_PER_MINUTE": (DEMO, "30", True),
    "RATE_LIMIT_AUTH_USER_PER_MINUTE": (DEMO, "10", True),
    "RATE_LIMIT_OUT_IP_PER_MINUTE": (DEMO, "60", True),
    "RATE_LIMIT_GUEST_PER_MINUTE": (DEMO, "120", True),
    "RATE_LIMIT_GUEST_SEARCH_PER_MINUTE": (DEMO, "30", True),
    # A number, not a key: "KEYS" in the name says nothing about secrecy.
    "RATE_LIMIT_MAX_KEYS": (DEMO, "10000", True),
    # Empty is the default: X-Forwarded-For is ignored. Production fixes both lists to
    # cloudflared's address in docker-compose.production.yml, not in .env.
    "RATE_LIMIT_TRUSTED_PROXIES": (EMPTY, "", True),
    "FORWARDED_ALLOW_IPS": (EMPTY, "", True),
    # App
    "APP_ENV": (DEMO, "development", False),
    "DEFAULT_LANGUAGE": (DEMO, "en", False),
    "DEFAULT_CURRENCY": (DEMO, "CHF", False),
    "LOG_LEVEL": (DEMO, "INFO", True),
    # Production server only: Cloudflare Tunnel token.
    "TUNNEL_TOKEN": (SECRET, "", False),
}

# Variables of the integrations that are off: no value may be filled in for them.
DISABLED_INTEGRATIONS = {
    "TRAVELPAYOUTS_API_TOKEN",
    "TRAVELPAYOUTS_MARKER",
    "TRAVELPAYOUTS_MARKET",
    "TRAVELPAYOUTS_BOT_TRS",
    "TRAVELPAYOUTS_BOT_MARKER",
    "TRAVELPAYOUTS_MINIAPP_TRS",
    "TRAVELPAYOUTS_MINIAPP_MARKER",
    "OJP_API_KEY",
    "OJP_REQUESTOR_REF",
}


def _variables(text: str) -> tuple[dict[str, tuple[str, bool]], list[str]]:
    """Every variable line, active or commented out, and problems with the lines.

    Problems name only the line number or the variable, never a value.
    """
    __tracebackhide__ = True
    found: dict[str, tuple[str, bool]] = {}
    problems: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        active = _ACTIVE_LINE.match(line)
        match = active or _COMMENTED_LINE.match(line)
        if match is None:
            if not line.lstrip().startswith("#"):
                problems.append(f"line {number}: not a NAME=value line")
            continue
        name = match[1].upper()
        if name in found:
            problems.append(f"{name}: appears twice")
            continue
        found[name] = (_unquoted(match[2]), active is None)
    return found, problems


def _inventory_problems(text: str) -> list[str]:
    __tracebackhide__ = True
    found, problems = _variables(text)
    problems += [f"{name}: not classified" for name in sorted(set(found) - set(VARIABLES))]
    problems += [f"{name}: missing" for name in sorted(set(VARIABLES) - set(found))]
    for name in sorted(set(found) & set(VARIABLES)):
        kind, expected, commented = VARIABLES[name]
        value, is_commented = found[name]
        if value != expected:
            problems.append(f"{name}: {kind} variable has an unexpected value")
        if is_commented != commented:
            problems.append(f"{name}: commented out must be {commented}")
    return problems


def test_every_variable_is_classified_with_its_expected_value() -> None:
    problems = _inventory_problems(_template())
    assert problems == []


def test_inventory_is_consistent() -> None:
    assert {n for n, (kind, _, _) in VARIABLES.items() if kind == SECRET} >= SECRET_VARIABLES
    for name, (kind, value, _) in VARIABLES.items():
        if kind in {SECRET, EMPTY}:
            assert value == "", name
        else:
            assert value, name
    for name in DISABLED_INTEGRATIONS:
        assert VARIABLES[name][0] in {SECRET, EMPTY}, name
    # The integration switches: off, and only as commented examples.
    for name, value in OFF_SWITCHES.items():
        assert VARIABLES[name] == (DEMO, value, True), name
    # Secret-looking names are either secrets or explained exceptions. Whole parts of the
    # name count (OJP_API_KEY), not substrings (RATE_LIMIT_MAX_KEYS is a number).
    secret_parts = {"TOKEN", "SECRET", "KEY", "PASSWORD", "URL"}
    exceptions = {
        name
        for name, (kind, _, _) in VARIABLES.items()
        if set(name.split("_")) & secret_parts and kind != SECRET
    }
    assert exceptions == {"MINIAPP_URL"}  # a public https address


@pytest.mark.parametrize("name", sorted(n for n, (kind, _, _) in VARIABLES.items() if kind == DEMO))
def test_demo_values_are_the_backend_defaults(name: str) -> None:
    # A demo value equals what the backend uses when the variable is unset, so the
    # template never changes behaviour. POSTGRES_* and VITE_* are not backend settings.
    field = Settings.model_fields.get(name.lower())
    if field is None:
        assert name.startswith(("POSTGRES_", "VITE_")), name
        return
    value = VARIABLES[name][1]
    parsed = load_settings(_env_file=None, **{name.lower(): value})
    assert getattr(parsed, name.lower()) == field.default, name


_FAKE_TOKEN = "fake-" + "x" * 20


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # Values of variables that are not secret but must stay empty.
        ("TRAVELPAYOUTS_MARKER=\n", "TRAVELPAYOUTS_MARKER=123456\n"),
        ("TRAVELPAYOUTS_MARKET=\n", "TRAVELPAYOUTS_MARKET=de\n"),
        ("OJP_REQUESTOR_REF=\n", "OJP_REQUESTOR_REF=fake_prod\n"),
        ("MINIAPP_URL=\n", "MINIAPP_URL=https://example.trycloudflare.com\n"),
        ("# MINIAPP_DIST_PATH=\n", "# MINIAPP_DIST_PATH=/srv/miniapp/dist\n"),
        # Short secrets that no token-like pattern would find.
        ("TUNNEL_TOKEN=\n", f"TUNNEL_TOKEN={_FAKE_TOKEN}\n"),
        ("POSTGRES_PASSWORD=\n", "POSTGRES_PASSWORD=fake1234\n"),
        ("# TEST_DATABASE_URL=\n", "# TEST_DATABASE_URL=postgresql://u:fake-pw@h/d_test\n"),
        # A changed demo value, a switch turned on, a variable not classified.
        ("SESSION_TTL=43200\n", "SESSION_TTL=999999\n"),
        ("# FLIGHTS_ENABLED=false\n", "FLIGHTS_ENABLED=true\n"),
        ("DEFAULT_CURRENCY=CHF\n", "DEFAULT_CURRENCY=CHF\nNEW_API_SECRET=\n"),
    ],
)
def test_inventory_finds_a_changed_value_or_an_unknown_variable(old: str, new: str) -> None:
    problems = _inventory_problems(_mutated_template(old, new))
    assert problems


# Short secrets in every form a .env reader accepts: no token pattern finds them, so the
# inventory must, whatever the spacing, "export" or comment mark.
_SHORT_SECRET = "fake-s3cr3t"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("TELEGRAM_BOT_TOKEN=\n", f"TELEGRAM_BOT_TOKEN = {_SHORT_SECRET}\n"),
        ("TELEGRAM_BOT_TOKEN=\n", f"TELEGRAM_BOT_TOKEN={_SHORT_SECRET!r}\n"),
        ("POSTGRES_PASSWORD=\n", f"export POSTGRES_PASSWORD={_SHORT_SECRET}\n"),
        ("TUNNEL_TOKEN=\n", f"\tTUNNEL_TOKEN={_SHORT_SECRET}\n"),
        ("SESSION_SIGNING_KEY=\n", f"   SESSION_SIGNING_KEY =\t{_SHORT_SECRET}\n"),
        ("# TEST_DATABASE_URL=\n", f"#TEST_DATABASE_URL={_SHORT_SECRET}\n"),
        ("# TEST_DATABASE_URL=\n", f"#  export TEST_DATABASE_URL = {_SHORT_SECRET}\n"),
        # The empty line kept, the secret added again in another form further down.
        ("DEFAULT_CURRENCY=CHF\n", f"DEFAULT_CURRENCY=CHF\nOJP_API_KEY = {_SHORT_SECRET}\n"),
        ("DEFAULT_CURRENCY=CHF\n", f"DEFAULT_CURRENCY=CHF\nojp_api_key={_SHORT_SECRET}\n"),
        (
            "DEFAULT_CURRENCY=CHF\n",
            f"DEFAULT_CURRENCY=CHF\n#OUTBOUND_SIGNING_KEY={_SHORT_SECRET}\n",
        ),
        # A switch turned on, or a secret made active, by a changed form only.
        ("# FLIGHTS_ENABLED=false\n", "export FLIGHTS_ENABLED=true\n"),
        ("# TRAINS_ENABLED=false\n", "  TRAINS_ENABLED = false\n"),
        ("DEFAULT_CURRENCY=CHF\n", "DEFAULT_CURRENCY=CHF\nexport NEW_API_SECRET=\n"),
        # A line no parser understands is reported, not skipped.
        ("TELEGRAM_BOT_TOKEN=\n", f"TELEGRAM_BOT_TOKEN: {_SHORT_SECRET}\n"),
    ],
    ids=[
        "spaces around =",
        "quoted",
        "export",
        "tab before the name",
        "spaces and tab",
        "commented without a space",
        "commented export with spaces",
        "duplicate with spaces",
        "duplicate in lower case",
        "duplicate commented without a space",
        "switch on via export",
        "commented switch made active",
        "unclassified via export",
        "unparsable line",
    ],
)
def test_inventory_sees_every_line_form(old: str, new: str) -> None:
    problems = _inventory_problems(_mutated_template(old, new))
    assert problems
    assert not any(_SHORT_SECRET in problem for problem in problems)


def test_commented_and_active_forms_are_told_apart() -> None:
    found, problems = _variables(
        "A=1\n  B = '2'\nexport C=3\n# D=4\n#E=5\n\t# export F = 6\n# prose = text\n"
    )
    assert problems == []
    assert found == {
        "A": ("1", False),
        "B": ("2", False),
        "C": ("3", False),
        "D": ("4", True),
        "E": ("5", True),
        "F": ("6", True),
    }


def _credential_failure_report(old: str, new: str) -> str:
    """The failure of the credential check on a changed copy of the template, rendered
    the way pytest shows it, with the arguments and locals of every frame it shows."""
    __tracebackhide__ = True
    bad = _mutated_template(old, new)
    try:
        _assert_no_credentials(bad)
    except AssertionError:
        failure = pytest.ExceptionInfo.from_current()
    else:
        raise AssertionError("the credential check did not fail")
    return str(failure.getrepr(style="long", funcargs=True, showlocals=True))


# Fake credentials of each category, put into a copy of the template.
_FAKE_TELEGRAM_TOKEN = "123456789:" + "fake" + "A" * 31
_FAKE_LONG_TOKEN = "fake-" + "Z" * 45
_FAKE_PASSWORD_URL = "postgresql://user:fake-pw@localhost:5432/db"


@pytest.mark.parametrize(
    ("old", "new", "secret", "assignment"),
    [
        (
            "TELEGRAM_BOT_TOKEN=\n",
            f"TELEGRAM_BOT_TOKEN={_FAKE_TELEGRAM_TOKEN}\n",
            _FAKE_TELEGRAM_TOKEN,
            True,
        ),
        ("TUNNEL_TOKEN=\n", f"TUNNEL_TOKEN = {_FAKE_LONG_TOKEN}\n", _FAKE_LONG_TOKEN, True),
        (
            "# TEST_DATABASE_URL=\n",
            f"#TEST_DATABASE_URL={_FAKE_PASSWORD_URL}\n",
            _FAKE_PASSWORD_URL,
            True,
        ),
        # On the first line: pytest shows only the start of a long argument, so a value
        # there would appear if a helper frame were not hidden.
        ("", f"TUNNEL_TOKEN={_FAKE_LONG_TOKEN}\n", _FAKE_LONG_TOKEN, True),
        # In free text, not in an assignment: only the credential check sees it.
        (
            "TUNNEL_TOKEN=\n",
            f"TUNNEL_TOKEN=\n# for example {_FAKE_LONG_TOKEN}\n",
            _FAKE_LONG_TOKEN,
            False,
        ),
    ],
    ids=["telegram token", "long token", "url with password", "first line", "token in a comment"],
)
def test_credential_failures_never_show_the_value(
    old: str, new: str, secret: str, assignment: bool
) -> None:
    report = _credential_failure_report(old, new)
    assert "credential-like content in .env.example" in report
    assert secret not in report
    assert "fake" not in report
    # The inventory reports an assignment too, without the value either.
    problems = _inventory_problems(_mutated_template(old, new))
    assert bool(problems) is assignment
    assert not any("fake" in problem for problem in problems)
