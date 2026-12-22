"""``PostgresGraphqlBudget`` without PostgreSQL: 48 GraphQL requests / 60 s.

``FakeGraphqlPostgres`` is an in-memory stand-in that executes exactly the statements the
budget sends: ``pg_advisory_xact_lock(bigint)`` is a lock per key held until the
transaction ends, ``SET TRANSACTION ISOLATION LEVEL`` is accepted only as the first
statement (as PostgreSQL does) and the lock refuses to run without READ COMMITTED, the
clock is controllable, changes apply only on commit, and a failure can be injected at
any statement or at the commit. That proves the transaction logic (lock first, database
clock, refuse without inserting, the sliding window, parallel callers, rollback, fail
closed, the pause, its extension and its end) and the wiring into the client, the
service and the endpoint. **It does not prove the SQL against PostgreSQL or the limit
across real connections**: that needs migration 0006 on a disposable test database. Migration 0006
itself is checked offline in
``tests/test_migrations.py``.
"""

from __future__ import annotations

import ast
import asyncio
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.core.errors import ProviderRateLimited, ProviderUnavailable
from app.modules.flights.budget import TRAVELPAYOUTS_BUDGET_LOCK_ID
from app.modules.flights.graphql_budget import (
    DEFAULT_PAUSE,
    EXHAUSTED,
    GRAPHQL_BUDGET_LOCK_ID,
    LOCK_TIMEOUT_MS,
    MAX_PAUSE,
    MINUTE_LIMIT,
    PAUSE_UNAVAILABLE,
    PAUSED,
    PROVIDER_MINUTE_LIMIT,
    STATEMENT_TIMEOUT_MS,
    UNAVAILABLE,
    PostgresGraphqlBudget,
    graphql_decision,
    graphql_pause_seconds,
)
from app.modules.flights.graphql_client import TravelpayoutsGraphqlClient
from app.modules.flights.graphql_service import FlightObservationsService
from app.modules.flights.links_budget import LINKS_LOCK_SPACE
from app.modules.trains.budget import OJP_BUDGET_LOCK_ID
from app.modules.users import UsersService
from tests.fakes import FAKE_DB_PASSWORD, FAKE_SECRETS
from tests.test_flights_graphql import (
    BODY,
    MARKET,
    NOW_DT,
    ONE_WAY,
    ROUND_TRIP,
    TOKEN,
    TOKEN_SECRET,
    URL,
    Provider,
    auth,
    build,
    settings_with,
)
from tests.test_users import Clock, FakeDatabase

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
LOG = "travelpayouts_graphql_request_log"
PAUSE = "travelpayouts_graphql_pause"
SELECT_PAUSE = "SELECT paused_until FROM travelpayouts_graphql_pause WHERE id = :id"
DELETE_OLD = "DELETE FROM travelpayouts_graphql_request_log WHERE requested_at <= :cutoff"
SELECT_RECENT = (
    "SELECT requested_at FROM travelpayouts_graphql_request_log "
    "WHERE requested_at > :since ORDER BY requested_at"
)
INSERT = "INSERT INTO travelpayouts_graphql_request_log (requested_at) VALUES (:now)"
UPSERT_PAUSE = (
    "INSERT INTO travelpayouts_graphql_pause (id, paused_until) VALUES (:id, :until) "
    "ON CONFLICT (id) DO UPDATE SET paused_until = "
    "GREATEST(travelpayouts_graphql_pause.paused_until, EXCLUDED.paused_until) "
    "RETURNING paused_until"
)
LOCK = "SELECT pg_advisory_xact_lock(:key)"


# --- an in-memory stand-in for PostgreSQL ------------------------------------------------


