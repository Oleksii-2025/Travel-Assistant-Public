"""The public signed redirect ``GET /out``.

Covers the redirect itself, the single 400 answer for every invalid link (forged or
tampered signatures, expired or over-long TTL, duplicate / missing / extra parameters,
malformed query strings, allowlist bypasses), 503 without a usable key, the per-IP limit,
independence from every ``TRAVELPAYOUTS_*`` setting, absolute links from ``MINIAPP_URL``
and logs without link data.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.core.config import FEATURE_REQUIREMENTS, Feature, Settings, load_settings
from app.core.ratelimit import RateLimits
from app.main import create_app
from app.modules.outbound.links import OutboundLinkBuilder
from app.modules.outbound.router import INVALID_PAGE, MAX_QUERY_BYTES, UNAVAILABLE_PAGE
from app.modules.outbound.signing import LINK_TTL, OutboundLinkError, OutboundSigner
from tests.fakes import FAKE_MARKER, FAKE_SECRETS

KEY = FAKE_SECRETS["outbound_signing_key"]
NOW = 1_800_000_000
TARGET = "https://www.sbb.ch/en/timetable?from=a%20b&to=c#top"
MINIAPP_URL = "https://miniapp.example.org/app/"
LANGS = ("fr", "de", "it", "en", "ru")


class MovingClock:
    """Unix time for the app (``clock``) that tests can move."""

    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeMonotonic:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def outbound_only_settings(**extra: object) -> Settings:
    """Only what /out needs: no TRAVELPAYOUTS_*, no Telegram, no database."""
    values: dict[str, object] = {"outbound_signing_key": KEY, "miniapp_url": MINIAPP_URL}
    values.update(extra)
    return load_settings(_env_file=None, app_env="test", **values)


def make_client(
    settings: Settings,
    clock: MovingClock | None = None,
    *,
    peer: tuple[str, int] = ("testclient", 50000),
    monotonic: FakeMonotonic | None = None,
) -> TestClient:
    limits = RateLimits.from_settings(settings, clock=monotonic or FakeMonotonic())
    app = create_app(settings, clock=clock or MovingClock(), rate_limits=limits)
    return TestClient(app, raise_server_exceptions=False, client=peer)


@pytest.fixture
def clock() -> MovingClock:
    return MovingClock()


@pytest.fixture
def client(clock: MovingClock) -> Iterator[TestClient]:
    with make_client(outbound_only_settings(), clock) as test_client:
        yield test_client


def sig_for(u: str, exp: str, key: str = KEY) -> str:
    digest = hmac.new(key.encode(), f"out.v1\n{u}\n{exp}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def query(*pairs: tuple[str, str]) -> str:
    return urlencode(list(pairs), quote_via=quote)


def valid_pairs(u: str = TARGET, exp: int = NOW + LINK_TTL) -> list[tuple[str, str]]:
    return [("u", u), ("exp", str(exp)), ("sig", sig_for(u, str(exp)))]


def get_out(test_client: TestClient, raw_query: str | None, **kwargs: object) -> object:
    path = "/out" if raw_query is None else f"/out?{raw_query}"
    return test_client.get(path, follow_redirects=False, **kwargs)  # type: ignore[arg-type]


def assert_invalid(response: object) -> None:
    assert response.status_code == 400  # type: ignore[attr-defined]
    assert response.text == INVALID_PAGE  # type: ignore[attr-defined]
    headers = response.headers  # type: ignore[attr-defined]
    assert "location" not in headers
    assert headers["content-type"] == "text/html; charset=utf-8"
    assert headers["cache-control"] == "no-store"
    assert headers["x-content-type-options"] == "nosniff"


# --- the redirect -----------------------------------------------------------------------------


def test_a_valid_link_redirects_to_exactly_the_signed_url(client: TestClient) -> None:
    response = get_out(client, query(*valid_pairs()))

    assert response.status_code == 302  # type: ignore[attr-defined]
    assert response.headers["location"] == TARGET  # type: ignore[attr-defined]
    assert response.headers["cache-control"] == "no-store"  # type: ignore[attr-defined]
    assert response.headers["x-content-type-options"] == "nosniff"  # type: ignore[attr-defined]
    assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"  # type: ignore[attr-defined]
    assert "set-cookie" not in response.headers  # type: ignore[attr-defined]


def test_parameter_order_does_not_matter(client: TestClient) -> None:
    u, exp, sig = valid_pairs()

    assert get_out(client, query(sig, u, exp)).status_code == 302  # type: ignore[attr-defined]


def test_the_builder_link_round_trips(client: TestClient, clock: MovingClock) -> None:
    builder: OutboundLinkBuilder = client.app.state.outbound_links  # type: ignore[attr-defined]
    link = builder.link(TARGET, now=clock())
    parts = urlsplit(link)

    response = get_out(client, parts.query)

    assert response.headers["location"] == TARGET  # type: ignore[attr-defined]


def test_no_session_is_needed_and_a_bearer_token_is_ignored(client: TestClient) -> None:
    headers = {"Authorization": "Bearer v1.forged.token"}

    assert get_out(client, query(*valid_pairs()), headers=headers).status_code == 302  # type: ignore[attr-defined]


def test_out_is_outside_the_api_and_not_in_openapi(client: TestClient) -> None:
    assert "/out" not in client.get("/openapi.json").json()["paths"]
    assert client.get("/api/v1/out", follow_redirects=False).status_code == 401


def test_only_get_is_allowed(client: TestClient) -> None:
    response = client.post(f"/out?{query(*valid_pairs())}", follow_redirects=False)

    assert response.status_code == 405
    assert "location" not in response.headers


# --- one answer for every invalid link -----------------------------------------------------------


def test_forged_signature_is_refused(client: TestClient) -> None:
    exp = str(NOW + 60)
    other_key = "fake-other-outbound-signing-key-for-tests-0020"

    assert_invalid(
        get_out(
            client, query(("u", TARGET), ("exp", exp), ("sig", sig_for(TARGET, exp, other_key)))
        )
    )
    assert_invalid(get_out(client, query(("u", TARGET), ("exp", exp), ("sig", "A" * 43))))


def test_tampered_parameters_are_refused(client: TestClient) -> None:
    u, exp, sig = valid_pairs()

    assert_invalid(get_out(client, query(("u", "https://www.sbb.ch/other"), exp, sig)))
    assert_invalid(get_out(client, query(u, ("exp", str(int(exp[1]) + 1)), sig)))
    assert_invalid(get_out(client, query(u, exp, ("sig", sig[1][::-1]))))


def test_expired_link_is_refused(client: TestClient, clock: MovingClock) -> None:
    pairs = valid_pairs(exp=NOW + 10)
    assert get_out(client, query(*pairs)).status_code == 302  # type: ignore[attr-defined]

    clock.now = NOW + 10
    assert_invalid(get_out(client, query(*pairs)))
    clock.now = NOW + 10 + 86_400
    assert_invalid(get_out(client, query(*pairs)))


def test_link_with_a_ttl_over_24_hours_is_refused(client: TestClient) -> None:
    assert get_out(client, query(*valid_pairs(exp=NOW + 86_400))).status_code == 302  # type: ignore[attr-defined]
    assert_invalid(get_out(client, query(*valid_pairs(exp=NOW + 86_401))))
    assert_invalid(get_out(client, query(*valid_pairs(exp=NOW + 30 * 86_400))))


@pytest.mark.parametrize("name", ["u", "exp", "sig"])
def test_repeated_parameters_are_refused(client: TestClient, name: str) -> None:
    pairs = valid_pairs()
    repeated = next(pair for pair in pairs if pair[0] == name)

    assert_invalid(get_out(client, query(*pairs, repeated)))  # same value twice
    assert_invalid(get_out(client, query(*pairs, (name, "x"))))  # another value


def test_a_second_target_cannot_be_smuggled_in(client: TestClient) -> None:
    pairs = valid_pairs()

    assert_invalid(get_out(client, query(("u", "https://evil.example/"), *pairs)))
    assert_invalid(get_out(client, query(*pairs, ("u", "https://evil.example/"))))


@pytest.mark.parametrize(
    "extra", [("next", "https://evil.example/"), ("redirect", "x"), ("", ""), ("U", TARGET)]
)
def test_extra_parameters_are_refused(client: TestClient, extra: tuple[str, str]) -> None:
    assert_invalid(get_out(client, query(*valid_pairs(), extra)))


@pytest.mark.parametrize("missing", ["u", "exp", "sig"])
def test_missing_parameters_are_refused(client: TestClient, missing: str) -> None:
    pairs = [pair for pair in valid_pairs() if pair[0] != missing]

    assert_invalid(get_out(client, query(*pairs)))


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "&",
        "u",
        "u=&exp=&sig=",
        "u&exp&sig",
        "%ff=1",
        "u=%ff&exp=1&sig=x",
        "u=%C3%A9&exp=1&sig=x",
    ],
)
def test_malformed_query_strings_are_refused(client: TestClient, raw: str | None) -> None:
    assert_invalid(get_out(client, raw))


def test_alternative_separators_and_encodings_are_refused(client: TestClient) -> None:
    u, exp, sig = valid_pairs()
    good = query(u, exp, sig)

    assert_invalid(get_out(client, good.replace("&", ";")))  # ';' is not a separator
    assert_invalid(get_out(client, good + "&"))  # empty field
    assert_invalid(get_out(client, "&" + good))
    # "+" means a space in a query string: the target is no longer the signed one.
    plus = query(("u", "https://www.sbb.ch/a b"), exp, sig).replace("%20", "+")
    assert_invalid(get_out(client, plus))


def test_over_long_query_strings_are_refused(client: TestClient) -> None:
    long_u = "https://www.sbb.ch/" + "a" * 2029  # 2048 characters: the longest target
    within = query(*valid_pairs(u=long_u))
    assert len(within) <= MAX_QUERY_BYTES
    assert get_out(client, within).status_code == 302  # type: ignore[attr-defined]

    too_long_u = long_u + "a"
    assert_invalid(get_out(client, query(*valid_pairs(u=too_long_u))))
    padded = query(*valid_pairs()) + "&pad=" + "a" * MAX_QUERY_BYTES
    assert_invalid(get_out(client, padded))


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/",
        "http://www.sbb.ch/",
        "https://www.sbb.ch@evil.example/",
        "https://www.sbb.ch.evil.example/",
        "https://www.sbb.ch:443/",
        "https://WWW.SBB.CH/",
        "https://www.sbb.ch./",
        "https://evil.example\\@www.sbb.ch/",
        "//evil.example/",
        "/relative",
        "javascript:alert(1)",
        "https://www.sbb.ch/\r\nSet-Cookie: a=b",
    ],
)
def test_signed_targets_off_the_allowlist_are_never_redirected_to(
    client: TestClient, target: str
) -> None:
    # Even with a correct signature (e.g. a leaked key) the allowlist in code decides.
    assert_invalid(get_out(client, query(*valid_pairs(u=target))))


@pytest.mark.parametrize("target", ["https://evil.example/", TARGET])
def test_unsigned_targets_are_refused(client: TestClient, target: str) -> None:
    assert_invalid(get_out(client, query(("u", target))))
    assert_invalid(get_out(client, query(("u", target), ("exp", str(NOW + 60)), ("sig", ""))))


def test_the_error_page_is_static_html_without_scripts(client: TestClient) -> None:
    response = get_out(client, query(("u", "https://evil.example/<b>"), ("exp", "1"), ("sig", "x")))
    body = response.text  # type: ignore[attr-defined]

    assert_invalid(response)
    lowered = body.lower()
    for forbidden in ("<script", "style", "onload", "onerror", "javascript:", "<form", "<a "):
        assert forbidden not in lowered
    for lang in LANGS:
        assert f'<p lang="{lang}">' in body
    assert "evil.example" not in body
    assert response.headers["content-security-policy-report-only"].startswith(  # type: ignore[attr-defined]
        "default-src 'none'"
    )


# --- 503 without a usable key -------------------------------------------------------------------


@pytest.mark.parametrize("key", [None, "short-dev-key"])
def test_without_a_usable_key_the_app_starts_and_out_answers_503(
    key: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    settings = outbound_only_settings(outbound_signing_key=key)
    with caplog.at_level(logging.INFO), make_client(settings) as test_client:
        health = test_client.get("/health")
        response = get_out(test_client, query(*valid_pairs()))

    assert health.status_code == 200
    assert test_client.app.state.outbound_signer is None  # type: ignore[attr-defined]
    assert test_client.app.state.outbound_links is None  # type: ignore[attr-defined]
    assert response.status_code == 503  # type: ignore[attr-defined]
    assert response.text == UNAVAILABLE_PAGE  # type: ignore[attr-defined]
    assert "location" not in response.headers  # type: ignore[attr-defined]
    assert response.headers["cache-control"] == "no-store"  # type: ignore[attr-defined]
    if key:
        assert key not in caplog.text


# --- rate limit -------------------------------------------------------------------------------


def test_out_is_limited_per_ip_before_the_query_is_read() -> None:
    settings = outbound_only_settings(rate_limit_out_ip_per_minute=2)
    monotonic = FakeMonotonic()
    with make_client(settings, monotonic=monotonic, peer=("203.0.113.9", 4321)) as test_client:
        ok = get_out(test_client, query(*valid_pairs()))
        bad = get_out(test_client, "garbage")
        limited = get_out(test_client, query(*valid_pairs()))
        limited_long = get_out(test_client, "a" * 10_000)
        forged_xff = get_out(
            test_client, query(*valid_pairs()), headers={"X-Forwarded-For": "198.51.100.7"}
        )
        monotonic.now += 30
        again = get_out(test_client, query(*valid_pairs()))

    assert ok.status_code == 302  # type: ignore[attr-defined]
    assert bad.status_code == 400  # type: ignore[attr-defined]
    for response in (limited, limited_long, forged_xff):
        assert response.status_code == 429  # type: ignore[attr-defined]
        assert response.headers["retry-after"] == "30"  # type: ignore[attr-defined]
        assert response.text == UNAVAILABLE_PAGE  # type: ignore[attr-defined]
        assert "location" not in response.headers  # type: ignore[attr-defined]
    assert again.status_code == 302  # type: ignore[attr-defined]


def test_out_limit_is_separate_from_the_auth_limit() -> None:
    settings = outbound_only_settings(
        rate_limit_out_ip_per_minute=1, rate_limit_auth_ip_per_minute=1
    )
    with make_client(settings) as test_client:
        test_client.post("/api/v1/auth/telegram", json={"init_data": "x"})
        first = get_out(test_client, query(*valid_pairs()))
        second = get_out(test_client, query(*valid_pairs()))

    assert first.status_code == 302  # type: ignore[attr-defined]
    assert second.status_code == 429  # type: ignore[attr-defined]


def test_default_out_limit_is_60_per_minute() -> None:
    settings = load_settings(_env_file=None)
    limits = RateLimits.from_settings(settings)

    assert settings.rate_limit_out_ip_per_minute == 60
    assert limits.out_ip is not None
    assert limits.out_ip.capacity == 60
    assert limits.out_ip in list(limits.limiters())


def test_disabled_rate_limiting_disables_the_out_limit(clock: MovingClock) -> None:
    settings = outbound_only_settings(rate_limit_enabled=False)
    with make_client(settings, clock) as test_client:
        statuses = {get_out(test_client, query(*valid_pairs())).status_code for _ in range(70)}  # type: ignore[attr-defined]

    assert RateLimits.from_settings(settings).out_ip is None
    assert statuses == {302}


# --- independence from Travelpayouts -------------------------------------------------------------


def test_outbound_redirect_requires_no_travelpayouts_setting() -> None:
    names = FEATURE_REQUIREMENTS[Feature.OUTBOUND_REDIRECT]

    assert names == ("outbound_signing_key",)
    assert not any(name.startswith("travelpayouts") for name in names)
    load_settings(_env_file=None, app_env="production", outbound_signing_key=KEY).require(
        Feature.OUTBOUND_REDIRECT
    )


def test_aviation_requirements_are_unchanged() -> None:
    assert FEATURE_REQUIREMENTS[Feature.OUTBOUND_LINKS] == (
        "travelpayouts_marker",
        "outbound_signing_key",
    )
    assert FEATURE_REQUIREMENTS[Feature.FLIGHTS] == ("travelpayouts_api_token",)


@pytest.mark.parametrize("with_travelpayouts", [False, True])
def test_redirect_is_the_same_with_or_without_travelpayouts_settings(
    with_travelpayouts: bool,
) -> None:
    extra: dict[str, object] = {}
    if with_travelpayouts:
        extra = {
            "travelpayouts_marker": FAKE_MARKER,
            "travelpayouts_api_token": FAKE_SECRETS["travelpayouts_api_token"],
        }
    settings = outbound_only_settings(**extra)
    with make_client(settings) as test_client:
        link = test_client.app.state.outbound_links.link(TARGET, now=NOW)  # type: ignore[attr-defined]
        response = get_out(test_client, urlsplit(link).query)

    location = response.headers["location"]  # type: ignore[attr-defined]
    assert location == TARGET
    for text in (link, location):
        assert FAKE_MARKER not in text
        assert "marker" not in text
        assert "trs" not in text
        assert "travelpayouts" not in text.lower()


def test_signed_link_does_not_depend_on_travelpayouts_settings() -> None:
    plain = outbound_only_settings()
    with_tp = outbound_only_settings(
        travelpayouts_marker=FAKE_MARKER,
        travelpayouts_api_token=FAKE_SECRETS["travelpayouts_api_token"],
    )
    signer_a = OutboundSigner.from_settings(plain)
    signer_b = OutboundSigner.from_settings(with_tp)

    builder_a = OutboundLinkBuilder.from_settings(plain, signer_a)
    builder_b = OutboundLinkBuilder.from_settings(with_tp, signer_b)
    assert builder_a is not None and builder_b is not None
    assert builder_a.link(TARGET, now=NOW) == builder_b.link(TARGET, now=NOW)


# --- absolute links from MINIAPP_URL -----------------------------------------------------------


def test_links_use_the_origin_of_miniapp_url_only() -> None:
    settings = outbound_only_settings(miniapp_url="https://miniapp.example.org:8443/app/x")
    builder = OutboundLinkBuilder.from_settings(settings, OutboundSigner.from_settings(settings))

    assert builder is not None
    link = builder.link(TARGET, now=NOW)
    parts = urlsplit(link)
    assert builder.origin == "https://miniapp.example.org:8443"
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "miniapp.example.org:8443", "/out")
    # u is fully percent-encoded, so its own "&", "?", "#" and "/" cannot split the link.
    assert parts.query.startswith("u=https%3A%2F%2Fwww.sbb.ch%2Fen%2Ftimetable%3Ffrom%3Da%2520b%26")
    assert parts.query.count("&") == 2
    assert parts.fragment == ""


def test_no_links_without_miniapp_url() -> None:
    settings = outbound_only_settings(miniapp_url=None)

    with make_client(settings) as test_client:
        assert test_client.app.state.outbound_signer is not None  # type: ignore[attr-defined]
        assert test_client.app.state.outbound_links is None  # type: ignore[attr-defined]
        # /out itself still works: it never needs the origin.
        assert get_out(test_client, query(*valid_pairs())).status_code == 302  # type: ignore[attr-defined]


def test_request_headers_never_change_the_link_origin(client: TestClient) -> None:
    # The builder takes no request at all; spoofed headers on /out change nothing either.
    headers = {"Host": "evil.example", "X-Forwarded-Host": "evil.example"}
    response = get_out(client, query(*valid_pairs()), headers=headers)
    builder: OutboundLinkBuilder = client.app.state.outbound_links  # type: ignore[attr-defined]

    assert response.headers["location"] == TARGET  # type: ignore[attr-defined]
    assert builder.link(TARGET, now=NOW).startswith("https://miniapp.example.org/out?")


def test_builder_refuses_targets_off_the_allowlist(client: TestClient) -> None:
    builder: OutboundLinkBuilder = client.app.state.outbound_links  # type: ignore[attr-defined]

    with pytest.raises(OutboundLinkError):
        builder.link("https://evil.example/", now=NOW)


# --- Mini App serving keeps /out ------------------------------------------------------------------


def test_out_keeps_priority_over_the_mini_app(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>x</title>", encoding="utf-8")
    settings = outbound_only_settings(miniapp_dist_path=str(dist))

    with make_client(settings) as test_client:
        redirect = get_out(test_client, query(*valid_pairs()))
        invalid = get_out(test_client, "garbage")

    assert redirect.headers["location"] == TARGET  # type: ignore[attr-defined]
    assert_invalid(invalid)


# --- logs ----------------------------------------------------------------------------------------


def test_logs_carry_only_the_result_and_the_host(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    pairs = valid_pairs()
    forged = [("u", TARGET), ("exp", str(NOW + 60)), ("sig", "B" * 43)]
    with caplog.at_level(logging.DEBUG):
        get_out(client, query(*pairs), headers={"X-Forwarded-For": "198.51.100.7"})
        get_out(client, query(*forged))

    assert "Outbound redirect to www.sbb.ch" in caplog.text
    assert "Outbound link refused (signature_mismatch)" in caplog.text
    for secret in (KEY, pairs[2][1], "B" * 43, "timetable", "from=a", "198.51.100.7", "testclient"):
        assert secret not in caplog.text
