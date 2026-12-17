"""Read-only checks of the disposable test database, before and after integration tests.

    python -m tests.integration.preflight before   # nothing is changed, exit 0 if safe
    python -m tests.integration.preflight after    # what the tests left: must be clean

Every rule of ``guard.py`` (exact allowed database→role pair, ``TEST_DATABASE_DISPOSABLE``,
no password or query parameters in the URL, loopback host, not the application database,
the database owned by exactly its paired role, only the project's tables, no other schema,
no user rows, no extension but plpgsql and no foreign data wrapper/server, an ordinary
role without dangerous rights or other databases, no libpq environment override, the
real server address loopback and matching the URL). "after" also demands that nothing but
an empty ``alembic_version`` is left (the tests end with ``alembic downgrade base``); a
failed cleanup is reported, never hidden. The session is read-only
(``default_transaction_read_only=on``) and runs SELECTs only; no migration, DDL or DML.
Settings and ``.env`` are not used: only the two ``TEST_*`` variables and ``DATABASE_URL``
of the environment (for rule 3).

Output never contains a URL, host, user name or password — only the database name, which
is one of the allowed test names. Exit codes: 0 safe, 3 refused, 2 usage.
"""

from __future__ import annotations

import os
import sys

from tests.integration.guard import (
    DISPOSABLE_ENV,
    DatabaseFacts,
    NotDisposableError,
    inspect_database,
    verify_database,
)


def _inspect(test_url: str) -> DatabaseFacts:
    """A read-only session (``READ_ONLY_CONNECT_ARGS``) running ``read_facts`` SELECTs."""
    return inspect_database(test_url)


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in {"before", "after"}:
        print("usage: python -m tests.integration.preflight before|after", file=sys.stderr)
        return 2
    try:
        facts = verify_database(
            os.environ.get("TEST_DATABASE_URL"),
            os.environ.get(DISPOSABLE_ENV),
            os.environ.get("DATABASE_URL"),
            os.environ,
            inspect=_inspect,
            after=argv[0] == "after",
        )
    except NotDisposableError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    except Exception as exc:  # noqa: BLE001 - class name only, never the URL
        print(f"REFUSED: cannot check the test database ({type(exc).__name__})", file=sys.stderr)
        return 3
    tables = ", ".join(facts.tables) or "none"
    print(f"OK ({argv[0]}): database {facts.current_name}, ordinary role, tables: {tables}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