class FakeGraphqlPostgres:
    """Shared state of "the database": the journal, the pause row, clock and locks."""

    def __init__(self) -> None:
        self.now = NOW
        self.journal: list[datetime] = []
        self.paused_until: datetime | None = None
        self.locks: dict[int, threading.Lock] = {}
        self.locks_taken: list[int] = []
        self.statements: list[str] = []
        self.fail: Exception | None = None  # at sessionmaker() (connection refused)
        self.fail_at: tuple[str, Exception] | None = None  # at a statement prefix
        self.fail_commit: Exception | None = None  # outcome unknown
        self.inside_lock = 0
        self.max_inside_lock = 0
        self.slow = 0.0  # seconds spent inside the lock (to make races likely)
        self._guard = threading.Lock()

    def sessionmaker(self) -> FakeSession:
        if self.fail is not None:
            raise self.fail
        return FakeSession(self)

    def lock(self, key: int) -> threading.Lock:
        with self._guard:
            return self.locks.setdefault(key, threading.Lock())


class _Result:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar_one(self) -> Any:
        assert self.value is not None
        return self.value

    def scalar_one_or_none(self) -> Any:
        return self.value

    def scalars(self) -> list[Any]:
        return list(self.value)


class FakeSession:
    def __init__(self, db: FakeGraphqlPostgres) -> None:
        self.db = db
        self.held: int | None = None
        self.journal: list[datetime] = []
        self.paused_until: datetime | None = None
        self.statements_in_transaction = 0
        self.isolation: str | None = None

    def __enter__(self) -> FakeSession:
        return self

    def __exit__(self, *_: object) -> None:
        self._release()

    @contextmanager
    def begin(self) -> Iterator[None]:
        self.journal = list(self.db.journal)
        self.paused_until = self.db.paused_until
        self.statements_in_transaction = 0
        self.isolation = None
        try:
            yield
            if self.db.fail_commit is not None:
                raise self.db.fail_commit
        except BaseException:
            self._release()  # rollback: nothing is applied
            raise
        self.db.journal = self.journal  # commit
        self.db.paused_until = self.paused_until
        self._release()

    def _release(self) -> None:
        if self.held is not None:
            with self.db._guard:
                self.db.inside_lock -= 1
            self.db.locks[self.held].release()
            self.held = None

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _Result:
        sql = " ".join(str(statement).split())
        params = params or {}
        self.db.statements.append(sql)
        if self.db.fail_at is not None and sql.startswith(self.db.fail_at[0]):
            raise self.db.fail_at[1]
        first = self.statements_in_transaction == 0
        self.statements_in_transaction += 1
        if sql.startswith("SET TRANSACTION ISOLATION LEVEL"):
            if not first:  # PostgreSQL: "must be called before any query"
                raise _database_error("SET TRANSACTION ISOLATION LEVEL must be called first")
            self.isolation = sql.removeprefix("SET TRANSACTION ISOLATION LEVEL ")
            return _Result(None)
        if sql.startswith("SET LOCAL"):
            assert self.held is None, "timeouts must be set before the lock"
            return _Result(None)
        if sql == LOCK:
            assert self.isolation == "READ COMMITTED", "isolation not fixed before the lock"
            key = params["key"]
            assert -(2**63) <= key < 2**63  # a PostgreSQL bigint
            self.db.lock(key).acquire()
            self.held = key
            # READ COMMITTED: what was committed before the lock was granted is seen.
            self.journal = list(self.db.journal)
            self.paused_until = self.db.paused_until
            self.db.locks_taken.append(key)
            with self.db._guard:
                self.db.inside_lock += 1
                self.db.max_inside_lock = max(self.db.max_inside_lock, self.db.inside_lock)
            if self.db.slow:
                threading.Event().wait(self.db.slow)
            return _Result(None)
        assert self.held is not None, f"statement before the advisory lock: {sql}"
        if sql == "SELECT clock_timestamp()":
            return _Result(self.db.now)
        if sql == SELECT_PAUSE:
            assert params == {"id": 1}
            return _Result(self.paused_until)
        if sql == UPSERT_PAUSE:
            assert params["id"] == 1 and params["until"].tzinfo is not None
            current = self.db.paused_until
            until = params["until"]
            self.paused_until = until if current is None else max(current, until)
            return _Result(self.paused_until)
        if sql == DELETE_OLD:
            self.journal = [t for t in self.journal if not t <= params["cutoff"]]
            return _Result(None)
        if sql == SELECT_RECENT:
            return _Result(sorted(t for t in self.journal if t > params["since"]))
        if sql == INSERT:
            self.journal.append(params["now"])
            return _Result(None)
        raise AssertionError(f"unexpected statement: {sql}")


