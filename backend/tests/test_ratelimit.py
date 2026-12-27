"""In-memory rate limiting.

Limiters get a fake monotonic clock, so refills and sweeps are exact; nothing sleeps.
"""

from __future__ import annotations

import logging
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.core.config import ConfigurationError, Settings, load_settings
from app.core.errors import error_body
from app.core.ratelimit import RateLimiter, RateLimits, client_ip, parse_networks
from app.main import create_app
from app.modules.auth import SessionTokenService
from app.modules.users import UserProfile, UsersService
from tests.fakes import FAKE_MARKER, FAKE_SECRETS
from tests.test_auth_api import BOT_TOKEN, init_data
from tests.test_users import Clock, FakeDatabase

NOW = 1_800_000_000
TELEGRAM_ID = 777_000_111  # the user of init_data()
OTHER_TELEGRAM_ID = 777_000_222
RATE_LIMITED = error_body("rate_limited", retryable=True)
tokens = SessionTokenService(FAKE_SECRETS["session_signing_key"], 43_200)


class FakeMonotonic:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeMonotonic:
    return FakeMonotonic()


# --- RateLimiter ---------------------------------------------------------------------------


def test_allows_the_burst_then_refuses_with_retry_after(clock: FakeMonotonic) -> None:
    limiter = RateLimiter("t", 6, clock=clock)  # one request every 10 s

    assert [limiter.hit("k") for _ in range(6)] == [None] * 6
    assert limiter.hit("k") == 10
    clock.advance(4)
    assert limiter.hit("k") == 6  # partially refilled: 0.4 of a request
    clock.advance(6)
    assert limiter.hit("k") is None
    assert limiter.hit("k") == 10


def test_retry_after_is_at_least_one_second(clock: FakeMonotonic) -> None:
    limiter = RateLimiter("t", 6000, clock=clock)  # one request every 0.01 s

    for _ in range(6000):
        limiter.hit("k")
    assert limiter.hit("k") == 1


def test_keys_are_independent(clock: FakeMonotonic) -> None:
    limiter = RateLimiter("t", 2, clock=clock)

    assert [limiter.hit(1), limiter.hit(1), limiter.hit(1)] == [None, None, 30]
    assert [limiter.hit(2), limiter.hit(2)] == [None, None]


def test_refused_requests_do_not_extend_the_wait(clock: FakeMonotonic) -> None:
    limiter = RateLimiter("t", 1, clock=clock)

    assert limiter.hit("k") is None
    for _ in range(50):
        assert limiter.hit("k") is not None
    clock.advance(60)
    assert limiter.hit("k") is None


def test_refilled_buckets_are_swept(clock: FakeMonotonic) -> None:
    limiter = RateLimiter("t", 6, clock=clock)
    for key in range(50):
        for _ in range(6):  # empty every bucket
            limiter.hit(key)
    assert len(limiter) == 50

    clock.advance(30)  # half refilled: kept
    assert limiter.sweep() == 0
    clock.advance(30)  # fully refilled: dropped
    assert limiter.sweep() == 50
    assert len(limiter) == 0


def test_sweep_runs_by_itself_once_per_window(clock: FakeMonotonic) -> None:
    limiter = RateLimiter("t", 6, clock=clock)
    for key in range(20):
        limiter.hit(key)

    clock.advance(61)
    limiter.hit("new")

    assert len(limiter) == 1


def test_busy_keys_survive_the_sweep(clock: FakeMonotonic) -> None:
    limiter = RateLimiter("t", 6, clock=clock)
    for _ in range(6):
        limiter.hit("busy")
    limiter.hit("idle")

    clock.advance(61)
    limiter.hit("other")  # triggers the sweep: "busy" was empty a minute ago, now full
    assert len(limiter) == 1
    for _ in range(6):
        assert limiter.hit("busy") is None
    assert limiter.hit("busy") == 10


def test_table_is_bounded_least_recently_used_first(clock: FakeMonotonic) -> None:
    limiter = RateLimiter("t", 1, clock=clock, max_keys=3)
    for key in ("a", "b", "c"):
        limiter.hit(key)
    limiter.hit("a")  # refused, but "a" is now the most recently used

    limiter.hit("d")

    assert len(limiter) == 3
    assert limiter.hit("a") is not None  # still limited: kept
    assert limiter.hit("b") is None  # evicted: starts again with a full bucket


