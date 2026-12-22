"""Refuse to run destructive integration tests on anything but a disposable database.

The integration tests DROP and recreate the schema (``alembic downgrade base``). They run
only when ALL of these hold; messages never contain URLs, user names or passwords:

1. ``TEST_DATABASE_URL`` is a plain ``postgresql`` URL (no password — that belongs in the
   pgpass file —, no query parameters such as ``?dbname=`` or ``?host=`` that could point
   the driver elsewhere, one loopback host) whose database name is EXACTLY a key of
   ``ALLOWED_TEST_DATABASES`` and whose user name is EXACTLY the role paired with it
   (one exact name);
2. ``TEST_DATABASE_DISPOSABLE`` repeats exactly that database name (explicit opt-in);
3. it is not the application database: if ``DATABASE_URL`` is set in the environment,
   neither its database name nor its host/port/name may be the same (the application's
   ``.env`` is deliberately NOT read by tests: rule 1's exact name is what keeps the
   application database out, whatever its name);
4. on connect (``read_facts``, read-only session): ``current_database()`` is that name and
   ``current_user`` its paired role; the database is OWNED by exactly that role; it holds
   no tables other than the project's own (``KNOWN_TABLES``), no other schema, no user
   rows, no extension but ``plpgsql`` (so no ``dblink`` / ``postgres_fdw``) and no foreign
   data wrapper or foreign server (nothing that reaches another database);
5. on connect: the role is not a superuser and has no dangerous rights, directly or
   through role membership (also indirect, whatever INHERIT says): CREATEDB, CREATEROLE,
   REPLICATION, BYPASSRLS, ``pg_write_all_data``, ``pg_read_server_files``,
   ``pg_write_server_files``, ``pg_execute_server_program``, or ownership of any other
   database (``check_role`` / ``check_facts``);
6. no libpq environment override is set (``LIBPQ_OVERRIDES``: ``PGHOSTADDR`` would
   send the connection elsewhere whatever the URL says; only names are reported, never
   values), and the server really answers on loopback: ``inet_server_addr()`` is
   ``127.0.0.1`` or ``::1`` and matches the URL's host (NULL is refused).

``verify_database`` applies rules 1–6 in this order (no connection before rules 1–3 and 6
pass); the integration ``conftest``, ``preflight.py`` and ``alembic_guard`` (before EVERY
``upgrade``/``downgrade``) all call it.

Why the pair matters: the paired role owns nothing but its own database, so even a
misdirected migration (``DROP TABLE`` in ``downgrade``) is refused by PostgreSQL itself in
any other database. The integration ``conftest`` (before any test), ``alembic_guard``
(before every migration) and ``preflight.py`` (before and after a run) apply these rules.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final
from urllib.parse import urlsplit

DISPOSABLE_ENV: Final = "TEST_DATABASE_DISPOSABLE"
# Exact database name -> the only role allowed on it. Adding or changing a pair is a
# reviewed code change, never a parameter. No other name is
# allowed, "travel_assistant_test" included. The second pair is the temporary
# database of the Partner Links budget test; that test module refuses every other one
# (``links_target.py``), the Data API runner still accepts only its own pair.
ALLOWED_TEST_DATABASES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "travel_assistant_budget_test": "ta_budget_test",
        "travel_assistant_links_tmp": "ta_links_tmp",
    }
)
LOOPBACK_HOSTS: Final = frozenset({"127.0.0.1", "localhost", "::1"})
# What inet_server_addr() may report for each URL host.
SERVER_ADDRESSES: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "127.0.0.1": frozenset({"127.0.0.1"}),
        "::1": frozenset({"::1"}),
        "localhost": frozenset({"127.0.0.1", "::1"}),
    }
)
# libpq reads these from the environment and they can redirect or alter a connection
# whatever TEST_DATABASE_URL says; their presence alone is refused.
LIBPQ_OVERRIDES: Final = (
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
# Predefined roles that reach the server's files or programs.
SERVER_FILE_ROLES: Final = (
    "pg_read_server_files",
    "pg_write_server_files",
    "pg_execute_server_program",
)
KNOWN_TABLES: Final = frozenset(
    {
        "alembic_version",
        "users",
        "ojp_request_log",
        "travelpayouts_request_log",  # migration 0003
        "travelpayouts_pause",  # migration 0003
        "travelpayouts_links_request_log",  # migration 0004
        "travelpayouts_links_pause",  # migration 0005
        "travelpayouts_graphql_request_log",  # migration 0006
        "travelpayouts_graphql_pause",  # migration 0006
    }
)
# plpgsql is installed in every new database; anything else (dblink, postgres_fdw, ...)
# could reach another database and is refused.
ALLOWED_EXTENSIONS: Final = frozenset({"plpgsql"})
# Opens every guard connection read-only: the checks can never change anything.
READ_ONLY_CONNECT_ARGS: Final = {"options": "-c default_transaction_read_only=on"}


class NotDisposableError(RuntimeError):
    """The database is not proven disposable; the message names the rule only."""


def database_name(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        raise NotDisposableError("TEST_DATABASE_URL is not a valid URL") from None
    if parts.scheme not in {"postgresql", "postgres", "postgresql+psycopg"}:
        raise NotDisposableError("TEST_DATABASE_URL must be a PostgreSQL URL")
    return parts.path.lstrip("/")


def _target(url: str) -> tuple[str, int | None, str]:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        parts, port = urlsplit(""), None
    return ((parts.hostname or "").lower(), port or 5432, parts.path.lstrip("/"))


def _check_url_shape(url: str) -> str:
    """The URL's user name, once the URL shape is safe."""
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError for an invalid port
    except ValueError:
        raise NotDisposableError("TEST_DATABASE_URL is not a valid URL") from None
    if parts.password is not None:
        raise NotDisposableError("TEST_DATABASE_URL must not contain a password (use pgpass)")
    if parts.query or parts.fragment:
        raise NotDisposableError("TEST_DATABASE_URL must not have query parameters")
    if "," in parts.netloc or (parts.hostname or "").lower() not in LOOPBACK_HOSTS:
        raise NotDisposableError("TEST_DATABASE_URL must name one local (loopback) host")
    if not parts.username:
        raise NotDisposableError("TEST_DATABASE_URL must name the test role")
    return parts.username