def make_budget(db: FakeGraphqlPostgres, per_minute: int = MINUTE_LIMIT) -> PostgresGraphqlBudget:
    return PostgresGraphqlBudget(db, per_minute=per_minute)  # type: ignore[arg-type]


def acquire(budget: PostgresGraphqlBudget) -> str | None:
    """``None`` if allowed, else the refusal reason."""
    try:
        asyncio.run(budget.acquire())
    except (ProviderRateLimited, ProviderUnavailable) as exc:
        return exc.reason
    return None


def backdate(db: FakeGraphqlPostgres, count: int, age: timedelta) -> None:
    db.journal.extend(db.now - age for _ in range(count))


def _database_error(message: str = "down") -> OperationalError:
    return OperationalError(
        f"SELECT 1 -- postgresql://user:{FAKE_DB_PASSWORD}@db/x", {}, Exception(message)
    )


# --- limit and sliding window ------------------------------------------------------------


def test_the_limit_is_48_a_20_percent_reserve_of_60() -> None:
    """Project decision."""
    assert PROVIDER_MINUTE_LIMIT == 60
    assert MINUTE_LIMIT == 48 == PROVIDER_MINUTE_LIMIT * 8 // 10
    assert make_budget(FakeGraphqlPostgres())._per_minute == 48


@pytest.mark.parametrize("per_minute", [0, 49, 60, -1, True, 10.0, "48"])
def test_the_limit_can_never_be_raised_above_48(per_minute: object) -> None:
    with pytest.raises(ValueError):
        PostgresGraphqlBudget(FakeGraphqlPostgres(), per_minute=per_minute)  # type: ignore[arg-type]


def test_48_requests_pass_and_the_49th_is_refused_without_a_row() -> None:
    db = FakeGraphqlPostgres()
    budget = make_budget(db)
    assert [acquire(budget) for _ in range(48)] == [None] * 48
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(budget.acquire())
    assert (caught.value.provider, caught.value.reason) == ("travelpayouts", EXHAUSTED)
    assert caught.value.retry_after == 60
    assert len(db.journal) == 48  # the refused request was not recorded
    assert sum(s == INSERT for s in db.statements) == 48


def test_the_window_slides_a_request_exactly_60_s_old_is_outside() -> None:
    db = FakeGraphqlPostgres()
    backdate(db, 47, timedelta(seconds=30))
    backdate(db, 1, timedelta(seconds=60))  # on the boundary: outside, and deleted
    budget = make_budget(db)
    assert acquire(budget) is None  # 47 inside + this one = 48
    assert acquire(budget) == EXHAUSTED
    assert len(db.journal) == 48 and min(db.journal) == NOW - timedelta(seconds=30)


def test_retry_after_is_the_time_until_the_oldest_blocking_request_leaves() -> None:
    db = FakeGraphqlPostgres()
    backdate(db, 1, timedelta(seconds=45))
    backdate(db, 47, timedelta(seconds=10))
    budget = make_budget(db)
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(budget.acquire())
    assert caught.value.retry_after == 15
    db.now += timedelta(seconds=15)  # the oldest has left
    assert acquire(budget) is None
    assert acquire(budget) == EXHAUSTED


def test_old_rows_are_deleted_and_never_counted() -> None:
    db = FakeGraphqlPostgres()
    backdate(db, 200, timedelta(hours=3))
    assert acquire(make_budget(db)) is None
    assert db.journal == [NOW]


