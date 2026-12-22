"""The guard that keeps destructive integration tests off real databases (no database)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.integration.guard import (
    _FACTS_SQL,
    ALLOWED_TEST_DATABASES,
    KNOWN_TABLES,
    LIBPQ_OVERRIDES,
    READ_ONLY_CONNECT_ARGS,
    DatabaseFacts,
    NotDisposableError,
    check_configuration,
    check_contents,
    check_facts,
    check_role,
)

DB = "travel_assistant_budget_test"
ROLE = "ta_budget_test"
PG = f"postgresql://{ROLE}"
TEST_URL = f"{PG}@localhost:5433/{DB}"  # password: pgpass


@pytest.fixture(autouse=True)
def _never_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test here may open a database connection: every inspector refuses loudly."""
    from tests.integration import alembic_guard, guard, preflight

    def refuse(_: str) -> DatabaseFacts:  # pragma: no cover - reached only by a bug
        raise AssertionError("a guard unit test tried to connect to a database")

    monkeypatch.setattr(guard, "inspect_database", refuse)
    monkeypatch.setattr(alembic_guard, "_inspect", refuse)
    monkeypatch.setattr(preflight, "_inspect", refuse)


APP_URL = "postgresql://app:fake-pw-0032@localhost:5432/travel_assistant"


def test_disposable_database_is_accepted() -> None:
    assert check_configuration(TEST_URL, "travel_assistant_budget_test", APP_URL) == (
        "travel_assistant_budget_test"
    )
    assert check_configuration(TEST_URL, DB, None) == DB


@pytest.mark.parametrize(
    ("test_url", "confirmation", "app_url"),
    [
        (None, "x_test", None),
        ("", "x_test", None),
        ("mysql://u:p@localhost/x_test", "x_test", None),
        ("postgresql://u:p@localhost/travel_assistant", "travel_assistant", None),
        ("postgresql://u:p@localhost/test", "test", None),
        ("postgresql://u:p@localhost/test_data", "test_data", None),
        ("postgresql://u:p@localhost/", "", None),
        (TEST_URL, None, None),
        (TEST_URL, "1", None),
        (TEST_URL, "travel_assistant", None),
        (TEST_URL, "TRAVEL_ASSISTANT_TEST", None),
        # The application database itself, even under another user or password.
        (
            TEST_URL,
            "travel_assistant_budget_test",
            "postgresql://a:b@LOCALHOST:5433/travel_assistant_budget_test",
        ),
    ],
)
def test_anything_else_is_refused_without_echo(
    test_url: str | None, confirmation: str | None, app_url: str | None
) -> None:
    with pytest.raises(NotDisposableError) as caught:
        check_configuration(test_url, confirmation, app_url)
    message = str(caught.value)
    assert "fake-pw" not in message and "localhost" not in message and "://" not in message


def test_contents_of_a_disposable_database() -> None:
    check_contents("x_test", "x_test", [], 0)
    check_contents("x_test", "x_test", sorted(KNOWN_TABLES), 0)


@pytest.mark.parametrize(
    ("current", "tables", "users"),
    [
        ("other_test", [], 0),  # connected somewhere else
        ("x_test", ["users", "orders"], 0),  # tables of another application
        ("x_test", ["users"], 1),  # real user rows
    ],
)
def test_contents_that_are_refused(current: str, tables: list[str], users: int) -> None:
    with pytest.raises(NotDisposableError):
        check_contents("x_test", current, tables, users)


def test_an_ordinary_role_is_accepted() -> None:
    check_role(False)


@pytest.mark.parametrize("is_superuser", [True, None, "f", 0])
def test_a_superuser_or_unknown_role_is_refused(is_superuser: object) -> None:
    with pytest.raises(NotDisposableError) as caught:
        check_role(is_superuser)
    assert str(caught.value) == "the test role must not be a superuser"


# --- exact name, URL shape, role rights, read-only facts ----------------------

LOCAL = "postgresql://ta_budget_test@127.0.0.1:5432"


def test_only_the_exact_allowed_test_database() -> None:
    assert dict(ALLOWED_TEST_DATABASES) == {
        "travel_assistant_budget_test": "ta_budget_test",
        "travel_assistant_links_tmp": "ta_links_tmp",
    }
    with pytest.raises(TypeError):  # read-only: no test can add a database at run time
        ALLOWED_TEST_DATABASES["other_test"] = "x"  # type: ignore[index]
    assert check_configuration(f"{LOCAL}/{DB}", DB, None)


@pytest.mark.parametrize(
    "name",
    [
        "travel_assistant",  # an application-like name
        "travel_assistant_test",  # the former test database (holds data)
        "travel_assistant_app",
        "travel_assistant_8",
        "x_test",  # ends in _test but is not allowed
        "other_test",
        "travel_assistant_budget_test2",
        "travel_assistant_budget_test_test",
        "travel_assistant_links_tmp2",
        "travel_assistant_links",
        "Travel_Assistant_Links_Tmp",
        "Travel_Assistant_Test",
        "postgres",
        "template1",
    ],
)
def test_any_other_database_name_is_refused(name: str) -> None:
    with pytest.raises(NotDisposableError, match="not an allowed test database"):
        check_configuration(f"{LOCAL}/{name}", name, None)