def check_libpq_environment(environ: Mapping[str, str]) -> None:
    """Rule 6 (environment part): names of present overrides only, never their values."""
    present = [name for name in LIBPQ_OVERRIDES if name in environ]
    if present:
        raise NotDisposableError(
            f"libpq environment overrides must not be set: {', '.join(present)}"
        )


def check_configuration(test_url: str | None, confirmation: str | None, app_url: str | None) -> str:
    """The test database name, or ``NotDisposableError`` (rules 1–3)."""
    if not test_url:
        raise NotDisposableError("TEST_DATABASE_URL is not set")
    name = database_name(test_url)
    role = _check_url_shape(test_url)
    if name not in ALLOWED_TEST_DATABASES:
        raise NotDisposableError("the test database is not an allowed test database")
    if role != ALLOWED_TEST_DATABASES[name]:
        raise NotDisposableError("the test role is not the role paired with the test database")
    if confirmation != name:
        raise NotDisposableError(f"{DISPOSABLE_ENV} must repeat the test database name")
    if app_url and (_target(app_url) == _target(test_url) or _target(app_url)[2] == name):
        raise NotDisposableError("TEST_DATABASE_URL must not be the application database")
    return name


def check_role(is_superuser: object) -> None:
    """Rule 5 (superuser part): the tests run as an ordinary role, never as a superuser
    (a superuser could reach other databases and roles). Unknown (``None``) is refused."""
    if is_superuser is not False:
        raise NotDisposableError("the test role must not be a superuser")


def check_contents(
    expected_name: str, current_name: str, tables: Iterable[str], user_rows: int
) -> None:
    """Rule 4 (name and tables), from what the database reports."""
    if current_name != expected_name:
        raise NotDisposableError("connected to a different database than configured")
    unknown = set(tables) - KNOWN_TABLES
    if unknown:
        raise NotDisposableError("the test database holds tables of something else")
    if user_rows:
        raise NotDisposableError("the test database holds user data")