def test_the_decision_is_pure_and_matches_the_budget() -> None:
    inside = [NOW - timedelta(seconds=s) for s in range(48)]
    assert graphql_decision(NOW, inside[:47]) is None
    assert graphql_decision(NOW, inside) == (EXHAUSTED, 13)  # the oldest is 47 s old
    assert graphql_decision(NOW, [NOW - timedelta(seconds=60)] * 48) is None
    pause = NOW + timedelta(seconds=2.2)
    assert graphql_decision(NOW, [], paused_until=pause) == (PAUSED, 3)
    assert graphql_decision(NOW, [], paused_until=NOW) is None  # an ended pause


# --- the transaction ---------------------------------------------------------------------


def test_one_transaction_isolation_first_then_timeouts_lock_and_database_clock() -> None:
    db = FakeGraphqlPostgres()
    assert acquire(make_budget(db)) is None
    assert db.statements[:6] == [
        "SET TRANSACTION ISOLATION LEVEL READ COMMITTED",
        f"SET LOCAL lock_timeout = {LOCK_TIMEOUT_MS}",
        f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}",
        LOCK,
        "SELECT clock_timestamp()",
        SELECT_PAUSE,
    ]
    assert db.statements[6:] == [DELETE_OLD, SELECT_RECENT, INSERT]
    assert db.journal == [NOW]  # the database time, never the process clock


def test_the_lock_key_is_its_own() -> None:
    """Never the OJP or month-matrix key; the Partner Links lock uses the two-int4 space."""
    db = FakeGraphqlPostgres()
    acquire(make_budget(db))
    assert db.locks_taken == [GRAPHQL_BUDGET_LOCK_ID]
    assert GRAPHQL_BUDGET_LOCK_ID.to_bytes(8, "big") == b"tp_gqlbg"
    assert len({GRAPHQL_BUDGET_LOCK_ID, TRAVELPAYOUTS_BUDGET_LOCK_ID, OJP_BUDGET_LOCK_ID}) == 3
    assert GRAPHQL_BUDGET_LOCK_ID != LINKS_LOCK_SPACE


def test_only_the_graphql_tables_are_touched() -> None:
    db = FakeGraphqlPostgres()
    acquire(make_budget(db))
    asyncio.run(make_budget(db).pause(5))
    for statement in db.statements:
        assert "travelpayouts_request_log" not in statement.replace(LOG, "")
        assert "travelpayouts_pause" not in statement.replace(PAUSE, "")
        assert "links" not in statement and "ojp" not in statement


def test_parallel_callers_never_exceed_the_limit() -> None:
    """100 callers at once across threads: exactly 48 slots, one transaction at a time."""
    db = FakeGraphqlPostgres()
    db.slow = 0.001
    budget = make_budget(db)

    async def many() -> list[str | None]:
        async def one() -> str | None:
            try:
                await budget.acquire()
            except ProviderRateLimited as exc:
                return exc.reason
            return None

        return list(await asyncio.gather(*(one() for _ in range(100))))

    outcomes = asyncio.run(many())
    assert outcomes.count(None) == 48 and outcomes.count(EXHAUSTED) == 52
    assert len(db.journal) == 48
    assert db.max_inside_lock == 1


def test_two_budgets_over_one_database_share_the_limit() -> None:
    """Two processes = two budget objects over the same database: one count."""
    db = FakeGraphqlPostgres()
    first, second = make_budget(db), make_budget(db)
    outcomes = [acquire(first if i % 2 else second) for i in range(50)]
    assert outcomes.count(None) == 48 and len(db.journal) == 48


