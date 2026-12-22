"""Static checks of the integration runner and of migration 0003.

Nothing here runs PowerShell, Alembic or PostgreSQL: the script is read as text and the
migration as a Python syntax tree. What only a run can show is in the script's notes.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
SCRIPT = BACKEND / "tests" / "integration" / "run_travelpayouts_budget.ps1"
MIGRATION = BACKEND / "migrations" / "versions" / "0003_create_travelpayouts_budget.py"
SOURCE = SCRIPT.read_text("utf-8")
CODE = "\n".join(
    line
    for line in re.sub(r"<#.*?#>", "", SOURCE, flags=re.S).splitlines()
    if not line.lstrip().startswith("#")
)


# --- run_travelpayouts_budget.ps1 -------------------------------------------------------


def test_strict_error_handling() -> None:
    assert "Set-StrictMode -Version Latest" in CODE
    assert "$ErrorActionPreference = 'Stop'" in CODE
    assert re.search(r"trap \{.*?exit \$ExitUsage", CODE, re.S)  # unexpected → stop


def test_parameters_cannot_select_another_database_role_or_host() -> None:
    """Exactly the paired database and role, case-sensitive."""
    assert (
        "[ValidateSet('travel_assistant_budget_test', IgnoreCase = $false)][string]$Database"
        in CODE
    )
    assert "[Parameter(Mandatory = $true)][ValidateSet('ta_budget_test', IgnoreCase = $false)]" in (
        CODE
    )
    assert "[ValidateSet('127.0.0.1', 'localhost')][string]$HostName" in CODE
    assert "[ValidateRange(1, 65535)][int]$Port" in CODE


def test_the_pair_matches_the_guard_allowlist() -> None:
    """The Data API runner accepts only its own pair; the Partner Links pair
    belongs to ``run_links_budget.ps1`` alone."""
    from tests.integration.guard import ALLOWED_TEST_DATABASES

    assert ALLOWED_TEST_DATABASES["travel_assistant_budget_test"] == "ta_budget_test"
    assert "ValidateSet('travel_assistant_budget_test', IgnoreCase = $false)" in CODE
    assert "ValidateSet('ta_budget_test', IgnoreCase = $false)" in CODE
    assert "travel_assistant_links_tmp" not in CODE and "ta_links_tmp" not in CODE


@pytest.mark.parametrize("old", ["'travel_assistant_test'", "'ta_test'", "travel_assistant_app"])
def test_the_former_database_and_role_are_not_accepted(old: str) -> None:
    assert old not in SOURCE


def test_every_native_call_is_followed_by_its_exit_code() -> None:
    calls = [m.start() for m in re.finditer(r"^[ \t]*& \$python ", CODE, re.M)]
    assert len(calls) == 3  # preflight before, pytest, preflight after
    for start in calls:
        following = CODE[start:].splitlines()[1]
        assert re.match(r"\s*\$\w+ = \$LASTEXITCODE$", following), following


def test_preflight_failure_stops_before_tests() -> None:
    before = CODE.index("preflight before")
    pytest_call = CODE.index("-m pytest")
    branch = CODE[before:pytest_call]
    assert "if ($beforeExit -ne 0)" in branch and "else {" in branch
    assert "return" not in CODE.split("function Resolve-ExitCode")[0].split("try {")[-1]


def test_postflight_always_runs_after_the_tests() -> None:
    tests_part = CODE[CODE.index("-m pytest") :]
    assert tests_part.index("$testsExit = $LASTEXITCODE") < tests_part.index("preflight after")
    # no condition between the tests and the postflight
    between = tests_part[: tests_part.index("preflight after")]
    assert "if (" not in between


@pytest.mark.parametrize(
    ("tests_exit", "after_exit", "expected"),
    [
        (0, 0, "$ExitPassed"),
        (1, 0, "$ExitTestsFailed"),
        (3, 0, "$ExitRefused"),
        (0, 3, "$ExitCleanupFailed"),
        (1, 3, "$ExitCleanupFailed"),
    ],
)
def test_exit_code_order(tests_exit: int, after_exit: int, expected: str) -> None:
    """``Resolve-ExitCode`` (read as text): cleanup failure first, then a guard refusal,
    then failed tests; success only when both are 0."""
    body = CODE[CODE.index("function Resolve-ExitCode") :].split("\n}\n", 1)[0]
    branches = re.findall(r"if \((.*?)\) \{.*?return (\$\w+)", body, re.S)
    final = re.findall(r"return (\$\w+)\s*$", body)[-1]
    env = {"$AfterExit": after_exit, "$TestsExit": tests_exit}
    result = final
    for condition, code in branches:
        left, op, right = condition.split()
        value = env[left]
        if (op == "-ne" and value != int(right)) or (op == "-eq" and value == int(right)):
            result = code
            break
    assert result == expected
    assert "$ExitPassed = 0" in CODE and "$ExitTestsFailed = 1" in CODE
    assert "$ExitRefused = 3" in CODE and "$ExitCleanupFailed = 4" in CODE


def test_script_ends_with_the_computed_exit_code() -> None:
    assert CODE.rstrip().endswith("exit $exitCode")
    assert "$exitCode = $ExitRefused" in CODE  # the default if nothing ran


def test_password_only_through_pgpass() -> None:
    assert "Test-Path Env:PGPASSWORD" in CODE
    assert "$env:PGPASSWORD" not in CODE
    assert "readable by other users" in CODE  # the pgpass ACL check
    url_line = next(line for line in CODE.splitlines() if "$env:TEST_DATABASE_URL =" in line)
    assert url_line.strip() == (
        '$env:TEST_DATABASE_URL = "postgresql://$Role@${HostName}:$Port/$Database"'
    )
    assert ":$Password" not in CODE and "password" not in url_line.lower()


def test_libpq_overrides_are_removed_and_restored() -> None:
    for name in (
        "PGHOST",
        "PGHOSTADDR",
        "PGPORT",
        "PGDATABASE",
        "PGUSER",
        "PGSERVICE",
        "PGSERVICEFILE",
        "PGOPTIONS",
    ):
        assert f"'{name}'" in CODE, name
    finally_block = CODE[CODE.index("finally {") :]
    assert 'Remove-Item -LiteralPath "Env:$name"' in finally_block
    assert 'Set-Item -LiteralPath "Env:$name" -Value $saved[$name]' in finally_block
    assert "Pop-Location" in finally_block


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
        "$env:DATABASE_URL",
        "Env:DATABASE_URL",
        "alembic",
        "psql",
        "DROP ",
        "createdb",
        "dropdb",
        "Write-Output $env",
        "Write-Host $env",
        "Get-Content",
    ],
)
def test_script_never(forbidden: str) -> None:
    assert forbidden.lower() not in CODE.lower(), forbidden


def test_the_application_database_url_is_never_set_or_read() -> None:
    assert not re.search(r"(?<!TEST_)DATABASE_URL", CODE)


def test_only_the_travelpayouts_integration_file_is_run() -> None:
    assert "-m pytest tests/integration/test_travelpayouts_budget_postgres.py" in CODE
    assert CODE.count("-m pytest") == 1


# --- migration 0003 (syntax tree only; Alembic is not run) ------------------------------


def _calls(function: str) -> list[tuple[str, list[str]]]:
    tree = ast.parse(MIGRATION.read_text("utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == function)
    found: list[tuple[str, list[str]]] = []
    for call in node.body:
        assert isinstance(call, ast.Expr) and isinstance(call.value, ast.Call)
        func = call.value.func
        assert isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
        assert func.value.id == "op"
        literals = [a.value for a in call.value.args if isinstance(a, ast.Constant)]
        literals += [
            k.value.value for k in call.value.keywords if isinstance(k.value, ast.Constant)
        ]
        found.append((func.attr, [str(v) for v in literals]))
    return found


def test_migration_revision_chain() -> None:
    tree = ast.parse(MIGRATION.read_text("utf-8"))
    values = {
        n.target.id: n.value.value
        for n in tree.body
        if isinstance(n, ast.AnnAssign)
        and isinstance(n.target, ast.Name)
        and isinstance(n.value, ast.Constant)
    }
    assert values["revision"] == "0003" and values["down_revision"] == "0002"


def test_migration_upgrade_only_creates_the_budget_tables() -> None:
    assert _calls("upgrade") == [
        ("create_table", ["travelpayouts_request_log"]),
        (
            "create_index",
            ["ix_travelpayouts_request_log_requested_at", "travelpayouts_request_log", "False"],
        ),
        ("create_table", ["travelpayouts_pause"]),
    ]


def test_migration_downgrade_drops_exactly_what_upgrade_created() -> None:
    assert _calls("downgrade") == [
        ("drop_table", ["travelpayouts_pause"]),
        ("drop_index", ["ix_travelpayouts_request_log_requested_at", "travelpayouts_request_log"]),
        ("drop_table", ["travelpayouts_request_log"]),
    ]


def test_migration_touches_no_existing_table_or_data() -> None:
    source = MIGRATION.read_text("utf-8")
    for forbidden in (
        "op.execute",
        "bulk_insert",
        "alter_",
        "rename",
        "batch_alter",
        '"users"',
        '"ojp_request_log"',
        "DELETE",
        "UPDATE",
        "INSERT",
        "TRUNCATE",
    ):
        assert forbidden not in source, forbidden


def test_the_script_clears_every_override_the_guard_refuses() -> None:
    """Guard.py refuses a run if any libpq override is set; the script removes
    all of them for the run (and restores them in ``finally``)."""
    from tests.integration.guard import LIBPQ_OVERRIDES

    listed = CODE[CODE.index("$libpqVariables = @(") :].split(")", 1)[0]
    for name in LIBPQ_OVERRIDES:
        assert f"'{name}'" in listed, name
    removal = CODE.index("foreach ($name in $libpqVariables + $ownVariables)")
    assert removal < CODE.index("preflight before")
