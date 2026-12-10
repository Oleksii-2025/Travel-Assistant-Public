"""Every integration test first proves the database is disposable (``guard.py``)."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, inspect, pool, text

from app.db.url import to_sqlalchemy_url
from tests.integration.guard import (
    DISPOSABLE_ENV,
    NotDisposableError,
    check_configuration,
    check_contents,
)


@pytest.fixture(scope="session", autouse=True)
def _disposable_database_only() -> Iterator[None]:
    test_url = os.environ.get("TEST_DATABASE_URL")
    if not test_url:
        yield  # every integration module skips itself without TEST_DATABASE_URL
        return
    try:
        name = check_configuration(
            test_url, os.environ.get(DISPOSABLE_ENV), os.environ.get("DATABASE_URL")
        )
        engine = create_engine(
            to_sqlalchemy_url(test_url), poolclass=pool.NullPool, hide_parameters=True
        )
        try:
            with engine.connect() as connection:
                current = connection.execute(text("SELECT current_database()")).scalar_one()
                tables = inspect(connection).get_table_names()
                users = (
                    connection.execute(text("SELECT count(*) FROM users")).scalar_one()
                    if "users" in tables
                    else 0
                )
        finally:
            engine.dispose()
        check_contents(name, current, tables, int(users))
    except NotDisposableError as exc:
        pytest.exit(f"Integration tests refused: {exc}", returncode=3)
    yield