@pytest.mark.parametrize(
    ("url", "message"),
    [
        (f"{PG}:fake-pw-0041@127.0.0.1/{DB}", "password"),
        ("postgresql://ta_budget_test:@127.0.0.1/travel_assistant_budget_test", "password"),
        (f"{PG}@127.0.0.1/{DB}?dbname=other", "query"),
        (f"{PG}@127.0.0.1/{DB}?host=db.example", "query"),
        (f"{PG}@127.0.0.1/{DB}?options=-c%20x", "query"),
        (f"{PG}@127.0.0.1/{DB}?service=prod", "query"),
        ("postgresql://ta_budget_test@127.0.0.1/travel_assistant_budget_test#x", "query"),
        ("postgresql://ta_budget_test@db.example.org/travel_assistant_budget_test", "loopback"),
        ("postgresql://ta_budget_test@10.0.0.5:5432/travel_assistant_budget_test", "loopback"),
        (f"{PG}@127.0.0.1,db.example/{DB}", "loopback"),
        ("postgresql://ta_budget_test@/travel_assistant_budget_test", "loopback"),
        ("postgresql://127.0.0.1/travel_assistant_budget_test", "role"),
        ("postgresql://ta_budget_test@127.0.0.1:99999/travel_assistant_budget_test", "valid URL"),
        ("mysql://ta_test@127.0.0.1/travel_assistant_budget_test", "PostgreSQL"),
        ("postgresql+asyncpg://ta_test@127.0.0.1/travel_assistant_budget_test", "PostgreSQL"),
    ],
)
def test_unsafe_url_shapes_are_refused_without_echo(url: str, message: str) -> None:
    with pytest.raises(NotDisposableError, match=message) as caught:
        check_configuration(url, "travel_assistant_budget_test", None)
    text = str(caught.value)
    assert "fake-pw" not in text and "ta_budget_test" not in text and "://" not in text
    assert "example" not in text and "127.0.0.1" not in text


@pytest.mark.parametrize(
    "app_url",
    [
        f"{PG}@127.0.0.1:5432/{DB}",  # the same target
        "postgresql://app@db.internal:6543/travel_assistant_budget_test",  # the same name elsewhere
    ],
)
def test_the_application_database_url_is_refused(app_url: str) -> None:
    with pytest.raises(NotDisposableError, match="application database"):
        check_configuration(f"{LOCAL}/{DB}", DB, app_url)


def facts(**changes: object) -> DatabaseFacts:
    values: dict[str, object] = {
        "current_name": "travel_assistant_budget_test",
        "current_role": "ta_budget_test",
        "owns_database": True,
        "server_addr": "127.0.0.1",
        "tables": ("alembic_version",),
        "other_schemas": (),
        "extensions": ("plpgsql",),
        "foreign_objects": 0,
        "user_rows": 0,
        "version_rows": 0,
        "superuser": False,
        "dangerous_role": False,
        "writes_all_data": False,
        "server_file_roles": False,
        "other_databases_owned": 0,
    }
    values.update(changes)
    return DatabaseFacts(**values)  # type: ignore[arg-type]


def test_clean_facts_pass_before_and_after() -> None:
    check_facts("travel_assistant_budget_test", facts())
    check_facts("travel_assistant_budget_test", facts(), after=True)
    check_facts("travel_assistant_budget_test", facts(tables=()), after=True)
    check_facts(DB, facts(tables=tuple(sorted(KNOWN_TABLES)), version_rows=1))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"current_name": "other_db"}, "different database"),
        ({"tables": ("alembic_version", "orders")}, "tables of something else"),
        ({"other_schemas": ("app",)}, "schemas of something else"),
        ({"tables": ("users",), "user_rows": 1}, "user data"),
        ({"superuser": True}, "superuser"),
        ({"superuser": None}, "superuser"),
        ({"dangerous_role": True}, "CREATEDB, CREATEROLE"),
        ({"dangerous_role": None}, "CREATEDB, CREATEROLE"),
        ({"writes_all_data": True}, "pg_write_all_data"),
        ({"writes_all_data": None}, "pg_write_all_data"),
        ({"other_databases_owned": 1}, "own any other database"),
    ],
)
def test_unsafe_facts_are_refused(changes: dict[str, object], message: str) -> None:
    with pytest.raises(NotDisposableError, match=message):
        check_facts("travel_assistant_budget_test", facts(**changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"tables": ("alembic_version", "travelpayouts_pause")},  # a table left behind
        {"tables": ("alembic_version", "users")},
        {"version_rows": 1},  # a migration version left behind
    ],
)
def test_after_a_run_anything_left_is_a_failed_cleanup(changes: dict[str, object]) -> None:
    check_facts("travel_assistant_budget_test", facts(**changes))  # fine before a run
    with pytest.raises(NotDisposableError, match="left behind"):
        check_facts("travel_assistant_budget_test", facts(**changes), after=True)


