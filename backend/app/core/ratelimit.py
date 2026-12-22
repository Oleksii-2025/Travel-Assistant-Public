"""In-memory rate limiting.

Token buckets: a key may make ``per_minute`` requests at once, and regains one request
every ``60 / per_minute`` seconds. A refused request gets ``Retry-After`` = the seconds
until the next request is allowed (at least 1).

Limits (``RateLimits``):

* ``api_user`` — every private ``/api/v1`` request, keyed by ``users.id`` from the session
  token, checked right after the token signature (before the database);
* ``auth_ip`` — ``POST /api/v1/auth/telegram``, keyed by the client IP, checked before the
  request body and initData are looked at;
* ``auth_user`` — the same endpoint, keyed by the Telegram user ID, checked right after
  the initData signature is verified (before the database);
* ``guest_ip`` / ``guest_search_ip`` — requests of website guests, keyed by
  ``client_network``: all of them, and the searches that may reach a provider; a guest
  session is free, so it is never the key;
* ``out_ip`` — the public redirect ``GET /out``, keyed by the client IP,
  checked before the query string is looked at.

Known limits of this implementation (see also the README):

* state lives in the memory of ONE process: with several workers or instances every
  process counts separately (N processes allow N times the limit), and a restart resets
  all counters; a shared store (e.g. Redis) or proxy-level limits are needed then;
* memory is bounded by ``max_keys`` per limiter: fully refilled buckets are swept, and
  when the table is still full the least recently used keys are evicted — under a flood of
  distinct keys (many IPs) an evicted key starts again with a full bucket;
* IP-based limits only see the address the ASGI server reports; ``X-Forwarded-For`` is used
  only when the direct peer is in ``RATE_LIMIT_TRUSTED_PROXIES`` (see ``client_ip``).

Keys are kept in memory only and never logged.
"""

from __future__ import annotations

import ipaddress
import math
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from starlette.datastructures import Headers
from starlette.types import Scope

from app.core.config import Settings

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

WINDOW_SECONDS = 60.0  # per_minute buckets refill completely within one minute


@dataclass(slots=True)
class _Bucket:
    tokens: float
    updated: float


class RateLimiter:
    """One token-bucket limiter; thread-safe (used from worker threads and the event loop)."""

    def __init__(
        self,
        name: str,
        per_minute: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 10_000,
    ) -> None:
        if per_minute < 1 or max_keys < 1:
            raise ValueError("per_minute and max_keys must be positive")
        self.name = name
        self.capacity = float(per_minute)
        self.rate = per_minute / WINDOW_SECONDS  # tokens per second
        self.max_keys = max_keys
        self._clock = clock
        self._buckets: OrderedDict[object, _Bucket] = OrderedDict()
        self._lock = threading.Lock()
        self._last_sweep = clock()

    def hit(self, key: object) -> int | None:
        """Count one request for ``key``: ``None`` if allowed, else ``Retry-After`` seconds."""
        with self._lock:
            now = self._clock()
            self._maybe_sweep(now)
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = _Bucket(self.capacity, now)
                self._buckets[key] = bucket
                while len(self._buckets) > self.max_keys:
                    self._buckets.popitem(last=False)  # least recently used
            else:
                elapsed = max(0.0, now - bucket.updated)
                bucket.tokens = min(self.capacity, bucket.tokens + elapsed * self.rate)
                bucket.updated = now
                self._buckets.move_to_end(key)
            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return None
            return max(1, math.ceil((1.0 - bucket.tokens) / self.rate))

    def __len__(self) -> int:
        with self._lock:
            return len(self._buckets)

    def sweep(self) -> int:
        """Remove buckets that have refilled completely; returns how many were removed."""
        with self._lock:
            return self._sweep(self._clock())

    def _maybe_sweep(self, now: float) -> None:
        if now - self._last_sweep >= WINDOW_SECONDS or len(self._buckets) >= self.max_keys:
            self._sweep(now)

    def _sweep(self, now: float) -> int:
        self._last_sweep = now
        # A bucket that has refilled completely is the same as no bucket: drop it.
        stale = [
            key
            for key, bucket in self._buckets.items()
            if bucket.tokens + max(0.0, now - bucket.updated) * self.rate >= self.capacity
        ]
        for key in stale:
            del self._buckets[key]
        return len(stale)