@dataclass(frozen=True, slots=True)
class DatabaseFacts:
    """What the database reports about itself and the connected role. The only names
    kept are the database's and the role's own (both fixed in ``ALLOWED_TEST_DATABASES``);
    nothing here is ever printed except the database name and its tables."""

    current_name: str
    current_role: str
    owns_database: object  # True if current_user is exactly the owner; None = unknown
    server_addr: str | None  # host(inet_server_addr()); None for a socket or unknown
    tables: tuple[str, ...]  # schema public
    other_schemas: tuple[str, ...]  # non-system schemas besides public
    extensions: tuple[str, ...]
    foreign_objects: int  # foreign data wrappers + foreign servers
    user_rows: int
    version_rows: int  # rows of alembic_version (0 if the table is absent)
    superuser: object  # True / False / None (unknown)
    dangerous_role: object  # CREATEDB, CREATEROLE, REPLICATION or BYPASSRLS, also inherited
    writes_all_data: object  # member of pg_write_all_data
    server_file_roles: object  # member of a SERVER_FILE_ROLES role, also indirectly
    other_databases_owned: int


# Read-only statements only (tests/test_integration_guard.py checks that every one is a
# SELECT); they run in a session opened with READ_ONLY_CONNECT_ARGS.
_FACTS_SQL: Final = {
    "current": "SELECT current_database()",
    "role": "SELECT current_user",
    "owner": (
        "SELECT d.datdba = r.oid FROM pg_database d, pg_roles r "
        "WHERE d.datname = current_database() AND r.rolname = current_user"
    ),
    "server_addr": "SELECT host(inet_server_addr())",
    "superuser": "SELECT rolsuper FROM pg_roles WHERE rolname = current_user",
    "dangerous": (
        "SELECT coalesce(bool_or(r.rolsuper OR r.rolcreatedb OR r.rolcreaterole "
        "OR r.rolreplication OR r.rolbypassrls), false) FROM pg_roles r "
        "WHERE pg_has_role(current_user, r.oid, 'MEMBER')"
    ),
    "write_all": (
        "SELECT CASE WHEN to_regrole('pg_write_all_data') IS NULL THEN false "
        "ELSE pg_has_role(current_user, 'pg_write_all_data', 'MEMBER') END"
    ),
    # pg_has_role(..., 'MEMBER'): direct or indirect membership, inherited or not.
    "file_roles": (
        "SELECT coalesce(bool_or(pg_has_role(current_user, r.oid, 'MEMBER')), false) "
        "FROM pg_roles r WHERE r.rolname IN "
        "('pg_read_server_files', 'pg_write_server_files', 'pg_execute_server_program')"
    ),
    "owned": (
        "SELECT count(*) FROM pg_database d WHERE d.datname <> current_database() "
        "AND pg_has_role(current_user, d.datdba, 'MEMBER')"
    ),
    "tables": "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename",
    "schemas": (
        "SELECT nspname FROM pg_namespace WHERE nspname <> 'public' "
        "AND nspname <> 'information_schema' AND nspname NOT LIKE 'pg\\_%' ORDER BY nspname"
    ),
    "extensions": "SELECT extname FROM pg_extension ORDER BY extname",
    "foreign": (
        "SELECT (SELECT count(*) FROM pg_foreign_data_wrapper) "
        "+ (SELECT count(*) FROM pg_foreign_server)"
    ),
    "users": "SELECT count(*) FROM public.users",
    "versions": "SELECT count(*) FROM public.alembic_version",
}


def read_facts(connection: Any) -> DatabaseFacts:
    """Collect ``DatabaseFacts`` over an open SQLAlchemy connection (SELECTs only)."""
    from sqlalchemy import text

    def scalar(key: str) -> Any:
        return connection.execute(text(_FACTS_SQL[key])).scalar_one_or_none()

    def names(key: str) -> tuple[str, ...]:
        return tuple(connection.execute(text(_FACTS_SQL[key])).scalars())

    tables = names("tables")
    return DatabaseFacts(
        current_name=str(scalar("current")),
        current_role=str(scalar("role")),
        owns_database=scalar("owner"),
        server_addr=None if (addr := scalar("server_addr")) is None else str(addr),
        tables=tables,
        other_schemas=names("schemas"),
        extensions=names("extensions"),
        foreign_objects=int(scalar("foreign")),
        user_rows=int(scalar("users")) if "users" in tables else 0,
        version_rows=int(scalar("versions")) if "alembic_version" in tables else 0,
        superuser=scalar("superuser"),
        dangerous_role=scalar("dangerous"),
        writes_all_data=scalar("write_all"),
        server_file_roles=scalar("file_roles"),
        other_databases_owned=int(scalar("owned")),
    )