def test_guard_queries_are_read_only() -> None:
    """Every statement the guard sends is a single SELECT, in a read-only session."""
    assert READ_ONLY_CONNECT_ARGS == {"options": "-c default_transaction_read_only=on"}
    for key, sql in _FACTS_SQL.items():
        normalized = " ".join(sql.split()).upper()
        assert normalized.startswith("SELECT "), key
        assert ";" not in sql, key
        for word in (
            "INSERT",
            "UPDATE",
            "DELETE",
            "DROP",
            "CREATE",
            "ALTER",
            "TRUNCATE",
            "GRANT",
            "REVOKE",
            "SET ",
            "COPY",
            "DO ",
        ):
            assert f" {word}" not in f" {normalized}", (key, word)


class _Recorder:
    """A connection stand-in that answers the guard's SELECTs from a table."""

    def __init__(self, answers: dict[str, object], tables: list[str]) -> None:
        self.answers = answers
        self.tables = tables
        self.sent: list[str] = []

    def execute(self, statement: object) -> _Recorder._Result:
        sql = str(statement)
        self.sent.append(sql)
        key = next(k for k, v in _FACTS_SQL.items() if v == sql)
        if key == "tables":
            return self._Result(self.tables)
        if key == "schemas":
            return self._Result([])
        if key == "extensions":
            return self._Result(["plpgsql"])
        return self._Result([self.answers[key]])

    class _Result:
        def __init__(self, rows: list[object]) -> None:
            self.rows = rows

        def scalar_one_or_none(self) -> object:
            return self.rows[0] if self.rows else None

        def scalars(self) -> list[object]:
            return self.rows


def test_read_facts_sends_only_the_guard_selects() -> None:
    from tests.integration.guard import read_facts

    connection = _Recorder(
        {
            "current": "travel_assistant_budget_test",
            "role": "ta_budget_test",
            "owner": True,
            "server_addr": "127.0.0.1",
            "file_roles": False,
            "foreign": 0,
            "superuser": False,
            "dangerous": False,
            "write_all": False,
            "owned": 0,
            "users": 0,
            "versions": 0,
        },
        ["alembic_version", "users"],
    )
    result = read_facts(connection)
    assert result == facts(tables=("alembic_version", "users"))
    assert set(connection.sent) <= set(_FACTS_SQL.values())
    assert set(connection.sent) == set(_FACTS_SQL.values())  # every check is asked for


# --- tests/integration/preflight.py (no database: the connection is replaced) ----------

GOOD_URL = "postgresql://ta_budget_test@127.0.0.1:5432/travel_assistant_budget_test"


@pytest.fixture
def test_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setenv("TEST_DATABASE_URL", GOOD_URL)
    monkeypatch.setenv("TEST_DATABASE_DISPOSABLE", "travel_assistant_budget_test")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    for name in LIBPQ_OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_preflight_usage() -> None:
    from tests.integration import preflight

    assert preflight.main([]) == 2 and preflight.main(["drop"]) == 2
    assert preflight.main(["before", "after"]) == 2