def test_concurrent_requests_never_exceed_the_limit(clock: FakeMonotonic) -> None:
    limiter = RateLimiter("t", 25, clock=clock)
    results: list[int | None] = []
    lock = threading.Lock()
    barrier = threading.Barrier(20)

    def worker() -> None:
        barrier.wait()
        for _ in range(10):
            outcome = limiter.hit("shared")
            with lock:
                results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 200
    assert results.count(None) == 25


@pytest.mark.parametrize(("per_minute", "max_keys"), [(0, 10), (-1, 10), (5, 0)])
def test_invalid_limiter_arguments(per_minute: int, max_keys: int) -> None:
    with pytest.raises(ValueError):
        RateLimiter("t", per_minute, max_keys=max_keys)


# --- client_ip ------------------------------------------------------------------------------


def scope(peer: str | None, *forwarded: str) -> dict[str, object]:
    return {
        "type": "http",
        "client": (peer, 1234) if peer is not None else None,
        "headers": [(b"x-forwarded-for", value.encode()) for value in forwarded],
    }


PROXIES = parse_networks("10.0.0.0/8 192.168.1.10")


@pytest.mark.parametrize(
    ("peer", "forwarded", "trusted", "expected"),
    [
        ("203.0.113.9", ["1.2.3.4"], (), "203.0.113.9"),  # header ignored by default
        ("203.0.113.9", ["1.2.3.4"], PROXIES, "203.0.113.9"),  # peer is not a proxy
        ("10.0.0.5", ["198.51.100.7"], PROXIES, "198.51.100.7"),
        ("10.0.0.5", ["6.6.6.6, 198.51.100.7"], PROXIES, "198.51.100.7"),  # forged left part
        ("10.0.0.5", ["6.6.6.6", "198.51.100.7"], PROXIES, "198.51.100.7"),  # two headers
        ("10.0.0.5", ["198.51.100.7, 192.168.1.10"], PROXIES, "198.51.100.7"),  # proxy chain
        ("10.0.0.5", ["10.1.1.1, 10.2.2.2"], PROXIES, "10.0.0.5"),  # only proxies
        ("10.0.0.5", ["not-an-ip, 198.51.100.7"], PROXIES, "198.51.100.7"),
        ("10.0.0.5", ["198.51.100.7, garbage"], PROXIES, "10.0.0.5"),  # malformed: the peer
        ("10.0.0.5", [], PROXIES, "10.0.0.5"),
        ("10.0.0.5", ["2001:db8::1"], PROXIES, "2001:db8::1"),
        ("testclient", ["1.2.3.4"], PROXIES, "testclient"),  # not an IP: never trusted
        (None, ["1.2.3.4"], PROXIES, "unknown"),
    ],
)
def test_client_ip(peer: str | None, forwarded: list[str], trusted: tuple, expected: str) -> None:
    assert client_ip(scope(peer, *forwarded), trusted) == expected


def test_trusted_proxies_setting() -> None:
    # The same proxies as FORWARDED_ALLOW_IPS (tests/test_trusted_proxies.py).
    settings = load_settings(
        _env_file=None,
        rate_limit_trusted_proxies="10.0.0.0/24, ::1",
        forwarded_allow_ips="10.0.0.0/24",
    )

    assert settings.rate_limit_trusted_proxies == "10.0.0.0/24 ::1"
    assert load_settings(_env_file=None).rate_limit_trusted_proxies == ""


@pytest.mark.parametrize("value", ["*", "proxy.internal", "10.0.0.0/33", "1.2.3.4.5"])
def test_invalid_trusted_proxies_are_rejected_without_echo(value: str) -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_settings(_env_file=None, rate_limit_trusted_proxies=value)

    assert "RATE_LIMIT_TRUSTED_PROXIES" in str(excinfo.value)
    assert value not in str(excinfo.value)


def test_disabled_rate_limiting_has_no_limiters() -> None:
    limits = RateLimits.from_settings(load_settings(_env_file=None, rate_limit_enabled=False))

    assert (limits.api_user, limits.auth_ip, limits.auth_user) == (None, None, None)


