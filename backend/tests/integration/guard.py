"""Refuse to run destructive integration tests on anything but a disposable database. The
integration tests DROP and recreate the schema (``alembic downgrade base``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final
from urllib.parse import urlsplit

DISPOSABLE_ENV: Final = "TEST_DATABASE_DISPOSABLE"
KNOWN_TABLES: Final = frozenset({"alembic_version", "users", "ojp_request_log"})
_TEST_NAME: Final = re.compile(r"[A-Za-z0-9_]+_test")


class NotDisposableError(RuntimeError):
    """The database is not proven disposable; the message names the rule only."""


def database_name(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        raise NotDisposableError("TEST_DATABASE_URL is not a valid URL") from None
    if not parts.scheme.startswith("postgresql"):
        raise NotDisposableError("TEST_DATABASE_URL must be a PostgreSQL URL")
    return parts.path.lstrip("/")


def _target(url: str) -> tuple[str, int | None, str]:
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        port = None
    return ((parts.hostname or "").lower(), port or 5432, parts.path.lstrip("/"))


def check_configuration(test_url: str | None, confirmation: str | None, app_url: str | None) -> str:
    """The test database name, or ``NotDisposableError`` (rules 1–3)."""
    if not test_url:
        raise NotDisposableError("TEST_DATABASE_URL is not set")
    name = database_name(test_url)
    if not _TEST_NAME.fullmatch(name):
        raise NotDisposableError("the test database name must end in '_test'")
    if confirmation != name:
        raise NotDisposableError(f"{DISPOSABLE_ENV} must repeat the test database name")
    if app_url and _target(app_url) == _target(test_url):
        raise NotDisposableError("TEST_DATABASE_URL must not be the application database")
    return name


def check_contents(
    expected_name: str, current_name: str, tables: Iterable[str], user_rows: int
) -> None:
    if current_name != expected_name:
        raise NotDisposableError("connected to a different database than configured")
    unknown = set(tables) - KNOWN_TABLES
    if unknown:
        raise NotDisposableError("the test database holds tables of something else")
    if user_rows:
        raise NotDisposableError("the test database holds user data")