# --- pause after a 429 -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("retry_after", "reset", "expected"),
    [
        (None, None, DEFAULT_PAUSE),
        (0, None, DEFAULT_PAUSE),  # a 429 with "0": the limit was reached anyway
        (5, None, 5),
        (59, None, 59),
        (3600, None, MAX_PAUSE),
        (NOW + timedelta(seconds=7.2), None, 8),  # an HTTP-date against the database clock
        (NOW - timedelta(seconds=5), None, DEFAULT_PAUSE),  # a date in the past
        (datetime(2026, 12, 21, 12, 0, 30), None, DEFAULT_PAUSE),  # naive: unusable
        (True, None, DEFAULT_PAUSE),
        ("30", None, DEFAULT_PAUSE),
        (5, 20, 20),  # X-Rate-Limit-Reset may lengthen
        (30, 5, 30),  # ...never shorten
        (5, 10_000, MAX_PAUSE),
        (5, True, 5),
        (5, 0, 5),
    ],
)
def test_pause_seconds(retry_after: object, reset: object, expected: int) -> None:
    assert graphql_pause_seconds(retry_after, NOW, reset) == expected
    assert 1 <= expected <= MAX_PAUSE == 60


def test_a_pause_refuses_every_request_until_it_ends_then_resets() -> None:
    db = FakeGraphqlPostgres()
    budget = make_budget(db)
    assert asyncio.run(budget.pause(20)) == 20
    assert db.paused_until == NOW + timedelta(seconds=20)
    with pytest.raises(ProviderRateLimited) as caught:
        asyncio.run(budget.acquire())
    assert (caught.value.reason, caught.value.retry_after) == (PAUSED, 20)
    assert db.journal == []  # nothing counted during a pause
    db.now += timedelta(seconds=19.5)
    assert acquire(budget) == PAUSED
    db.now += timedelta(seconds=0.5)  # the pause has ended: requests go again
    assert acquire(budget) is None
    assert db.paused_until == NOW + timedelta(seconds=20)  # an ended row is kept, ignored


def test_a_shorter_pause_never_shortens_a_longer_one() -> None:
    db = FakeGraphqlPostgres()
    budget = make_budget(db)
    assert asyncio.run(budget.pause(50)) == 50
    assert asyncio.run(budget.pause(3)) == 50
    db.now += timedelta(seconds=10)
    assert asyncio.run(budget.pause(60)) == 60  # a longer one extends
    assert db.paused_until == NOW + timedelta(seconds=70)


def test_a_pause_is_shared_by_every_budget_over_the_database() -> None:
    db = FakeGraphqlPostgres()
    asyncio.run(make_budget(db).pause(None))
    assert acquire(make_budget(db)) == PAUSED


# --- fail closed -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "inject",
    [
        lambda db: setattr(db, "fail", _database_error()),
        lambda db: setattr(db, "fail_at", ("SELECT pg_advisory_xact_lock", _database_error())),
        lambda db: setattr(db, "fail_at", (SELECT_PAUSE, _database_error())),
        lambda db: setattr(db, "fail_at", ("INSERT INTO", _database_error())),
        lambda db: setattr(db, "fail_at", ("DELETE FROM", RuntimeError("driver"))),
        lambda db: setattr(db, "fail_commit", _database_error("commit lost")),
    ],
)
def test_any_database_failure_fails_closed_and_leaks_nothing(
    inject: Any, caplog: pytest.LogCaptureFixture
) -> None:
    db = FakeGraphqlPostgres()
    inject(db)
    with caplog.at_level(logging.DEBUG), pytest.raises(ProviderUnavailable) as caught:
        asyncio.run(make_budget(db).acquire())
    assert (caught.value.provider, caught.value.reason) == ("travelpayouts", UNAVAILABLE)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert db.journal == []  # rolled back: no slot was given
    for text in (caplog.text, str(caught.value), repr(caught.value)):
        assert FAKE_DB_PASSWORD not in text and "postgresql://" not in text
        assert "SELECT" not in text


def test_a_failed_pause_fails_closed() -> None:
    db = FakeGraphqlPostgres()
    db.fail_at = ("INSERT INTO travelpayouts_graphql_pause", _database_error())
    with pytest.raises(ProviderUnavailable) as caught:
        asyncio.run(make_budget(db).pause(5))
    assert caught.value.reason == PAUSE_UNAVAILABLE and caught.value.__context__ is None
    assert db.paused_until is None


def test_the_budget_repr_shows_nothing() -> None:
    assert repr(make_budget(FakeGraphqlPostgres())) == "PostgresGraphqlBudget()"