def test_defaults() -> None:
    settings = load_settings(_env_file=None)

    assert settings.rate_limit_enabled is True
    assert settings.rate_limit_api_per_minute == 120
    assert settings.rate_limit_auth_ip_per_minute == 30
    assert settings.rate_limit_auth_user_per_minute == 10
    assert settings.rate_limit_max_keys == 10_000


# --- the API ---------------------------------------------------------------------------------


def settings_for(**limits: object) -> Settings:
    return load_settings(
        _env_file=None,
        app_env="test",
        travelpayouts_marker=FAKE_MARKER,
        **FAKE_SECRETS,
        **limits,
    )


@pytest.fixture
def db() -> FakeDatabase:
    database = FakeDatabase(Clock())
    with database.unit_of_work() as repo:
        repo.get_or_create(TELEGRAM_ID, "fr")
        repo.get_or_create(OTHER_TELEGRAM_ID, "de")
    return database


def bearer(db: FakeDatabase, telegram_user_id: int = TELEGRAM_ID) -> dict[str, str]:
    token = tokens.issue(db.users[telegram_user_id].id, telegram_user_id, now=NOW).token
    return {"Authorization": f"Bearer {token}"}


class HealthyDatabase:
    """A database probe that answers at once (no real PostgreSQL in unit tests)."""

    async def ping(self, timeout: float) -> None:
        return None


def client_for(
    settings: Settings,
    users: object,
    clock: FakeMonotonic,
    peer: tuple[str, int] = ("testclient", 50000),
) -> TestClient:
    limits = RateLimits.from_settings(settings, clock=clock)
    app = create_app(
        settings,
        HealthyDatabase(),
        users=users,  # type: ignore[arg-type]
        clock=lambda: NOW,
        rate_limits=limits,
    )
    return TestClient(app, raise_server_exceptions=False, client=peer)


def assert_429(response: object, retry_after: int) -> None:
    assert response.status_code == 429  # type: ignore[attr-defined]
    assert response.json() == RATE_LIMITED  # type: ignore[attr-defined]
    assert response.headers["retry-after"] == str(retry_after)  # type: ignore[attr-defined]
    assert response.headers["x-content-type-options"] == "nosniff"  # type: ignore[attr-defined]


def places(test_client: TestClient, headers: dict[str, str]) -> object:
    return test_client.get("/api/v1/places", params={"q": "GVA"}, headers=headers)


def test_private_api_is_limited_per_user(db: FakeDatabase, clock: FakeMonotonic) -> None:
    settings = settings_for(rate_limit_api_per_minute=3)
    with client_for(settings, UsersService(db.unit_of_work), clock) as test_client:
        first = [places(test_client, bearer(db)).status_code for _ in range(3)]
        limited = places(test_client, bearer(db))
        other_user = places(test_client, bearer(db, OTHER_TELEGRAM_ID))
        clock.advance(20)
        again = places(test_client, bearer(db))

    assert first == [200, 200, 200]
    assert_429(limited, 20)  # 3 per minute: one every 20 s
    assert other_user.status_code == 200
    assert again.status_code == 200


def test_the_limit_covers_every_private_route(db: FakeDatabase, clock: FakeMonotonic) -> None:
    settings = settings_for(rate_limit_api_per_minute=2)
    with client_for(settings, UsersService(db.unit_of_work), clock) as test_client:
        assert places(test_client, bearer(db)).status_code == 200
        assert test_client.get("/api/v1/unknown", headers=bearer(db)).status_code == 404
        assert_429(test_client.get("/api/v1/unknown", headers=bearer(db)), 30)
        assert_429(places(test_client, bearer(db)), 30)


class CountingLookup:
    def __init__(self, users: UsersService) -> None:
        self.users = users
        self.calls = 0

    def get(self, telegram_user_id: int) -> UserProfile | None:
        self.calls += 1
        return self.users.get(telegram_user_id)

    def open_app(self, telegram_user_id: int, code: str | None) -> UserProfile | None:
        self.calls += 1
        return self.users.open_app(telegram_user_id, code)