@pytest.mark.parametrize(
    ("url", "confirmation"),
    [
        (None, None),
        ("postgresql://ta_budget_test@127.0.0.1:1/travel_assistant", "travel_assistant"),
        ("postgresql://ta_budget_test@127.0.0.1:1/x_test", "x_test"),  # not the allowed name
        (f"{PG}@127.0.0.1:1/{DB}", None),  # no explicit opt-in
        ("postgresql://ta_budget_test@127.0.0.1:1/travel_assistant_budget_test", "other_test"),
        (f"{PG}:fake-pw-0042@127.0.0.1:1/{DB}", DB),
        (f"{PG}@127.0.0.1:1/{DB}?dbname=x", DB),
        (f"{PG}@db.example:1/{DB}", DB),
    ],
)
def test_preflight_refuses_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    url: str | None,
    confirmation: str | None,
) -> None:
    from tests.integration import preflight

    def no_connection(_: str) -> None:  # pragma: no cover - must not be reached
        raise AssertionError("preflight connected although the configuration is refused")

    monkeypatch.setattr(preflight, "_inspect", no_connection)
    for name, value in (("TEST_DATABASE_URL", url), ("TEST_DATABASE_DISPOSABLE", confirmation)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    for name in LIBPQ_OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    assert preflight.main(["before"]) == 3
    output = capsys.readouterr()
    assert "REFUSED" in output.err and "://" not in output.err + output.out
    assert "fake-pw" not in output.err + output.out


def test_preflight_refuses_the_application_database_of_the_environment(
    test_env: pytest.MonkeyPatch,
) -> None:
    from tests.integration import preflight

    test_env.setenv("DATABASE_URL", GOOD_URL)
    test_env.setattr(preflight, "_inspect", lambda _: facts())
    assert preflight.main(["before"]) == 3


@pytest.mark.parametrize(
    ("changes", "before", "after"),
    [
        ({}, 0, 0),
        ({"tables": ()}, 0, 0),
        ({"tables": ("alembic_version", "travelpayouts_pause")}, 0, 3),  # failed cleanup
        ({"version_rows": 1}, 0, 3),
        ({"tables": ("users",), "user_rows": 2}, 3, 3),  # user data
        ({"current_name": "other"}, 3, 3),
        ({"superuser": True}, 3, 3),
        ({"dangerous_role": True}, 3, 3),
        ({"writes_all_data": True}, 3, 3),
        ({"other_databases_owned": 2}, 3, 3),
        ({"other_schemas": ("x",)}, 3, 3),
    ],
)
def test_preflight_before_and_after(
    test_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changes: dict[str, object],
    before: int,
    after: int,
) -> None:
    from tests.integration import preflight

    test_env.setattr(preflight, "_inspect", lambda _: facts(**changes))
    assert preflight.main(["before"]) == before
    assert preflight.main(["after"]) == after
    output = capsys.readouterr()
    assert "://" not in output.out + output.err and "ta_budget_test" not in output.out + output.err


def test_preflight_reports_a_connection_failure_by_class_only(
    test_env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from sqlalchemy.exc import OperationalError

    from tests.integration import preflight

    def down(_: str) -> DatabaseFacts:
        raise OperationalError(f"connect {GOOD_URL}", {}, Exception("refused"))

    test_env.setattr(preflight, "_inspect", down)
    assert preflight.main(["after"]) == 3
    output = capsys.readouterr()
    assert "OperationalError" in output.err and "://" not in output.err


def test_preflight_never_loads_settings_or_env_file() -> None:
    """The preflight uses only the environment variables named in its notes: no
    application settings (so no ``.env``), no Alembic, no write statement."""
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).parent / "integration" / "preflight.py").read_text("utf-8"))
    modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    modules |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not {m for m in modules if m and (m.startswith("alembic") or m == "app.core.config")}
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    names |= {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert not names & {"get_settings", "load_settings", "Settings", "command", "text"}
    assert "inspect_database" in names and "verify_database" in names


# --- exact database→role pair, owner, extensions, shared Alembic guard ------


@pytest.mark.parametrize(
    ("role", "name"),
    [
        ("ta_test", DB),  # the old role on the new database
        (ROLE, "travel_assistant_test"),  # the new role on the old database
        ("ta_test", "travel_assistant_test"),  # the old pair
        (ROLE, "travel_assistant_app"),
        ("postgres", DB),
        ("TA_BUDGET_TEST", DB),  # role names are case-sensitive
        ("ta_budget_test2", DB),
        ("ta%5Fbudget_test", DB),  # percent-encoded: not the exact name
    ],
)
def test_wrong_database_and_role_pairs_are_refused_without_echo(role: str, name: str) -> None:
    with pytest.raises(NotDisposableError) as caught:
        check_configuration(f"postgresql://{role}@127.0.0.1:5432/{name}", name, None)
    text = str(caught.value)
    assert role not in text and "://" not in text
    assert "not an allowed test database" in text or "not the role paired" in text


def test_the_exact_pair_is_accepted() -> None:
    assert check_configuration(f"postgresql://{ROLE}@127.0.0.1:5432/{DB}", DB, None) == DB
    assert check_configuration(f"postgresql://{ROLE}@localhost/{DB}", DB, None) == DB


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"current_role": "ta_test"}, "another role"),
        ({"current_role": "postgres"}, "another role"),
        ({"owns_database": False}, "owned by its test role"),  # a foreign owner
        ({"owns_database": None}, "owned by its test role"),  # unknown
        ({"extensions": ("plpgsql", "dblink")}, "extensions"),
        ({"extensions": ("plpgsql", "postgres_fdw")}, "extensions"),
        ({"extensions": ("pgcrypto",)}, "extensions"),
        ({"foreign_objects": 1}, "foreign data wrappers"),
    ],
)
def test_f1c_unsafe_facts_are_refused(changes: dict[str, object], message: str) -> None:
    with pytest.raises(NotDisposableError, match=message):
        check_facts(DB, facts(**changes))
    with pytest.raises(NotDisposableError, match=message):
        check_facts(DB, facts(**changes), after=True)


def test_no_extension_at_all_is_fine() -> None:
    check_facts(DB, facts(extensions=()))


@pytest.mark.parametrize("name", ["travel_assistant_test", "travel_assistant_app", "x_test"])
def test_facts_of_a_database_outside_the_allowlist_are_refused(name: str) -> None:
    with pytest.raises(NotDisposableError, match="not an allowed test database"):
        check_facts(name, facts(current_name=name))


def test_f1c_guard_queries() -> None:
    """Owner: exactly the current role (not mere membership); CREATEDB counts as
    dangerous; extensions and foreign data wrappers/servers are read."""
    assert "d.datdba = r.oid" in _FACTS_SQL["owner"]
    assert "pg_has_role" not in _FACTS_SQL["owner"]
    assert "current_database()" in _FACTS_SQL["owner"]
    assert _FACTS_SQL["role"] == "SELECT current_user"
    assert "rolcreatedb" in _FACTS_SQL["dangerous"]
    assert "pg_extension" in _FACTS_SQL["extensions"]
    assert "pg_foreign_data_wrapper" in _FACTS_SQL["foreign"]
    assert "pg_foreign_server" in _FACTS_SQL["foreign"]


