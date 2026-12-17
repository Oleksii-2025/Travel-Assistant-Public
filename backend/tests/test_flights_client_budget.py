"""``TravelpayoutsClient`` and the shared request budget. No network.

* the budget is taken before anything is sent; a refusal or an unavailable budget sends
  nothing (no request reaches the mock transport);
* a 429 is not retried and makes the budget record a shared pause (``Retry-After``, else
  ``X-Rate-Limit-Reset``, bounded to 1–60 s), which every later request respects;
* a client cannot be built without a budget.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError

from app.core.config import ConfigurationError
from app.core.errors import ProviderRateLimited, ProviderUnavailable, provider_error_response
from app.modules.flights.budget import PostgresTravelpayoutsBudget
from app.modules.flights.client import TravelpayoutsClient
from tests.fakes import FAKE_DB_PASSWORD, FakeFlightsBudget
from tests.test_flights_budget import FakePostgres, FakeSession
from tests.test_flights_client import MARKET, RECORD, TOKEN, answer, query

Handler = Any


def client(handler: Handler, budget: Any) -> TravelpayoutsClient:
    return TravelpayoutsClient(
        SecretStr(TOKEN), market=MARKET, budget=budget, transport=httpx.MockTransport(handler)
    )


def counting(code: int = 200, **kwargs: Any) -> tuple[Handler, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if code == 200 and not kwargs:
            return httpx.Response(200, json=answer(RECORD))
        return httpx.Response(code, **kwargs)

    return handler, seen


def run(c: TravelpayoutsClient, times: int = 1) -> list[object]:
    async def main() -> list[object]:
        outcomes: list[object] = []
        async with c:
            for _ in range(times):
                try:
                    outcomes.append(await c.month_matrix(query()))
                except Exception as exc:  # noqa: BLE001 - collected for the assertions
                    outcomes.append(exc)
        return outcomes

    return asyncio.run(main())


def test_budget_is_taken_once_per_request_before_sending() -> None:
    handler, seen = counting()
    budget = FakeFlightsBudget()
    run(client(handler, budget), times=3)
    assert budget.acquired == 3 and len(seen) == 3 and budget.pauses == []


@pytest.mark.parametrize(
    "error",
    [
        ProviderRateLimited("travelpayouts", "budget_minute", 12),
        ProviderRateLimited("travelpayouts", "provider_paused", 40),
        ProviderUnavailable("travelpayouts", "budget_unavailable"),
    ],
)
def test_refused_budget_sends_nothing(error: Exception) -> None:
    handler, seen = counting()
    (outcome,) = run(client(handler, FakeFlightsBudget(error=error)))
    assert outcome is error and seen == []


@pytest.mark.parametrize(
    ("headers", "pause"),
    [
        ({"Retry-After": "17"}, 17),
        ({"X-Rate-Limit-Reset": "23"}, 60),  # alone: never below the safe default
        ({"Retry-After": "5", "X-Rate-Limit-Reset": "23"}, 23),  # only lengthens
        ({"Retry-After": "23", "X-Rate-Limit-Reset": "5"}, 23),  # never shortens
        ({"Retry-After": "soon", "X-Rate-Limit-Reset": "8"}, 60),
        ({"X-Rate-Limit-Reset": "3600"}, 60),
        ({"X-Rate-Limit-Reset": "-1"}, 60),
        ({"X-Rate-Limit": "300", "X-Rate-Limit-Remaining": "0"}, 60),
        ({}, 60),
    ],
)
def test_429_records_a_shared_pause_and_is_not_retried(headers: dict[str, str], pause: int) -> None:
    handler, seen = counting(429, headers=headers)
    budget = FakeFlightsBudget()
    (outcome,) = run(client(handler, budget))
    assert isinstance(outcome, ProviderRateLimited)
    assert (outcome.reason, outcome.retry_after) == ("http_429", pause)
    assert budget.pauses == [pause] and len(seen) == 1  # no automatic retry


# --- 429 and the shared pause: fail closed ----------------------------------


def test_429_with_the_pause_recorded_is_a_429_with_its_time() -> None:
    """Case 1: the pause is in PostgreSQL → ProviderRateLimited (503 provider_busy with
    Retry-After = the seconds left of the shared pause)."""
    db = FakePostgres()
    handler, seen = counting(429, headers={"Retry-After": "30"})
    (outcome,) = run(client(handler, PostgresTravelpayoutsBudget(db)))  # type: ignore[arg-type]
    assert isinstance(outcome, ProviderRateLimited)
    assert (outcome.reason, outcome.retry_after) == ("http_429", 30)
    assert db.paused_until == db.now + timedelta(seconds=30) and len(seen) == 1
    response = provider_error_response(outcome)
    assert response.status_code == 503 and response.headers["Retry-After"] == "30"


def _pause_fails(db: FakePostgres) -> None:
    """The database goes down between the budget slot and the pause."""
    original = FakeSession.execute

    def execute(self: FakeSession, statement: Any, params: dict[str, Any] | None = None) -> Any:
        if str(statement).startswith("INSERT INTO travelpayouts_pause"):
            raise OperationalError(
                f"INSERT -- postgresql://u:{FAKE_DB_PASSWORD}@db/x", {}, Exception("down")
            )
        return original(self, statement, params)

    FakeSession.execute = execute  # type: ignore[method-assign]


@pytest.fixture
def restore_session() -> Any:
    original = FakeSession.execute
    yield
    FakeSession.execute = original  # type: ignore[method-assign]


@pytest.mark.usefixtures("restore_session")
def test_429_with_the_pause_not_recorded_fails_closed() -> None:
    """Case 2: PostgreSQL fails while recording the pause → ProviderUnavailable
    ("pause_unavailable"), not a 429; the 429 is the safe cause, not a mask."""
    db = FakePostgres()
    _pause_fails(db)
    handler, seen = counting(429, headers={"Retry-After": "30"})
    (outcome,) = run(client(handler, PostgresTravelpayoutsBudget(db)))  # type: ignore[arg-type]
    assert isinstance(outcome, ProviderUnavailable)
    assert not isinstance(outcome, ProviderRateLimited)
    assert (outcome.provider, outcome.reason) == ("travelpayouts", "pause_unavailable")
    cause = outcome.__cause__
    assert isinstance(cause, ProviderRateLimited) and cause.reason == "http_429"
    assert cause.__cause__ is None and cause.__context__ is None  # no httpx/SQL inside
    assert db.paused_until is None and len(seen) == 1
    # 503 provider_unavailable, retryable, and NO Retry-After: the end is not known.
    response = provider_error_response(outcome)
    assert response.status_code == 503 and "Retry-After" not in response.headers
    body = json.loads(bytes(response.body))
    assert body["error"]["code"] == "provider_unavailable" and body["error"]["retryable"]


@pytest.mark.usefixtures("restore_session")
def test_after_a_failed_pause_nothing_more_is_sent() -> None:
    """Case 3: no retry of the 429, and while the database is down no request of any
    process passes the budget."""
    db = FakePostgres()
    _pause_fails(db)
    handler, seen = counting(429)
    first = client(handler, PostgresTravelpayoutsBudget(db))  # type: ignore[arg-type]
    (outcome,) = run(first)
    assert isinstance(outcome, ProviderUnavailable) and len(seen) == 1
    db.fail = OperationalError("x", {}, Exception("down"))  # the database stays down
    other_handler, other_seen = counting()
    outcomes = run(client(other_handler, PostgresTravelpayoutsBudget(db)), times=5)  # type: ignore[arg-type]
    assert all(
        isinstance(o, ProviderUnavailable) and o.reason == "budget_unavailable" for o in outcomes
    )
    assert other_seen == [] and len(seen) == 1


@pytest.mark.usefixtures("restore_session")
def test_a_failed_pause_is_logged_safely(caplog: pytest.LogCaptureFixture) -> None:
    """Case 4: class names and reason codes only — no token, header, URL or SQL."""
    db = FakePostgres()
    _pause_fails(db)
    handler, _ = counting(429, headers={"Retry-After": "30", "X-Rate-Limit-Reset": "31"})
    with caplog.at_level(logging.DEBUG):
        (outcome,) = run(client(handler, PostgresTravelpayoutsBudget(db)))  # type: ignore[arg-type]
    assert isinstance(outcome, ProviderUnavailable)
    assert "Travelpayouts pause not recorded: OperationalError" in caplog.text
    assert "shared pause not recorded (ProviderUnavailable); request refused" in caplog.text
    assert "ProviderUnavailable (pause_unavailable)" in caplog.text
    for leaked in (TOKEN, FAKE_DB_PASSWORD, "X-Access-Token", "postgresql://", "INSERT"):
        assert leaked not in caplog.text
        assert leaked not in str(outcome) and leaked not in repr(outcome)


@pytest.mark.usefixtures("restore_session")
def test_after_the_database_recovers_the_budget_and_pause_apply_again() -> None:
    """Case 5: back to normal — every request takes a budget slot again, and a new 429
    records the shared pause that stops the others."""
    db = FakePostgres()
    original = FakeSession.execute
    _pause_fails(db)
    handler, _ = counting(429)
    (failed,) = run(client(handler, PostgresTravelpayoutsBudget(db)))  # type: ignore[arg-type]
    assert isinstance(failed, ProviderUnavailable)
    FakeSession.execute = original  # type: ignore[method-assign]  # the database is back
    ok_handler, ok_seen = counting()
    run(client(ok_handler, PostgresTravelpayoutsBudget(db)), times=2)  # type: ignore[arg-type]
    assert len(ok_seen) == 2 and len(db.journal) == 3  # every request is journaled
    (limited,) = run(client(counting(429)[0], PostgresTravelpayoutsBudget(db)))  # type: ignore[arg-type]
    assert isinstance(limited, ProviderRateLimited) and limited.retry_after == 60
    (paused,) = run(client(ok_handler, PostgresTravelpayoutsBudget(db)))  # type: ignore[arg-type]
    assert isinstance(paused, ProviderRateLimited) and paused.reason == "provider_paused"
    assert len(ok_seen) == 2


def test_an_unexpected_pause_failure_also_fails_closed() -> None:
    handler, seen = counting(429, headers={"Retry-After": "30"})
    budget = FakeFlightsBudget(pause_error=RuntimeError("unexpected"))
    (outcome,) = run(client(handler, budget))
    assert isinstance(outcome, ProviderUnavailable) and outcome.reason == "pause_unavailable"
    assert budget.pauses == [30] and len(seen) == 1


@pytest.mark.parametrize("code", [200, 401, 500, 503])
def test_no_pause_for_other_answers(code: int) -> None:
    handler, _ = counting(code) if code == 200 else counting(code, content=b"")
    budget = FakeFlightsBudget()
    run(client(handler, budget))
    assert budget.pauses == [] and budget.acquired == 1


def test_a_429_pauses_other_processes_until_the_end_of_the_window() -> None:
    """Over the shared budget (FakePostgres): after one process gets a 429, another
    process sends nothing until the pause is over."""
    db = FakePostgres()
    first_handler, first_seen = counting(429, headers={"Retry-After": "45"})
    other_handler, other_seen = counting()
    first = client(first_handler, PostgresTravelpayoutsBudget(db))  # type: ignore[arg-type]
    (outcome,) = run(first)
    assert isinstance(outcome, ProviderRateLimited) and outcome.retry_after == 45
    assert db.paused_until == db.now + timedelta(seconds=45)

    db.now += timedelta(seconds=10)
    (refused,) = run(client(other_handler, PostgresTravelpayoutsBudget(db)))  # type: ignore[arg-type]
    assert isinstance(refused, ProviderRateLimited)
    assert (refused.reason, refused.retry_after) == ("provider_paused", 35)
    assert other_seen == [] and len(first_seen) == 1

    db.now += timedelta(seconds=35)
    (allowed,) = run(client(other_handler, PostgresTravelpayoutsBudget(db)))  # type: ignore[arg-type]
    assert not isinstance(allowed, Exception) and len(other_seen) == 1


def test_241st_request_in_a_minute_never_reaches_the_provider() -> None:
    db = FakePostgres()
    handler, seen = counting()
    outcomes = run(client(handler, PostgresTravelpayoutsBudget(db)), times=241)  # type: ignore[arg-type]
    assert len(seen) == 240
    assert isinstance(outcomes[-1], ProviderRateLimited)
    assert outcomes[-1].reason == "budget_minute"


def test_unavailable_database_means_no_request(caplog: pytest.LogCaptureFixture) -> None:
    db = FakePostgres()
    db.fail = OperationalError("x", {}, Exception("down"))
    handler, seen = counting()
    with caplog.at_level(logging.WARNING):
        (outcome,) = run(client(handler, PostgresTravelpayoutsBudget(db)))  # type: ignore[arg-type]
    assert isinstance(outcome, ProviderUnavailable) and outcome.reason == "budget_unavailable"
    assert seen == [] and TOKEN not in caplog.text


@pytest.mark.parametrize("budget", [None, object(), "budget"])
def test_client_needs_a_budget(budget: Any) -> None:
    with pytest.raises(ConfigurationError, match="budget"):
        TravelpayoutsClient(SecretStr(TOKEN), market=MARKET, budget=budget)


def test_budget_is_a_required_argument() -> None:
    with pytest.raises(TypeError):
        TravelpayoutsClient(SecretStr(TOKEN), market=MARKET)  # type: ignore[call-arg]


def test_budget_without_pause_is_refused() -> None:
    class AcquireOnly:
        async def acquire(self) -> None: ...

    with pytest.raises(ConfigurationError):
        TravelpayoutsClient(SecretStr(TOKEN), market=MARKET, budget=AcquireOnly())  # type: ignore[arg-type]


def test_logs_never_contain_the_token(caplog: pytest.LogCaptureFixture) -> None:
    handler, _ = counting(429, headers={"Retry-After": "3"})
    with caplog.at_level(logging.DEBUG):
        run(client(handler, FakeFlightsBudget()))
    assert TOKEN not in caplog.text


def test_clock_is_unused_by_the_budget_decision() -> None:
    """The client's clock stamps ``received_at`` only; the budget uses the database time."""
    db = FakePostgres()
    handler, _ = counting()
    c = TravelpayoutsClient(
        SecretStr(TOKEN),
        market=MARKET,
        budget=PostgresTravelpayoutsBudget(db),  # type: ignore[arg-type]
        transport=httpx.MockTransport(handler),
        clock=lambda: datetime(2000, 1, 1, tzinfo=UTC),
    )
    run(c)
    assert db.journal == [db.now]