def test_limited_requests_do_not_reach_the_database(db: FakeDatabase, clock: FakeMonotonic) -> None:
    lookup = CountingLookup(UsersService(db.unit_of_work))
    with client_for(settings_for(rate_limit_api_per_minute=2), lookup, clock) as test_client:
        statuses = [places(test_client, bearer(db)).status_code for _ in range(5)]

    assert statuses == [200, 200, 429, 429, 429]
    assert lookup.calls == 2


def test_invalid_tokens_are_refused_first_and_do_not_count(
    db: FakeDatabase, clock: FakeMonotonic
) -> None:
    settings = settings_for(rate_limit_api_per_minute=1)
    with client_for(settings, UsersService(db.unit_of_work), clock) as test_client:
        broken = [places(test_client, {"Authorization": "Bearer v1.x.y"}) for _ in range(5)]
        missing = places(test_client, {})
        valid = places(test_client, bearer(db))

    assert {r.status_code for r in broken} == {401}  # type: ignore[attr-defined]
    assert missing.status_code == 401  # type: ignore[attr-defined]
    assert valid.status_code == 200  # type: ignore[attr-defined]


def auth(test_client: TestClient, value: str, headers: dict[str, str] | None = None) -> object:
    return test_client.post("/api/v1/auth/telegram", json={"init_data": value}, headers=headers)


def test_auth_is_limited_per_ip_before_init_data(db: FakeDatabase, clock: FakeMonotonic) -> None:
    settings = settings_for(rate_limit_auth_ip_per_minute=3, rate_limit_auth_user_per_minute=100)
    with client_for(settings, UsersService(db.unit_of_work), clock) as test_client:
        bad_body = test_client.post(
            "/api/v1/auth/telegram", content=b"[]", headers={"Content-Type": "application/json"}
        )
        forged = auth(test_client, "forged")
        valid = auth(test_client, init_data())
        limited_valid = auth(test_client, init_data())
        limited_bad = test_client.post("/api/v1/auth/telegram", content=b"x")

    assert [r.status_code for r in (bad_body, forged, valid)] == [400, 401, 200]  # type: ignore[attr-defined]
    assert_429(limited_valid, 20)  # every attempt counts, valid or not
    assert_429(limited_bad, 20)  # checked before the body is read


def test_auth_ip_limit_ignores_forged_forwarded_for(db: FakeDatabase, clock: FakeMonotonic) -> None:
    settings = settings_for(rate_limit_auth_ip_per_minute=2)
    peer = ("203.0.113.9", 4321)
    with client_for(settings, UsersService(db.unit_of_work), clock, peer) as test_client:
        statuses = [
            auth(test_client, "forged", {"X-Forwarded-For": f"198.51.100.{n}"}).status_code
            for n in range(5)
        ]

    assert statuses == [401, 401, 429, 429, 429]


def test_auth_ip_behind_a_trusted_proxy(db: FakeDatabase, clock: FakeMonotonic) -> None:
    settings = settings_for(
        rate_limit_auth_ip_per_minute=1,
        rate_limit_trusted_proxies="10.0.0.5",
        forwarded_allow_ips="10.0.0.5",
    )
    proxy = ("10.0.0.5", 4321)
    with client_for(settings, UsersService(db.unit_of_work), clock, proxy) as test_client:
        a1 = auth(test_client, "forged", {"X-Forwarded-For": "198.51.100.1"})
        a2 = auth(test_client, "forged", {"X-Forwarded-For": "198.51.100.1"})
        b1 = auth(test_client, "forged", {"X-Forwarded-For": "198.51.100.2"})
        # A client cannot escape by prepending its own value: the proxy appended the real one.
        spoof = auth(test_client, "forged", {"X-Forwarded-For": "1.1.1.1, 198.51.100.1"})

    assert a1.status_code == 401  # type: ignore[attr-defined]
    assert_429(a2, 60)
    assert b1.status_code == 401  # type: ignore[attr-defined]
    assert_429(spoof, 60)


