"""Clearly fake values used to prove that secrets never leak into responses or logs."""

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