# --- wiring: client, service, endpoint ---------------------------------------------------


def graphql_client(provider: Provider, db: FakeGraphqlPostgres) -> TravelpayoutsGraphqlClient:
    return TravelpayoutsGraphqlClient(
        TOKEN_SECRET,
        market=MARKET,
        budget=make_budget(db),
        transport=httpx.MockTransport(provider),
    )


def test_the_client_sends_nothing_once_the_budget_refuses() -> None:
    db = FakeGraphqlPostgres()
    provider = Provider()

    async def go() -> list[str | None]:
        outcomes: list[str | None] = []
        async with graphql_client(provider, db) as client:
            for _ in range(50):
                try:
                    await client.prices(ONE_WAY)
                    outcomes.append(None)
                except ProviderRateLimited as exc:
                    outcomes.append(exc.reason)
        return outcomes

    outcomes = asyncio.run(go())
    assert outcomes == [None] * 48 + [EXHAUSTED] * 2
    assert len(provider.requests) == 48 and len(db.journal) == 48


def test_a_429_records_the_shared_pause_and_later_requests_are_not_sent() -> None:
    db = FakeGraphqlPostgres()
    provider = Provider()
    provider.handler = lambda _: httpx.Response(
        429, headers={"Retry-After": "12", "X-Rate-Limit-Reset": "30"}
    )

    async def go() -> tuple[ProviderRateLimited, str | None]:
        async with graphql_client(provider, db) as client:
            with pytest.raises(ProviderRateLimited) as first:
                await client.prices(ONE_WAY)
            provider.handler = None
            try:
                await client.prices(ONE_WAY)
            except ProviderRateLimited as exc:
                return first.value, exc.reason
        return first.value, None

    first, second = asyncio.run(go())
    assert first.retry_after == 30  # the longer of the two hints
    assert db.paused_until == NOW + timedelta(seconds=30)
    assert second == PAUSED and len(provider.requests) == 1


def test_the_client_sends_nothing_while_the_database_is_down() -> None:
    db = FakeGraphqlPostgres()
    db.fail = _database_error()
    provider = Provider()

    async def go() -> None:
        async with graphql_client(provider, db) as client:
            await client.prices(ONE_WAY)

    with pytest.raises(ProviderUnavailable) as caught:
        asyncio.run(go())
    assert caught.value.reason == UNAVAILABLE and provider.requests == []


def service_over(db: FakeGraphqlPostgres, provider: Provider) -> FlightObservationsService:
    service = FlightObservationsService.from_settings(
        settings_with(),
        budget=make_budget(db),
        transport=httpx.MockTransport(provider),
    )
    assert service is not None
    return service


def test_cache_hits_and_shared_loads_take_no_slot() -> None:
    db = FakeGraphqlPostgres()
    provider = Provider()
    service = service_over(db, provider)

    async def go() -> None:
        await asyncio.gather(*(service.observations(ONE_WAY, now=NOW_DT) for _ in range(10)))
        for _ in range(10):
            await service.observations(ONE_WAY, now=NOW_DT)  # cache hits
        await service.observations(ROUND_TRIP, now=NOW_DT)  # another query: one more
        await service.aclose()

    asyncio.run(go())
    assert len(provider.requests) == 2 and len(db.journal) == 2


def test_retries_after_a_refusal_never_bypass_the_limit() -> None:
    """A refusal is not cached, so every retry asks the budget again — and is refused
    again while the window is full; nothing reaches the provider."""
    db = FakeGraphqlPostgres()
    backdate(db, 48, timedelta(seconds=1))
    provider = Provider()
    service = service_over(db, provider)

    async def go() -> list[str]:
        reasons: list[str] = []
        for _ in range(5):
            try:
                await service.observations(ONE_WAY, now=NOW_DT)
            except ProviderRateLimited as exc:
                reasons.append(exc.reason)
        db.now += timedelta(seconds=59)  # the window has room again
        await service.observations(ONE_WAY, now=NOW_DT)
        await service.aclose()
        return reasons

    assert asyncio.run(go()) == [EXHAUSTED] * 5
    assert len(provider.requests) == 1


