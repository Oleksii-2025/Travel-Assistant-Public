"""The only database the Partner Links budget integration test may use.

``refusal`` decides from the environment alone — no connection, no SQL — whether
``tests/integration/test_links_budget_postgres.py`` may run. The module calls it at import
time and stops the whole pytest run with ``pytest.exit`` if it refuses, i.e. during
collection: before the integration ``conftest`` opens its read-only guard connection,
before any fixture, migration or test. It demands, on top of the general guard rules 1–3
and 6 (``guard.check_configuration`` and ``guard.check_libpq_environment``):

* the database name is EXACTLY ``LINKS_DATABASE`` (``travel_assistant_links_tmp``) — the
  Data API test database ``travel_assistant_budget_test``, the former
  ``travel_assistant_test`` and the application database are all refused;
* the role is EXACTLY ``LINKS_ROLE`` (``ta_links_tmp``), the role paired with it in
  ``guard.ALLOWED_TEST_DATABASES``;
* ``TEST_DATABASE_DISPOSABLE`` repeats that name.

Messages name the rule only, never a URL, host, user or password.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final
from urllib.parse import urlsplit

from tests.integration.guard import (
    ALLOWED_TEST_DATABASES,
    NotDisposableError,
    check_configuration,
    check_libpq_environment,
)

LINKS_DATABASE: Final = "travel_assistant_links_tmp"
LINKS_ROLE: Final = "ta_links_tmp"


def refusal(
    test_url: str | None,
    confirmation: str | None,
    app_url: str | None,
    environ: Mapping[str, str],
) -> str | None:
    """``None`` if the Partner Links test may run on ``test_url``, else the reason."""
    if ALLOWED_TEST_DATABASES.get(LINKS_DATABASE) != LINKS_ROLE:
        return "the Partner Links test database is not paired with its role in the guard"
    try:
        check_libpq_environment(environ)
        name = check_configuration(test_url, confirmation, app_url)
    except NotDisposableError as exc:
        return str(exc)
    if name != LINKS_DATABASE:
        return f"the Partner Links budget test runs only on {LINKS_DATABASE}"
    assert test_url is not None  # check_configuration refuses an empty URL
    if urlsplit(test_url).username != LINKS_ROLE:
        return "the Partner Links budget test runs only as its paired role"
    return None