def test_auth_is_limited_per_telegram_user_after_the_signature(
    db: FakeDatabase, clock: FakeMonotonic
) -> None:
    settings = settings_for(rate_limit_auth_ip_per_minute=100, rate_limit_auth_user_per_minute=2)
    lookup = CountingLookup(UsersService(db.unit_of_work))
    with client_for(settings, lookup, clock) as test_client:
        forged = [
            auth(test_client, init_data(bot_token="fake-other-telegram-token-for-tests-0013"))
            for _ in range(5)
        ]
        ok = [auth(test_client, init_data()).status_code for _ in range(2)]
        limited = auth(test_client, init_data())
        other = auth(test_client, init_data(user={"id": OTHER_TELEGRAM_ID}))

    assert {r.status_code for r in forged} == {401}  # type: ignore[attr-defined]
    assert ok == [200, 200]  # forged attempts did not use this user's limit
    assert_429(limited, 30)
    assert other.status_code == 200  # type: ignore[attr-defined]
    assert lookup.calls == 3  # the limited request never reached the database


def test_errors_keep_counting_and_the_limiter_never_breaks(clock: FakeMonotonic) -> None:
    class FailingLookup:
        def open_app(self, telegram_user_id: int, code: str | None) -> UserProfile | None:
            raise OperationalError("SELECT", {}, Exception("db down"))

    settings = settings_for(rate_limit_auth_user_per_minute=2)
    with client_for(settings, FailingLookup(), clock) as test_client:
        statuses = [auth(test_client, init_data()).status_code for _ in range(3)]

    assert statuses == [503, 503, 429]


def test_disabled_rate_limiting(db: FakeDatabase, clock: FakeMonotonic) -> None:
    settings = settings_for(rate_limit_enabled=False)
    with client_for(settings, UsersService(db.unit_of_work), clock) as test_client:
        statuses = {places(test_client, bearer(db)).status_code for _ in range(200)}

    assert statuses == {200}


@pytest.mark.parametrize("path", ["/health", "/ready", "/api/v1/health", "/api/v1/ready"])
def test_health_and_ready_are_never_limited(
    db: FakeDatabase, clock: FakeMonotonic, path: str
) -> None:
    settings = settings_for(
        rate_limit_api_per_minute=1,
        rate_limit_auth_ip_per_minute=1,
        rate_limit_auth_user_per_minute=1,
    )
    with client_for(settings, UsersService(db.unit_of_work), clock) as test_client:
        auth(test_client, "forged")  # use up the IP limit
        statuses = {test_client.get(path).status_code for _ in range(50)}

    assert statuses == {200}


def test_concurrent_api_requests(db: FakeDatabase, clock: FakeMonotonic) -> None:
    settings = settings_for(rate_limit_api_per_minute=10)
    statuses: list[int] = []
    lock = threading.Lock()
    with client_for(settings, UsersService(db.unit_of_work), clock) as test_client:
        headers = bearer(db)

        def worker() -> None:
            for _ in range(5):
                code = places(test_client, headers).status_code  # type: ignore[attr-defined]
                with lock:
                    statuses.append(code)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert len(statuses) == 30
    assert statuses.count(200) == 10
    assert statuses.count(429) == 20


def test_no_secrets_or_personal_data_in_rate_limit_logs(
    db: FakeDatabase, clock: FakeMonotonic, caplog: pytest.LogCaptureFixture
) -> None:
    settings = settings_for(rate_limit_api_per_minute=1, rate_limit_auth_ip_per_minute=1)
    peer = ("203.0.113.9", 4321)
    value = init_data()
    with (
        caplog.at_level(logging.DEBUG),
        client_for(settings, UsersService(db.unit_of_work), clock, peer) as test_client,
    ):
        headers = bearer(db)
        places(test_client, headers)
        limited = places(test_client, headers)
        auth(test_client, value)
        limited_auth = auth(test_client, value)

    assert limited.status_code == 429  # type: ignore[attr-defined]
    assert limited_auth.status_code == 429  # type: ignore[attr-defined]
    assert "rate limit exceeded" in caplog.text
    token = headers["Authorization"].split()[1]
    for secret in (token, value, BOT_TOKEN, "203.0.113.9", str(TELEGRAM_ID)):
        assert secret not in caplog.text
        assert secret not in limited.text  # type: ignore[attr-defined]