@pytest.fixture
def users_db() -> FakeDatabase:
    database = FakeDatabase(Clock())
    with database.unit_of_work() as repo:
        repo.get_or_create(3001, "de")
    return database


@pytest.mark.parametrize(
    ("prepare", "code", "retry_after"),
    [
        (lambda db: backdate(db, 48, timedelta(seconds=50)), "provider_busy", "10"),
        (lambda db: setattr(db, "paused_until", NOW + timedelta(seconds=7)), "provider_busy", "7"),
        (lambda db: setattr(db, "fail", _database_error()), "provider_unavailable", None),
    ],
)
def test_budget_refusals_reach_the_user_without_internal_details(
    users_db: FakeDatabase,
    prepare: Any,
    code: str,
    retry_after: str | None,
) -> None:
    """The shared convention (``provider_error_response``): 503 with a fixed code, and
    ``Retry-After`` for a refusal of the limit; never the budget's reason."""
    db = FakeGraphqlPostgres()
    prepare(db)
    provider = Provider()
    settings = settings_with()
    service = service_over(db, provider)
    app = build(settings, UsersService(users_db.unit_of_work), flight_observations=service)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.post(URL, json=BODY, headers=auth(users_db))
    assert response.status_code == 503
    assert response.json()["error"] == {
        "code": code,
        "message_key": f"errors.{code}",
        "retryable": True,
    }
    assert response.headers.get("retry-after") == retry_after
    text = response.text
    for secret in ("graphql", "budget", "paused", "postgres", FAKE_DB_PASSWORD, TOKEN):
        assert secret.lower() not in text.lower()
    assert provider.requests == []
    assert FAKE_SECRETS["database_url"] not in text


# --- architecture --------------------------------------------------------------------------

APP_DIR = Path(__file__).resolve().parents[1] / "app"
FLIGHTS_DIR = APP_DIR / "modules" / "flights"


def _calls(name: str) -> list[str]:
    hits: list[str] = []
    for path in sorted(APP_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if called == name:
                    hits.append(f"{path.relative_to(APP_DIR).as_posix()}:{node.lineno}")
    return hits


def _factory_lines(name: str) -> set[int]:
    tree = ast.parse((FLIGHTS_DIR / "graphql_service.py").read_text("utf-8"))
    service = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name == "FlightObservationsService"
    )
    factory = next(
        node
        for node in service.body
        if isinstance(node, ast.FunctionDef) and node.name == "from_settings"
    )
    return {
        node.lineno
        for node in ast.walk(factory)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
    }


@pytest.mark.parametrize("name", ["PostgresGraphqlBudget", "TravelpayoutsGraphqlClient"])
def test_budget_and_client_are_built_only_by_the_observations_factory(name: str) -> None:
    (line,) = _factory_lines(name)
    assert _calls(name) == [f"modules/flights/graphql_service.py:{line}"]


def test_graphql_and_month_matrix_never_use_each_others_budget() -> None:
    graphql_modules = [p for p in FLIGHTS_DIR.glob("graphql_*.py") if p.name != "graphql_budget.py"]
    for path in graphql_modules:
        assert "PostgresTravelpayoutsBudget" not in path.read_text("utf-8"), path.name
    for name in ("service.py", "client.py", "budget.py", "links_budget.py", "links_service.py"):
        assert "graphql" not in (FLIGHTS_DIR / name).read_text("utf-8").lower(), name


def test_the_observations_router_reaches_neither_the_database_nor_the_budget() -> None:
    tree = ast.parse((FLIGHTS_DIR / "graphql_router.py").read_text("utf-8"))
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    for module in (
        "app.modules.flights.graphql_budget",
        "app.modules.flights.graphql_client",
        "app.modules.flights.budget",
        "app.db",
        "app.db.session",
        "sqlalchemy",
        "httpx",
    ):
        assert module not in imported, module
