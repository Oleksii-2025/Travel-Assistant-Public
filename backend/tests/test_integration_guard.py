"""The guard that keeps destructive integration tests off real databases (no database)."""

from __future__ import annotations

import pytest

from tests.integration.guard import (
    KNOWN_TABLES,
    NotDisposableError,
    check_configuration,
    check_contents,
)

TEST_URL = "postgresql://tester:fake-pw-0031@localhost:5433/travel_assistant_test"
APP_URL = "postgresql://app:fake-pw-0032@localhost:5432/travel_assistant"


def test_disposable_database_is_accepted() -> None:
    assert check_configuration(TEST_URL, "travel_assistant_test", APP_URL) == (
        "travel_assistant_test"
    )
    assert check_configuration(TEST_URL, "travel_assistant_test", None) == "travel_assistant_test"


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
            "travel_assistant_test",
            "postgresql://a:b@LOCALHOST:5433/travel_assistant_test",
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
