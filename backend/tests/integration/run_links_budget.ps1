<#
.SYNOPSIS
  Runs the Partner Links budget integration tests on the TEMPORARY test
  database travel_assistant_links_tmp only.

.DESCRIPTION
  The PostgreSQL service must already be running
  and the database travel_assistant_links_tmp, owned by its role ta_links_tmp, must already
  exist (created by hand): this script never creates or drops a database, never starts
  or stops PostgreSQL, never reads .env and never touches any other database. It is the
  counterpart of run_travelpayouts_budget.ps1 (Data API budget) with its own database.

  Layers that keep every other database out (each one alone refuses):
    a. -Database accepts exactly "travel_assistant_links_tmp" and -Role exactly its
       paired role "ta_links_tmp" (ValidateSet, case-sensitive); -HostName only a loopback
       address. "travel_assistant_test", "travel_assistant_budget_test" and the
       application database are not accepted.
    b. The password comes only from the pgpass file: PGPASSWORD set -> refused; the pgpass
       file must not be readable by Everyone / Users / Authenticated Users.
    c. libpq environment overrides (PGHOST, PGPORT, PGDATABASE, PGUSER, PGSERVICE,
       PGSERVICEFILE, PGOPTIONS, ...) are removed for the run and restored afterwards;
       guard.py refuses the run if any of them is still set.
    d. Read-only preflight (tests/integration/preflight.py "before", guard.py rules): exact
       database->role pair, no password/query in the URL, not DATABASE_URL of the
       environment, current_database() and current_user as expected, the database owned by
       exactly that role, only the project's tables, no other schema, no user rows, no
       extension but plpgsql (no dblink / postgres_fdw), no foreign server, ordinary role
       without dangerous rights (CREATEDB included) and owning no other database.
    e. pytest runs ONLY tests/integration/test_links_budget_postgres.py. At import, before
       any connection, the module refuses any database but travel_assistant_links_tmp with
       role ta_links_tmp (tests/integration/links_target.py; pytest then stops during
       collection, exit 2 or 3, and no SQL runs). Then the integration conftest repeats
       every check before any test (exit 3), and
       every migration goes through tests/integration/alembic_guard.py, which refuses
       unless that check passed for this exact URL and Alembic's URL is exactly it.
       Physically: the paired role owns nothing outside its own database, so PostgreSQL
       itself refuses DROP/CREATE anywhere else.
    f. Read-only postflight ("after"): ALWAYS run, also after failed tests; it fails
       if anything but an empty alembic_version is left.

  Exit codes: 0 passed and clean; 3 refused before any test (nothing was run; also when
  pytest stopped during collection);
  1 tests failed (database clean); 4 cleanup check failed (tests failed or not);
  2 invalid parameters or environment.
  Nothing here prints a URL, user name or password.

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\tests\integration\run_links_budget.ps1 -PgPassFile C:\path\pgpass.conf -Role ta_links_tmp
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$PgPassFile,
    [Parameter(Mandatory = $true)][ValidateSet('ta_links_tmp', IgnoreCase = $false)][string]$Role,
    [ValidateSet('travel_assistant_links_tmp', IgnoreCase = $false)][string]$Database = 'travel_assistant_links_tmp',
    [ValidateSet('127.0.0.1', 'localhost')][string]$HostName = '127.0.0.1',
    [ValidateRange(1, 65535)][int]$Port = 5432
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$ExitPassed = 0
$ExitTestsFailed = 1
$ExitUsage = 2
$ExitRefused = 3
$ExitCleanupFailed = 4

function Stop-Run([int]$Code, [string]$Message) {
    [Console]::Error.WriteLine($Message)
    exit $Code
}

