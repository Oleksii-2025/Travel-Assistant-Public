"""The only way integration tests reach Alembic.

``migrations/env.py`` takes its URL from the application settings (``DATABASE_URL``).
``guarded_alembic_config`` and, again, ``upgrade`` / ``downgrade`` before EVERY migration
prove, without trusting the caller or an earlier result:

1. the integration ``conftest`` has checked exactly this ``TEST_DATABASE_URL`` in this
   session (``mark_verified``) and the config was made for exactly that URL;
2. the settings do not read ``.env`` and their ``DATABASE_URL`` is exactly that URL,
   i.e. Alembic will connect to the test database and nowhere else;
3. ``guard.verify_database`` passes again over a NEW read-only connection: no libpq
   environment override, exact database→role pair, loopback URL, the real server address
   loopback and matching, owner, extensions, role rights (``during_run``: only the rows
   the tests wrote in ``users`` are tolerated).

So a URL, setting, environment variable or server that changes after the first check is
refused before Alembic connects. Any failure stops the whole run (exit 3). Integration
modules use the ``alembic_config`` fixture and these two functions; none imports
``alembic.command`` or builds a ``Config`` (checked statically).
"""

from __future__ import annotations

import io
import os
from pathlib import Path
from typing import Final, NoReturn

import pytest
from alembic import command
from alembic.config import Config

from app.core.config import Settings, get_settings
from tests.integration.guard import (
    DISPOSABLE_ENV,
    NotDisposableError,
    inspect_database,
    verify_database,
)

BACKEND_DIR: Final = Path(__file__).resolve().parents[2]
VERIFIED_URL: Final = "tests.integration.verified_url"  # Config.attributes key
_verified: dict[str, str | None] = {}
_inspect = inspect_database  # replaced in unit tests only


def mark_verified(test_url: str, app_url: str | None = None) -> None:
    """Called by the integration conftest once its read-only checks have passed;
    ``app_url`` is the environment's ``DATABASE_URL`` before the fixture replaced it."""
    _verified.clear()
    _verified.update(url=test_url, app_url=app_url)


def _refuse(reason: str) -> NoReturn:
    pytest.exit(f"Integration tests refused: {reason}", returncode=3)


def _check_target(config: Config | None) -> str:
    test_url = os.environ.get("TEST_DATABASE_URL")
    if not test_url or _verified.get("url") != test_url:
        _refuse("the test database was not checked in this session")
    if config is not None and config.attributes.get(VERIFIED_URL) != test_url:
        _refuse("the Alembic config was not made for the checked test database")
    configured = get_settings().database_url
    if (
        Settings.model_config.get("env_file") is not None
        or configured is None
        or configured.get_secret_value() != test_url
    ):
        _refuse("Alembic would not use the test database")
    try:
        verify_database(
            test_url,
            os.environ.get(DISPOSABLE_ENV),
            _verified.get("app_url"),
            os.environ,
            inspect=_inspect,
            during_run=True,
        )
    except NotDisposableError as exc:
        _refuse(str(exc))
    except Exception as exc:  # noqa: BLE001 - class name only, never the URL
        _refuse(f"cannot check the test database ({type(exc).__name__})")
    return test_url


def guarded_alembic_config() -> Config:
    test_url = _check_target(None)
    config = Config(str(BACKEND_DIR / "alembic.ini"), stdout=io.StringIO())
    config.attributes["configure_logger"] = False
    config.attributes[VERIFIED_URL] = test_url
    return config


def upgrade(config: Config, revision: str) -> None:
    _check_target(config)
    command.upgrade(config, revision)


def downgrade(config: Config, revision: str) -> None:
    _check_target(config)
    command.downgrade(config, revision)