@pytest.mark.parametrize(
    ("changes", "before"),
    [
        ({"current_role": "ta_test"}, 3),
        ({"owns_database": False}, 3),
        ({"extensions": ("plpgsql", "dblink")}, 3),
        ({"foreign_objects": 2}, 3),
    ],
)
def test_preflight_refuses_f1c_facts(
    test_env: pytest.MonkeyPatch, changes: dict[str, object], before: int
) -> None:
    from tests.integration import preflight

    test_env.setattr(preflight, "_inspect", lambda _: facts(**changes))
    assert preflight.main(["before"]) == before
    assert preflight.main(["after"]) == before


# --- libpq environment, real server address, server-file roles ----------

APPROVED_LIBPQ_OVERRIDES = (
    "PGHOSTADDR",
    "PGHOST",
    "PGPORT",
    "PGDATABASE",
    "PGUSER",
    "PGSERVICE",
    "PGSERVICEFILE",
    "PGOPTIONS",
    "PGTARGETSESSIONATTRS",
)


def test_libpq_overrides_are_exactly_the_approved_list() -> None:
    assert LIBPQ_OVERRIDES == APPROVED_LIBPQ_OVERRIDES


@pytest.mark.parametrize("name", APPROVED_LIBPQ_OVERRIDES)
def test_each_libpq_override_is_refused_by_name_only(name: str) -> None:
    from tests.integration.guard import check_libpq_environment

    with pytest.raises(NotDisposableError) as caught:
        check_libpq_environment({name: "fake-secret-value-0051"})
    text = str(caught.value)
    assert name in text and "fake-secret" not in text


def test_an_environment_without_overrides_passes() -> None:
    from tests.integration.guard import check_libpq_environment

    check_libpq_environment({"PGPASSFILE": "C:/x/pgpass.conf", "PATH": "x", "PGSSLMODE": "x"})
    check_libpq_environment({})


