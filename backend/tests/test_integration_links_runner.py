"""Static checks of ``run_links_budget.ps1``.

Nothing here runs PowerShell, pytest on the integration directory, Alembic or PostgreSQL:
the script is read as text. It mirrors ``run_travelpayouts_budget.ps1`` (checked in
``test_integration_runner.py``) with its own, temporary database.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.integration.links_target import LINKS_DATABASE, LINKS_ROLE

BACKEND = Path(__file__).resolve().parents[1]
SCRIPT = BACKEND / "tests" / "integration" / "run_links_budget.ps1"
SOURCE = SCRIPT.read_text("utf-8")
CODE = "\n".join(
    line
    for line in re.sub(r"<#.*?#>", "", SOURCE, flags=re.S).splitlines()
    if not line.lstrip().startswith("#")
)


def test_lf_line_endings_and_strict_mode() -> None:
    assert b"\r\n" not in SCRIPT.read_bytes()
    assert "Set-StrictMode -Version Latest" in CODE
    assert "$ErrorActionPreference = 'Stop'" in CODE
    assert re.search(r"trap \{.*?exit \$ExitUsage", CODE, re.S)


def test_parameters_accept_only_the_temporary_links_pair() -> None:
    assert (
        f"[ValidateSet('{LINKS_DATABASE}', IgnoreCase = $false)][string]$Database "
        f"= '{LINKS_DATABASE}'" in CODE
    )
    assert (
        f"[Parameter(Mandatory = $true)][ValidateSet('{LINKS_ROLE}', IgnoreCase = $false)]"
        "[string]$Role" in CODE
    )
    assert "[ValidateSet('127.0.0.1', 'localhost')][string]$HostName" in CODE
    assert CODE.count("ValidateSet(") == 3


@pytest.mark.parametrize(
    "other",
    ["travel_assistant_test", "travel_assistant_budget_test", "ta_budget_test", "ta_test"],
)
def test_no_other_database_or_role_in_the_code(other: str) -> None:
    assert other not in CODE


def test_only_the_links_integration_file_is_run() -> None:
    assert CODE.count("-m pytest") == 1
    assert (
        "-m pytest tests/integration/test_links_budget_postgres.py -v -p no:cacheprovider" in CODE
    )


def test_every_native_call_is_followed_by_its_exit_code() -> None:
    calls = [m.start() for m in re.finditer(r"^[ \t]*& \$python ", CODE, re.M)]
    assert len(calls) == 3  # preflight before, pytest, preflight after
    for start in calls:
        following = CODE[start:].splitlines()[1]
        assert re.match(r"\s*\$\w+ = \$LASTEXITCODE$", following), following


def test_preflight_failure_stops_before_tests_and_postflight_always_runs() -> None:
    before = CODE.index("preflight before")
    pytest_call = CODE.index("-m pytest")
    assert "if ($beforeExit -ne 0)" in CODE[before:pytest_call]
    tests_part = CODE[pytest_call:]
    between = tests_part[: tests_part.index("preflight after")]
    assert "$testsExit = $LASTEXITCODE" in between and "if (" not in between


@pytest.mark.parametrize(
    ("tests_exit", "after_exit", "expected"),
    [
        (0, 0, "$ExitPassed"),
        (1, 0, "$ExitTestsFailed"),
        (2, 0, "$ExitRefused"),  # stopped during collection: the import-time refusal
        (3, 0, "$ExitRefused"),
        (0, 3, "$ExitCleanupFailed"),
        (2, 3, "$ExitCleanupFailed"),
    ],
)
def test_exit_code_order(tests_exit: int, after_exit: int, expected: str) -> None:
    body = CODE[CODE.index("function Resolve-ExitCode") :].split("\n}\n", 1)[0]
    branches = re.findall(r"if \((.*?)\) \{.*?return (\$\w+)", body, re.S)
    result = re.findall(r"return (\$\w+)\s*$", body)[-1]
    env = {"$AfterExit": after_exit, "$TestsExit": tests_exit}
    for condition, code in branches:
        left, op, right = condition.split()
        value = env[left]
        if (op == "-ne" and value != int(right)) or (op == "-eq" and value == int(right)):
            result = code
            break
    assert result == expected


def test_password_only_through_pgpass_and_overrides_restored() -> None:
    assert "Test-Path Env:PGPASSWORD" in CODE and "$env:PGPASSWORD" not in CODE
    assert "readable by other users" in CODE
    url_line = next(line for line in CODE.splitlines() if "$env:TEST_DATABASE_URL =" in line)
    assert url_line.strip() == (
        '$env:TEST_DATABASE_URL = "postgresql://$Role@${HostName}:$Port/$Database"'
    )
    assert "$env:TEST_DATABASE_DISPOSABLE = $Database" in CODE
    finally_block = CODE[CODE.index("finally {") :]
    assert 'Set-Item -LiteralPath "Env:$name" -Value $saved[$name]' in finally_block
    for name in ("PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGUSER", "PGOPTIONS"):
        assert f"'{name}'" in CODE


@pytest.mark.parametrize(
    "forbidden",
    [
        "Start-Service",
        "Stop-Service",
        "Restart-Service",
        "pg_ctl",
        "net start",
        "net stop",
        ".env",
        "alembic",
        "psql",
        "DROP ",
        "CREATE ",
        "createdb",
        "dropdb",
        "Get-Content",
        "Write-Host $env",
    ],
)
def test_script_never(forbidden: str) -> None:
    assert forbidden.lower() not in CODE.lower(), forbidden


def test_the_application_database_url_is_never_set_or_read() -> None:
    assert not re.search(r"(?<!TEST_)DATABASE_URL", CODE)


def test_the_data_api_runner_is_unchanged_in_its_target() -> None:
    other = (BACKEND / "tests" / "integration" / "run_travelpayouts_budget.ps1").read_text("utf-8")
    assert "test_travelpayouts_budget_postgres.py" in other
    assert LINKS_DATABASE not in other and "test_links_budget_postgres" not in other