def check_facts(
    expected_name: str,
    facts: DatabaseFacts,
    *,
    after: bool = False,
    during_run: bool = False,
    test_url: str | None = None,
) -> None:
    """Rules 4–6 from ``facts``. ``after`` also demands a clean database (nothing but an
    empty ``alembic_version`` left by ``alembic downgrade base``). ``during_run`` (between
    tests, before a migration) tolerates only the rows the tests themselves wrote in
    ``users``; every other rule still applies. With ``test_url`` the server address must
    match its host; without it, any loopback address."""
    expected_role = ALLOWED_TEST_DATABASES.get(expected_name)
    if expected_role is None:
        raise NotDisposableError("the test database is not an allowed test database")
    check_contents(
        expected_name, facts.current_name, facts.tables, 0 if during_run else facts.user_rows
    )
    if test_url is None:
        allowed_addresses: frozenset[str] = frozenset({"127.0.0.1", "::1"})
    else:
        host = (urlsplit(test_url).hostname or "").lower()
        allowed_addresses = SERVER_ADDRESSES.get(host, frozenset())
    if facts.server_addr not in allowed_addresses:
        raise NotDisposableError("the server does not answer on the URL's loopback address")
    if facts.current_role != expected_role:
        raise NotDisposableError("connected as another role than the test database's role")
    if facts.owns_database is not True:
        raise NotDisposableError("the test database must be owned by its test role")
    if facts.other_schemas:
        raise NotDisposableError("the test database holds schemas of something else")
    if set(facts.extensions) - ALLOWED_EXTENSIONS:
        raise NotDisposableError("the test database holds extensions (only plpgsql is allowed)")
    if facts.foreign_objects != 0:
        raise NotDisposableError("the test database holds foreign data wrappers or servers")
    check_role(facts.superuser)
    if facts.dangerous_role is not False:
        raise NotDisposableError(
            "the test role must not have CREATEDB, CREATEROLE, REPLICATION or BYPASSRLS"
        )
    if facts.writes_all_data is not False:
        raise NotDisposableError("the test role must not be a member of pg_write_all_data")
    if facts.server_file_roles is not False:
        raise NotDisposableError(
            "the test role must not be a member of pg_read_server_files, "
            "pg_write_server_files or pg_execute_server_program"
        )
    if facts.other_databases_owned != 0:
        raise NotDisposableError("the test role must not own any other database")
    if after and (set(facts.tables) - {"alembic_version"} or facts.version_rows):
        raise NotDisposableError("tables or a migration version were left behind")


def inspect_database(test_url: str) -> DatabaseFacts:
    """``read_facts`` over a fresh read-only connection (no pool, parameters hidden)."""
    from sqlalchemy import create_engine, pool

    from app.db.url import to_sqlalchemy_url

    engine = create_engine(
        to_sqlalchemy_url(test_url),
        poolclass=pool.NullPool,
        hide_parameters=True,
        connect_args=READ_ONLY_CONNECT_ARGS,
    )
    try:
        with engine.connect() as connection:
            return read_facts(connection)
    finally:
        engine.dispose()


def verify_database(
    test_url: str | None,
    confirmation: str | None,
    app_url: str | None,
    environ: Mapping[str, str],
    *,
    inspect: Callable[[str], DatabaseFacts] | None = None,
    after: bool = False,
    during_run: bool = False,
) -> DatabaseFacts:
    """Rules 1–6: environment and URL first (no connection if they fail), then the
    read-only facts of the server actually reached."""
    check_libpq_environment(environ)
    name = check_configuration(test_url, confirmation, app_url)
    assert test_url is not None  # check_configuration refuses an empty URL
    facts = (inspect or inspect_database)(test_url)
    check_facts(name, facts, after=after, during_run=during_run, test_url=test_url)
    return facts