@pytest.mark.parametrize("name", APPROVED_LIBPQ_OVERRIDES)
def test_preflight_refuses_each_libpq_override_before_connecting(
    test_env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    from tests.integration import preflight

    calls: list[str] = []
    test_env.setattr(preflight, "_inspect", lambda url: calls.append(url) or facts())
    test_env.setenv(name, "fake-secret-value-0052")
    assert preflight.main(["before"]) == 3
    assert calls == []  # refused before any connection
    output = capsys.readouterr()
    assert name in output.err and "fake-secret" not in output.err + output.out


@pytest.mark.parametrize(
    ("host", "address"),
    [
        ("127.0.0.1", "127.0.0.1"),
        ("localhost", "127.0.0.1"),
        ("localhost", "::1"),
        ("[::1]", "::1"),
    ],
)
def test_the_loopback_server_address_of_the_url_is_accepted(host: str, address: str) -> None:
    check_facts(DB, facts(server_addr=address), test_url=f"{PG}@{host}:5432/{DB}")


@pytest.mark.parametrize(
    ("host", "address"),
    [
        ("127.0.0.1", None),  # unknown or a Unix socket
        ("127.0.0.1", ""),
        ("127.0.0.1", "::1"),  # loopback, but not the URL's address
        ("[::1]", "127.0.0.1"),
        ("127.0.0.1", "10.0.0.5"),
        ("127.0.0.1", "192.168.1.20"),
        ("localhost", "203.0.113.7"),
        ("127.0.0.1", "127.0.0.2"),  # only the exact loopback addresses
        ("127.0.0.1", "::ffff:127.0.0.1"),
        ("127.0.0.1", "0.0.0.0"),  # noqa: S104 - a refused value; nothing binds
        ("localhost", "fe80::1"),
        ("localhost", "0.0.0.0"),  # noqa: S104 - a refused value; nothing binds
        ("localhost", None),
    ],
)
def test_a_null_or_non_local_server_address_is_refused(host: str, address: str | None) -> None:
    url = f"{PG}@{host}:5432/{DB}"
    with pytest.raises(NotDisposableError, match="loopback address"):
        check_facts(DB, facts(server_addr=address), test_url=url)
    with pytest.raises(NotDisposableError, match="loopback address"):
        check_facts(DB, facts(server_addr=address), test_url=url, during_run=True)


def test_server_addresses_are_exactly_loopback_per_url_host() -> None:
    from tests.integration.guard import SERVER_ADDRESSES

    assert {host: set(addresses) for host, addresses in SERVER_ADDRESSES.items()} == {
        "127.0.0.1": {"127.0.0.1"},
        "::1": {"::1"},
        "localhost": {"127.0.0.1", "::1"},
    }


@pytest.mark.parametrize("address", [None, "10.0.0.5", "127.0.0.2"])
def test_without_a_url_only_loopback_addresses_pass(address: str | None) -> None:
    check_facts(DB, facts(server_addr="::1"))
    with pytest.raises(NotDisposableError, match="loopback address"):
        check_facts(DB, facts(server_addr=address))


@pytest.mark.parametrize("address", [None, "10.0.0.5", "::1"])
def test_preflight_refuses_a_server_address_other_than_the_urls(
    test_env: pytest.MonkeyPatch, address: str | None
) -> None:
    from tests.integration import preflight

    test_env.setattr(preflight, "_inspect", lambda _: facts(server_addr=address))
    assert preflight.main(["before"]) == 3  # GOOD_URL names 127.0.0.1
    assert preflight.main(["after"]) == 3


@pytest.mark.parametrize("member", [True, None])
def test_server_file_role_membership_is_refused(member: object) -> None:
    with pytest.raises(NotDisposableError, match="pg_execute_server_program"):
        check_facts(DB, facts(server_file_roles=member))
    with pytest.raises(NotDisposableError, match="pg_read_server_files"):
        check_facts(DB, facts(server_file_roles=member), during_run=True)


def test_server_file_roles_query_counts_indirect_membership() -> None:
    """``pg_has_role(..., 'MEMBER')`` is true for direct and indirect membership, whether
    or not INHERIT is set (PostgreSQL documentation); nothing filters on INHERIT."""
    sql = _FACTS_SQL["file_roles"]
    for role in ("pg_read_server_files", "pg_write_server_files", "pg_execute_server_program"):
        assert f"'{role}'" in sql
    assert "pg_has_role(current_user, r.oid, 'MEMBER')" in sql
    assert "rolinherit" not in sql and "USAGE" not in sql
    assert "pg_has_role(current_user, r.oid, 'MEMBER')" in _FACTS_SQL["dangerous"]
    assert _FACTS_SQL["server_addr"] == "SELECT host(inet_server_addr())"


def test_during_a_run_only_the_tests_own_user_rows_are_tolerated() -> None:
    written = facts(tables=tuple(sorted(KNOWN_TABLES)), user_rows=5, version_rows=1)
    check_facts(DB, written, during_run=True)
    with pytest.raises(NotDisposableError, match="user data"):
        check_facts(DB, written)
    for unsafe in (
        {"current_role": "ta_test"},
        {"owns_database": False},
        {"tables": ("users", "orders")},
        {"extensions": ("dblink",)},
        {"server_file_roles": True},
    ):
        with pytest.raises(NotDisposableError):
            check_facts(DB, facts(**unsafe), during_run=True)


def test_verify_database_checks_environment_and_url_before_connecting() -> None:
    from tests.integration.guard import verify_database

    calls: list[str] = []

    def inspect(url: str) -> DatabaseFacts:
        calls.append(url)
        return facts()

    for environ, url, confirmation in (
        ({"PGHOSTADDR": "fake-0053"}, GOOD_URL, DB),
        ({}, GOOD_URL.replace(DB, "travel_assistant_test"), "travel_assistant_test"),
        ({}, GOOD_URL, None),
    ):
        with pytest.raises(NotDisposableError):
            verify_database(url, confirmation, None, environ, inspect=inspect)
    assert calls == []
    assert verify_database(GOOD_URL, DB, None, {}, inspect=inspect) == facts()
    assert calls == [GOOD_URL]
    with pytest.raises(NotDisposableError, match="loopback address"):
        verify_database(GOOD_URL, DB, None, {}, inspect=lambda _: facts(server_addr="::1"))


# --- the shared Alembic guard (tests/integration/alembic_guard.py) ----------------------


class _Commands:
    """Stands in for ``alembic.command``: records instead of migrating."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def upgrade(self, _config: object, revision: str) -> None:
        self.calls.append(("upgrade", revision))

    def downgrade(self, _config: object, revision: str) -> None:
        self.calls.append(("downgrade", revision))


@pytest.fixture
def alembic_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    from app.core.config import get_settings
    from tests.integration import alembic_guard

    monkeypatch.setattr(alembic_guard, "_verified", {})
    monkeypatch.setattr(alembic_guard, "_inspect", lambda _: facts())
    monkeypatch.setattr(alembic_guard, "command", _Commands())
    monkeypatch.setenv("TEST_DATABASE_URL", GOOD_URL)
    monkeypatch.setenv("TEST_DATABASE_DISPOSABLE", DB)
    monkeypatch.setenv("DATABASE_URL", GOOD_URL)  # as the alembic_config fixture sets it
    for name in LIBPQ_OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


def _refused(call: object = None) -> str:
    from tests.integration.alembic_guard import guarded_alembic_config

    with pytest.raises(pytest.exit.Exception) as caught:
        (call or guarded_alembic_config)()  # type: ignore[operator]
    assert caught.value.returncode == 3
    message = str(caught.value)
    assert "://" not in message and "fake-" not in message and "ta_test" not in message
    return message


def _must_pass(call: Any) -> Any:
    """A refusal here is a failed test, not a stopped session."""
    try:
        return call()
    except pytest.exit.Exception as exc:
        pytest.fail(f"refused although everything is safe: {exc}")


def _ready() -> Any:
    from tests.integration.alembic_guard import guarded_alembic_config, mark_verified

    mark_verified(GOOD_URL, None)
    return _must_pass(guarded_alembic_config)


def _calls() -> list[tuple[str, str]]:
    from tests.integration import alembic_guard

    return alembic_guard.command.calls  # type: ignore[attr-defined,no-any-return]


def test_alembic_config_after_the_session_check(alembic_env: pytest.MonkeyPatch) -> None:
    from tests.integration.alembic_guard import VERIFIED_URL

    config = _ready()
    assert config.attributes["configure_logger"] is False
    assert config.attributes[VERIFIED_URL] == GOOD_URL
    assert config.config_file_name.endswith("alembic.ini")


def test_every_migration_repeats_the_full_check(alembic_env: pytest.MonkeyPatch) -> None:
    from tests.integration import alembic_guard

    checked: list[str] = []
    alembic_env.setattr(alembic_guard, "_inspect", lambda url: checked.append(url) or facts())
    config = _ready()
    _must_pass(lambda: alembic_guard.downgrade(config, "base"))
    _must_pass(lambda: alembic_guard.upgrade(config, "head"))
    _must_pass(lambda: alembic_guard.downgrade(config, "base"))
    assert _calls() == [("downgrade", "base"), ("upgrade", "head"), ("downgrade", "base")]
    assert checked == [GOOD_URL] * 4  # the config, then once before each migration


def test_a_migration_between_tests_tolerates_their_user_rows(
    alembic_env: pytest.MonkeyPatch,
) -> None:
    from tests.integration import alembic_guard

    config = _ready()
    written = facts(tables=tuple(sorted(KNOWN_TABLES)), user_rows=2, version_rows=1)
    alembic_env.setattr(alembic_guard, "_inspect", lambda _: written)
    _must_pass(lambda: alembic_guard.downgrade(config, "base"))
    assert _calls() == [("downgrade", "base")]


def test_alembic_refused_without_the_session_check(alembic_env: pytest.MonkeyPatch) -> None:
    assert "not checked in this session" in _refused()


def test_alembic_refused_for_another_url_than_the_checked_one(
    alembic_env: pytest.MonkeyPatch,
) -> None:
    from tests.integration.alembic_guard import mark_verified

    mark_verified(GOOD_URL.replace("5432", "5433"))
    assert "not checked in this session" in _refused()


def test_alembic_refused_when_settings_point_elsewhere(alembic_env: pytest.MonkeyPatch) -> None:
    from app.core.config import get_settings
    from tests.integration.alembic_guard import mark_verified

    mark_verified(GOOD_URL)
    alembic_env.setenv("DATABASE_URL", "postgresql://app@127.0.0.1:5432/travel_assistant_app")
    get_settings.cache_clear()
    assert "would not use the test database" in _refused()


def test_alembic_refused_when_settings_read_env_file(alembic_env: pytest.MonkeyPatch) -> None:
    from app.core.config import Settings
    from tests.integration.alembic_guard import mark_verified

    mark_verified(GOOD_URL)
    alembic_env.setitem(Settings.model_config, "env_file", ".env")
    assert "would not use the test database" in _refused()


@pytest.mark.parametrize(
    ("url", "confirmation"),
    [
        ("postgresql://ta_test@127.0.0.1:5432/travel_assistant_test", "travel_assistant_test"),
        ("postgresql://ta_test@127.0.0.1:5432/travel_assistant_budget_test", DB),
        ("postgresql://ta_budget_test@127.0.0.1:5432/travel_assistant_app", "travel_assistant_app"),
        (GOOD_URL, None),
    ],
)
def test_alembic_refused_for_any_configuration_the_guard_refuses(
    alembic_env: pytest.MonkeyPatch, url: str, confirmation: str | None
) -> None:
    from tests.integration.alembic_guard import mark_verified

    alembic_env.setenv("TEST_DATABASE_URL", url)
    alembic_env.setenv("DATABASE_URL", url)
    if confirmation is None:
        alembic_env.delenv("TEST_DATABASE_DISPOSABLE")
    else:
        alembic_env.setenv("TEST_DATABASE_DISPOSABLE", confirmation)
    mark_verified(url)  # even a (wrongly) marked URL is refused
    _refused()


def test_a_config_not_made_by_the_guard_is_refused(alembic_env: pytest.MonkeyPatch) -> None:
    from alembic.config import Config

    from tests.integration import alembic_guard

    _ready()
    foreign = Config()
    for migrate in (alembic_guard.upgrade, alembic_guard.downgrade):
        assert "not made for the checked" in _refused(lambda m=migrate: m(foreign, "head"))
    assert _calls() == []


def _change_url(env: pytest.MonkeyPatch) -> None:
    from app.core.config import get_settings

    moved = GOOD_URL.replace("5432", "5433")
    env.setenv("TEST_DATABASE_URL", moved)
    env.setenv("DATABASE_URL", moved)
    get_settings.cache_clear()


def _change_settings(env: pytest.MonkeyPatch) -> None:
    from app.core.config import get_settings

    env.setenv("DATABASE_URL", "postgresql://app@127.0.0.1:5432/travel_assistant_app")
    get_settings.cache_clear()


def _facts_become(**changes: object) -> Any:
    def change(env: pytest.MonkeyPatch) -> None:
        from tests.integration import alembic_guard

        env.setattr(alembic_guard, "_inspect", lambda _: facts(**changes))

    return change


def _connection_fails(env: pytest.MonkeyPatch) -> None:
    from sqlalchemy.exc import OperationalError

    from tests.integration import alembic_guard

    def down(_: str) -> DatabaseFacts:
        raise OperationalError(f"connect {GOOD_URL}", {}, Exception("refused"))

    env.setattr(alembic_guard, "_inspect", down)


CHANGES_AFTER_THE_CHECK = {
    "url moved": (_change_url, "not checked in this session"),
    "settings moved": (_change_settings, "would not use the test database"),
    "opt-in removed": (lambda env: env.delenv("TEST_DATABASE_DISPOSABLE"), "repeat"),
    "server address null": (_facts_become(server_addr=None), "loopback address"),
    "server address remote": (_facts_become(server_addr="10.0.0.5"), "loopback address"),
    "server address other loopback": (_facts_become(server_addr="::1"), "loopback address"),
    "another database": (_facts_become(current_name="travel_assistant_app"), "different"),
    "another role": (_facts_become(current_role="ta_test"), "another role"),
    "foreign owner": (_facts_become(owns_database=False), "owned by its test role"),
    "server file role": (_facts_become(server_file_roles=True), "pg_write_server_files"),
    "dblink": (_facts_become(extensions=("plpgsql", "dblink")), "extensions"),
    "superuser": (_facts_become(superuser=True), "superuser"),
    "connection fails": (_connection_fails, "cannot check the test database (OperationalError)"),
}
for _name in APPROVED_LIBPQ_OVERRIDES:
    CHANGES_AFTER_THE_CHECK[f"{_name} set"] = (
        lambda env, n=_name: env.setenv(n, "fake-secret-value-0054"),
        _name,
    )


@pytest.mark.parametrize("migration", ["upgrade", "downgrade"])
@pytest.mark.parametrize("change", sorted(CHANGES_AFTER_THE_CHECK))
def test_a_change_between_the_check_and_a_migration_is_refused(
    alembic_env: pytest.MonkeyPatch, migration: str, change: str
) -> None:
    from tests.integration import alembic_guard

    config = _ready()
    apply, expected = CHANGES_AFTER_THE_CHECK[change]
    apply(alembic_env)
    migrate = getattr(alembic_guard, migration)
    assert expected in _refused(lambda: migrate(config, "head"))
    assert _calls() == []  # Alembic was never called


# --- static: no integration module reaches Alembic or another database by itself --------

INTEGRATION = Path(__file__).parent / "integration"
MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def test_integration_modules_get_alembic_only_from_the_guarded_fixture() -> None:
    modules = sorted(INTEGRATION.glob("test_*.py"))
    assert len(modules) >= 4
    for module in modules:
        source = module.read_text("utf-8")
        assert "Config(" not in source, module.name
        assert "alembic.ini" not in source, module.name
        assert 'setenv("DATABASE_URL"' not in source, module.name
        assert "get_settings.cache_clear" not in source, module.name
        assert "from alembic import command" not in source, module.name
        assert "command." not in source, module.name
        if "downgrade(" in source or "upgrade(" in source:
            assert "from tests.integration.alembic_guard import downgrade, upgrade" in source
            assert "alembic_config: Config" in source, module.name
            for line in source.splitlines():
                if line.strip().startswith(("downgrade(", "upgrade(")):
                    assert "(config," in line, (module.name, line)


def test_only_the_alembic_guard_builds_an_alembic_config() -> None:
    builders = [
        path.name for path in INTEGRATION.glob("*.py") if "Config(str(" in path.read_text("utf-8")
    ]
    assert builders == ["alembic_guard.py"]
    users = [p.name for p in INTEGRATION.glob("*.py") if "alembic import command" in p.read_text()]
    assert users == ["alembic_guard.py"]
    conftest = (INTEGRATION / "conftest.py").read_text("utf-8")
    assert "return guarded_alembic_config()" in conftest
    # The session check marks the URL only after every check has passed.
    fixture = conftest[conftest.index("def _disposable_database_only") :]
    fixture = fixture[: fixture.index("def alembic_config")]
    assert fixture.index("verify_database(") < fixture.index("mark_verified(test_url")
    assert fixture.index("except Exception") < fixture.index("mark_verified(test_url, app_url)")


@pytest.mark.parametrize(
    "forbidden",
    [
        "dblink",
        "postgres_fdw",
        "_fdw",
        "foreign data wrapper",
        "create server",
        "user mapping",
        "import foreign schema",
        "create extension",
        "create database",
        "drop database",
        "\\connect",
        "set role",
        "set session authorization",
    ],
)
def test_migrations_never_reach_another_database(forbidden: str) -> None:
    files = [*sorted((MIGRATIONS / "versions").glob("*.py")), MIGRATIONS / "env.py"]
    assert len(files) >= 4
    for path in files:
        assert forbidden not in path.read_text("utf-8").lower(), (path.name, forbidden)