# The overall result: a failed cleanup check outranks everything (the database is not
# known to be clean); then a guard refusal inside pytest (3); then failed tests.
function Resolve-ExitCode([int]$TestsExit, [int]$AfterExit) {
    if ($AfterExit -ne 0) {
        [Console]::Error.WriteLine("Cleanup check failed (exit $AfterExit); tests exit $TestsExit.")
        return $ExitCleanupFailed
    }
    if ($TestsExit -eq 3) {
        [Console]::Error.WriteLine('The integration guard refused the database; no test ran.')
        return $ExitRefused
    }
    if ($TestsExit -eq 2) {
        [Console]::Error.WriteLine('pytest stopped during collection (target refused); no test ran.')
        return $ExitRefused
    }
    if ($TestsExit -ne 0) {
        [Console]::Error.WriteLine("Integration tests failed (exit $TestsExit); the database is clean.")
        return $ExitTestsFailed
    }
    Write-Host 'Integration tests passed; the test database is clean.'
    return $ExitPassed
}

# Any unexpected error: report its type only and stop with the usage code.
trap {
    [Console]::Error.WriteLine("Stopped: unexpected error ($($_.Exception.GetType().Name)).")
    exit $ExitUsage
}

# --- checks that need no database --------------------------------------------------
$backend = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
$python = Join-Path $backend '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    Stop-Run $ExitUsage 'Refused: backend\.venv\Scripts\python.exe not found.'
}
if (Test-Path Env:PGPASSWORD) {
    Stop-Run $ExitUsage 'Refused: PGPASSWORD is set; the password must come from the pgpass file only.'
}
if (-not (Test-Path -LiteralPath $PgPassFile -PathType Leaf)) {
    Stop-Run $ExitUsage 'Refused: pgpass file not found.'
}
$openTo = @((Get-Acl -LiteralPath $PgPassFile).Access | Where-Object {
        $_.AccessControlType -eq 'Allow' -and
        $_.IdentityReference.Value -match '(^|\\)(Everyone|Users|Authenticated Users)$'
    })
if ($openTo.Count -gt 0) {
    Stop-Run $ExitUsage 'Refused: the pgpass file is readable by other users.'
}

# libpq reads these from the environment; none may redirect the connection.
$libpqVariables = @('PGHOST', 'PGHOSTADDR', 'PGPORT', 'PGDATABASE', 'PGUSER', 'PGSERVICE',
    'PGSERVICEFILE', 'PGOPTIONS', 'PGSSLMODE', 'PGTARGETSESSIONATTRS', 'PGPASSFILE')
$ownVariables = @('TEST_DATABASE_URL', 'TEST_DATABASE_DISPOSABLE')
$saved = @{}
foreach ($name in $libpqVariables + $ownVariables) {
    $item = Get-Item -LiteralPath "Env:$name" -ErrorAction SilentlyContinue
    if ($null -ne $item) {
        $saved[$name] = $item.Value
        Remove-Item -LiteralPath "Env:$name"
    }
}

$exitCode = $ExitRefused
Push-Location -LiteralPath $backend
try {
    $env:PGPASSFILE = $PgPassFile
    $env:TEST_DATABASE_URL = "postgresql://$Role@${HostName}:$Port/$Database"
    $env:TEST_DATABASE_DISPOSABLE = $Database

    # d. preflight: any failure stops here, before pytest and before any migration.
    & $python -m tests.integration.preflight before
    $beforeExit = $LASTEXITCODE
    if ($beforeExit -ne 0) {
        [Console]::Error.WriteLine("Preflight refused (exit $beforeExit); nothing was run.")
        $exitCode = $ExitRefused
    }
    else {
        # e. the tests; whatever their result, the postflight runs.
        & $python -m pytest tests/integration/test_links_budget_postgres.py -v -p no:cacheprovider
        $testsExit = $LASTEXITCODE

        # f. postflight (read-only).
        & $python -m tests.integration.preflight after
        $afterExit = $LASTEXITCODE
        $exitCode = Resolve-ExitCode $testsExit $afterExit
    }
}
finally {
    Pop-Location
    foreach ($name in $libpqVariables + $ownVariables) {
        Remove-Item -LiteralPath "Env:$name" -ErrorAction SilentlyContinue
    }
    foreach ($name in $saved.Keys) {
        Set-Item -LiteralPath "Env:$name" -Value $saved[$name]
    }
}
exit $exitCode