def parse_networks(value: str) -> tuple[IPNetwork, ...]:
    """``RATE_LIMIT_TRUSTED_PROXIES``: IPs or CIDRs separated by spaces or commas."""
    return tuple(
        ipaddress.ip_network(item, strict=False) for item in value.replace(",", " ").split()
    )


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _trusted(address: str, networks: Sequence[IPNetwork]) -> bool:
    ip = _parse_ip(address)
    return ip is not None and any(ip in network for network in networks)


def client_ip(scope: Scope, trusted_proxies: Sequence[IPNetwork]) -> str:
    """The client address for IP-based limits.

    The direct peer (``scope["client"]``) unless it is a trusted proxy; then the
    ``X-Forwarded-For`` chain is read from the right, skipping trusted proxies, and the
    first untrusted address is the client. A malformed chain falls back to the peer, so a
    client can never pick its own key by sending the header. With no trusted proxies
    (the default) the header is ignored entirely.
    """
    client = scope.get("client")
    peer = str(client[0]) if client else "unknown"
    if not trusted_proxies or not _trusted(peer, trusted_proxies):
        return peer
    forwarded = ",".join(Headers(scope=scope).getlist("x-forwarded-for"))
    chain = [part.strip() for part in forwarded.split(",") if part.strip()]
    for address in reversed(chain):
        ip = _parse_ip(address)
        if ip is None:
            return peer
        if not any(ip in network for network in trusted_proxies):
            return str(ip)
    return peer


def client_network(address: str) -> str:
    """The key of a guest: the IPv4 address, or the /64 of an IPv6 address (one customer
    usually holds a whole /64 and could change the address for every request)."""
    ip = _parse_ip(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return address


@dataclass(frozen=True, slots=True)
class RateLimits:
    """The app's limiters; ``None`` limiters mean rate limiting is disabled."""

    api_user: RateLimiter | None
    auth_ip: RateLimiter | None
    auth_user: RateLimiter | None
    trusted_proxies: tuple[IPNetwork, ...] = ()
    out_ip: RateLimiter | None = None
    guest_ip: RateLimiter | None = None
    guest_search_ip: RateLimiter | None = None

    @classmethod
    def from_settings(
        cls, settings: Settings, *, clock: Callable[[], float] = time.monotonic
    ) -> RateLimits:
        proxies = parse_networks(settings.rate_limit_trusted_proxies)
        if not settings.rate_limit_enabled:
            return cls(None, None, None, proxies)
        keys = settings.rate_limit_max_keys
        return cls(
            api_user=RateLimiter(
                "api_user", settings.rate_limit_api_per_minute, clock=clock, max_keys=keys
            ),
            auth_ip=RateLimiter(
                "auth_ip", settings.rate_limit_auth_ip_per_minute, clock=clock, max_keys=keys
            ),
            auth_user=RateLimiter(
                "auth_user", settings.rate_limit_auth_user_per_minute, clock=clock, max_keys=keys
            ),
            trusted_proxies=proxies,
            out_ip=RateLimiter(
                "out_ip", settings.rate_limit_out_ip_per_minute, clock=clock, max_keys=keys
            ),
            guest_ip=RateLimiter(
                "guest_ip", settings.rate_limit_guest_per_minute, clock=clock, max_keys=keys
            ),
            guest_search_ip=RateLimiter(
                "guest_search_ip",
                settings.rate_limit_guest_search_per_minute,
                clock=clock,
                max_keys=keys,
            ),
        )

    def limiters(self) -> Iterable[RateLimiter]:
        candidates = (
            self.api_user,
            self.auth_ip,
            self.auth_user,
            self.out_ip,
            self.guest_ip,
            self.guest_search_ip,
        )
        return [lim for lim in candidates if lim is not None]
