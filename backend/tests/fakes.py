"""Clearly fake values used to prove that secrets never leak into responses or logs."""

from datetime import UTC, datetime

FAKE_SECRETS: dict[str, str] = {
    "telegram_bot_token": "fake-telegram-token-for-tests-0001",
    "telegram_webhook_secret": "fake-webhook-secret-for-tests-0006",
    "travelpayouts_api_token": "fake-travelpayouts-token-for-tests-0002",
    "session_signing_key": "fake-session-signing-key-for-tests-000000000003",
    "outbound_signing_key": "fake-outbound-signing-key-for-tests-00000000004",
    "database_url": "postgresql://user:fake-db-password-0005@localhost/db",
    "ojp_api_key": "fake-ojp-api-key-for-tests-0021",
}

FAKE_OJP_REQUESTOR_REF = "fake-requestor_test"

FAKE_MARKER = "fake-marker-0007"
FAKE_DB_PASSWORD = "fake-db-password-0005"


class FakeBudget:
    """Test-only ``RequestBudget``: counts acquisitions, or raises a prepared error.

    Proves call order (budget before send) in unit tests; the real shared budget is
    ``PostgresOjpBudget`` (tests/integration/test_ojp_budget_postgres.py).
    """

    def __init__(self, error: Exception | None = None) -> None:
        self.acquired = 0
        self.error = error

    async def acquire(self) -> None:
        if self.error is not None:
            raise self.error
        self.acquired += 1


FAKE_BUDGET_NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


class FakeFlightsBudget:
    """Test-only ``FlightsRequestBudget``: counts acquisitions and records the
    pauses after a 429 (the seconds ``pause_seconds`` gives with the fixed clock ``now``;
    the hints received in ``hints``), or raises a prepared error.

    Proves call order (budget before send, pause after 429) in unit tests; the real shared
    budget is ``PostgresTravelpayoutsBudget``
    (tests/integration/test_travelpayouts_budget_postgres.py).
    """

    def __init__(
        self,
        error: Exception | None = None,
        pause_error: Exception | None = None,
        now: datetime = FAKE_BUDGET_NOW,
    ) -> None:
        self.acquired = 0
        self.pauses: list[int] = []
        self.hints: list[tuple[object, object]] = []
        self.error = error
        self.pause_error = pause_error
        self.now = now

    async def acquire(self) -> None:
        if self.error is not None:
            raise self.error
        self.acquired += 1

    async def pause(self, retry_after: object, rate_limit_reset: object = None) -> int:
        from app.modules.flights.budget import pause_seconds

        self.hints.append((retry_after, rate_limit_reset))
        seconds = pause_seconds(retry_after, self.now, rate_limit_reset)  # type: ignore[arg-type]
        self.pauses.append(seconds)
        if self.pause_error is not None:
            raise self.pause_error
        return seconds
