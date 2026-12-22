"""The Partner Links integration test refuses every database but its own.

No PostgreSQL, no Alembic, no integration test is run: ``links_target.refusal`` is a pure
function, and the integration module is only IMPORTED here with a prepared environment —
its import-time check must stop it (``pytest.exit``) before anything could connect. The
guard's connection function is replaced by one that fails the test if it is ever called.
"""

from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path

import pytest

from tests.integration import guard
from tests.integration.links_target import LINKS_DATABASE, LINKS_ROLE, refusal

MODULE = "tests.integration.test_links_budget_postgres"
SOURCE = Path(__file__).parent / "integration" / "test_links_budget_postgres.py"
GOOD_URL = f"postgresql://{LINKS_ROLE}@127.0.0.1:5432/{LINKS_DATABASE}"


def test_the_pair_is_fixed() -> None:
    assert (LINKS_DATABASE, LINKS_ROLE) == ("travel_assistant_links_tmp", "ta_links_tmp")
    assert guard.ALLOWED_TEST_DATABASES[LINKS_DATABASE] == LINKS_ROLE


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
def test_the_temporary_links_database_is_accepted(host: str) -> None:
    url = f"postgresql://{LINKS_ROLE}@{host}:5432/{LINKS_DATABASE}"
    assert refusal(url, LINKS_DATABASE, None, {}) is None


@pytest.mark.parametrize(
    ("url", "confirmation", "reason"),
    [
        # the Data API test database with its own, valid pair: still refused here
        (
            "postgresql://ta_budget_test@127.0.0.1/travel_assistant_budget_test",
            "travel_assistant_budget_test",
            "runs only on travel_assistant_links_tmp",
        ),
        # the former test database
        (
            "postgresql://ta_links_tmp@127.0.0.1/travel_assistant_test",
            "travel_assistant_test",
            "not an allowed test database",
        ),
        # application-like names
        (
            "postgresql://ta_links_tmp@127.0.0.1/travel_assistant",
            "travel_assistant",
            "not an allowed test database",
        ),
        ("postgresql://ta_links_tmp@127.0.0.1/postgres", "postgres", "not an allowed"),
        # near misses of the name
        (
            "postgresql://ta_links_tmp@127.0.0.1/travel_assistant_links_tmp2",
            "travel_assistant_links_tmp2",
            "not an allowed test database",
        ),
        (
            "postgresql://ta_links_tmp@127.0.0.1/Travel_Assistant_Links_Tmp",
            "Travel_Assistant_Links_Tmp",
            "not an allowed test database",
        ),
        # the right database, the wrong role
        (
            "postgresql://ta_budget_test@127.0.0.1/travel_assistant_links_tmp",
            LINKS_DATABASE,
            "role paired",
        ),
        # missing or different confirmation
        (GOOD_URL, None, "must repeat"),
        (GOOD_URL, "travel_assistant_budget_test", "must repeat"),
        # URL shape
        (
            "postgresql://ta_links_tmp:fake-pw@127.0.0.1/travel_assistant_links_tmp",
            LINKS_DATABASE,
            "password",
        ),
        (
            "postgresql://ta_links_tmp@db.example.org/travel_assistant_links_tmp",
            LINKS_DATABASE,
            "loopback",
        ),
        (
            "postgresql://ta_links_tmp@127.0.0.1/travel_assistant_links_tmp?host=elsewhere",
            LINKS_DATABASE,
            "query",
        ),
        (None, LINKS_DATABASE, "not set"),
        ("", LINKS_DATABASE, "not set"),
    ],
)
def test_every_other_target_is_refused(
    url: str | None, confirmation: str | None, reason: str
) -> None:
    message = refusal(url, confirmation, None, {})
    assert message is not None and reason in message
    assert "://" not in message and "fake-pw" not in message and "@" not in message


def test_the_application_database_is_refused() -> None:
    assert refusal(GOOD_URL, LINKS_DATABASE, GOOD_URL, {}) is not None
    other_host_same_name = "postgresql://app@db.internal:6543/travel_assistant_links_tmp"
    assert refusal(GOOD_URL, LINKS_DATABASE, other_host_same_name, {}) is not None


@pytest.mark.parametrize("variable", guard.LIBPQ_OVERRIDES)
def test_libpq_overrides_are_refused(variable: str) -> None:
    message = refusal(GOOD_URL, LINKS_DATABASE, None, {variable: "x"})
    assert message is not None and variable in message


# --- the integration module stops at import, before any connection -------------------------


def _import_with(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> object:
    for name in ("TEST_DATABASE_URL", guard.DISPOSABLE_ENV, "DATABASE_URL", *guard.LIBPQ_OVERRIDES):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    def no_connection(*_: object, **__: object) -> None:
        raise AssertionError("a connection was attempted")

    monkeypatch.setattr(guard, "inspect_database", no_connection)
    monkeypatch.delitem(sys.modules, MODULE, raising=False)
    try:
        return importlib.import_module(MODULE)
    finally:
        sys.modules.pop(MODULE, None)


@pytest.mark.parametrize(
    "env",
    [
        {
            "TEST_DATABASE_URL": "postgresql://ta_budget_test@127.0.0.1/travel_assistant_budget_test",
            guard.DISPOSABLE_ENV: "travel_assistant_budget_test",
        },
        {
            "TEST_DATABASE_URL": "postgresql://ta_links_tmp@127.0.0.1/travel_assistant_test",
            guard.DISPOSABLE_ENV: "travel_assistant_test",
        },
        {"TEST_DATABASE_URL": GOOD_URL},  # no confirmation
        {"TEST_DATABASE_URL": GOOD_URL, guard.DISPOSABLE_ENV: LINKS_DATABASE, "PGHOST": "x"},
    ],
)
def test_the_integration_module_exits_at_import_when_refused(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    with pytest.raises(pytest.exit.Exception) as stopped:
        _import_with(monkeypatch, env)
    assert stopped.value.returncode == 3
    assert "Partner Links integration test refused" in str(stopped.value)
    assert "://" not in str(stopped.value)


def test_the_integration_module_skips_without_a_url(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(pytest.skip.Exception):
        _import_with(monkeypatch, {})


def test_the_accepted_target_imports_without_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _import_with(
        monkeypatch, {"TEST_DATABASE_URL": GOOD_URL, guard.DISPOSABLE_ENV: LINKS_DATABASE}
    )
    assert module._REFUSED is None  # type: ignore[attr-defined]


def test_the_check_comes_before_anything_that_could_connect() -> None:
    """Module level: imports, the skip, then the refusal check and exit — every function,
    fixture and constant comes after it; no module-level call touches a database."""
    tree = ast.parse(SOURCE.read_text("utf-8"))
    body = [n for n in tree.body if not isinstance(n, ast.Import | ast.ImportFrom)]
    kinds = [type(n).__name__ for n in body]
    exit_at = next(
        i
        for i, n in enumerate(body)
        if isinstance(n, ast.If)
        and "pytest.exit" in ast.unparse(n)
        and "_REFUSED" in ast.unparse(n)
    )
    refusal_at = next(
        i for i, n in enumerate(body) if isinstance(n, ast.Assign) and "refusal(" in ast.unparse(n)
    )
    assert refusal_at == exit_at - 1
    before = body[:refusal_at]
    assert all(isinstance(n, ast.Expr | ast.Assign | ast.If) for n in before), kinds
    assert not [n for n in body[:exit_at] if isinstance(n, ast.FunctionDef)]
    for node in body[: exit_at + 1]:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue  # the module docstring
        code = ast.unparse(node)
        for forbidden in ("create_engine", "Database", "connect", "text(", "_database("):
            assert forbidden not in code, (forbidden, code)


def test_the_integration_module_uses_only_test_database_url() -> None:
    code = SOURCE.read_text("utf-8")
    assert "_env_file=None" in code  # .env is never read
    assert 'os.environ.get("DATABASE_URL")' in code  # only to refuse it (rule 3)
    assert code.count("database_url=TEST_DATABASE_URL") == 1
    assert "to_sqlalchemy_url(TEST_DATABASE_URL)" in code
    for forbidden in ("travel_assistant_test", "travel_assistant_budget_test", "get_settings()"):
        assert forbidden not in code


def _function(tree: ast.Module, name: str) -> ast.FunctionDef:
    return next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)


def test_worker_processes_are_started_without_database_url() -> None:
    """The alembic_config fixture sets DATABASE_URL to the test URL; a spawned worker
    re-imports the integration module, whose refusal (rule 3) would stop it. Every
    ``.start()`` therefore sits inside one ``monkeypatch.context()`` that first removes
    DATABASE_URL, which is restored right after; the worker itself checks it is absent."""
    tree = ast.parse(SOURCE.read_text("utf-8"))
    test = _function(tree, "test_parallel_processes_never_exceed_the_limit")
    starts = [
        n
        for n in ast.walk(test)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "start"
    ]
    blocks = [
        n
        for n in ast.walk(test)
        if isinstance(n, ast.With)
        and any(ast.unparse(item.context_expr) == "monkeypatch.context()" for item in n.items)
    ]
    assert len(blocks) == 1 and starts
    block = blocks[0]
    first = block.body[0]
    assert isinstance(first, ast.Expr) and isinstance(first.value, ast.Call)
    assert isinstance(first.value.func, ast.Attribute) and first.value.func.attr == "delenv"
    assert ast.literal_eval(first.value.args[0]) == "DATABASE_URL"
    inside = {id(n) for n in ast.walk(block)}
    assert all(id(call) in inside for call in starts)  # no worker starts outside the block
    after = ast.unparse(test).split("without_app_url.delenv", 1)[1]
    assert "os.environ.get('DATABASE_URL') == TEST_DATABASE_URL" in after  # restored
    assert "os.environ.get(DISPOSABLE_ENV) == LINKS_DATABASE" in ast.unparse(test)
    worker = _function(tree, "_process_worker")
    assert "assert 'DATABASE_URL' not in os.environ" in ast.unparse(worker.body[0])
    assert "_database()" in ast.unparse(worker)  # TEST_DATABASE_URL only (see below)


def test_the_import_time_refusal_still_reads_database_url() -> None:
    """The fix is in how the workers are started, not in the refusal: rule 3 still gets
    the environment's DATABASE_URL at import, in the parent and in every worker."""
    tree = ast.parse(SOURCE.read_text("utf-8"))
    assignment = next(
        n for n in tree.body if isinstance(n, ast.Assign) and "refusal(" in ast.unparse(n)
    )
    assert "os.environ.get('DATABASE_URL')" in ast.unparse(assignment)
