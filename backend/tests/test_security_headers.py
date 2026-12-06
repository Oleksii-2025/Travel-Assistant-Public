"""Security headers on every response type.

Checks exactly one of each managed header, report-only vs enforce, the strict Mini App
CSP (no unsafe-inline, unsafe-eval or wildcard), the API CSP, docs outside and inside
production, no X-Frame-Options, HSTS off by default, root_path, and the real
``miniapp/dist`` against the policy.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi import HTTPException, Response
from fastapi.testclient import TestClient

from app.core.config import ConfigurationError, Settings, load_settings
from app.core.security_headers import (
    API_CSP,
    PERMISSIONS_POLICY,
    REFERRER_POLICY,
    TELEGRAM_SCRIPT_ORIGIN,
    miniapp_csp,
)
from app.main import create_app
from app.modules.auth import SessionTokenService
from app.modules.users import UsersService
from tests.fakes import FAKE_MARKER, FAKE_SECRETS
from tests.test_users import Clock, FakeDatabase

NOW = 1_800_000_000
TELEGRAM_ID = 777_000_111
RO = "content-security-policy-report-only"
ENFORCE = "content-security-policy"
DEFAULT_ANCESTORS = "https://web.telegram.org"
REAL_DIST = Path(__file__).resolve().parents[2] / "miniapp" / "dist"
INDEX = """<!doctype html><html><head>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<script type="module" crossorigin src="./assets/index-AbC123.js"></script>
<link rel="stylesheet" crossorigin href="./assets/index-XyZ789.css">
</head><body><div id="root"></div></body></html>
"""


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text(INDEX, encoding="utf-8")
    (root / "assets" / "index-AbC123.js").write_text("export {};\n", encoding="utf-8")
    (root / "assets" / "index-XyZ789.css").write_text("body{}\n", encoding="utf-8")
    return root


def settings_for(dist: Path | None = None, **extra: object) -> Settings:
    values: dict[str, object] = {**FAKE_SECRETS, "travelpayouts_marker": FAKE_MARKER}
    values.setdefault("app_env", "test")
    values.update(extra)
    if dist is not None:
        values["miniapp_dist_path"] = str(dist)
    return load_settings(_env_file=None, **values)


@pytest.fixture
def db() -> FakeDatabase:
    database = FakeDatabase(Clock())
    with database.unit_of_work() as repo:
        repo.get_or_create(TELEGRAM_ID, "fr")
    return database


def build(settings: Settings, db: FakeDatabase):  # type: ignore[no-untyped-def]
    app = create_app(settings, users=UsersService(db.unit_of_work), clock=lambda: NOW)

    @app.get("/api/v1/_test/boom")
    def boom() -> None:
        raise RuntimeError("boom")

    @app.get("/api/v1/_test/limited")
    def limited() -> None:
        raise HTTPException(429, headers={"Retry-After": "7"})

    @app.get("/api/v1/_test/own-headers")
    def own_headers(response: Response) -> dict[str, str]:
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "unsafe-url"
        response.headers["Content-Security-Policy"] = "default-src *"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return {"ok": "yes"}

    return app


@pytest.fixture
def client(dist: Path, db: FakeDatabase) -> Iterator[TestClient]:
    with TestClient(build(settings_for(dist), db), raise_server_exceptions=False) as test_client:
        yield test_client


def bearer(db: FakeDatabase) -> dict[str, str]:
    tokens = SessionTokenService(FAKE_SECRETS["session_signing_key"], 43_200)
    token = tokens.issue(db.users[TELEGRAM_ID].id, TELEGRAM_ID, now=NOW).token
    return {"Authorization": f"Bearer {token}"}


def assert_common(response) -> None:  # type: ignore[no-untyped-def]
    """Exactly one of each always-present header, none of the forbidden ones."""
    headers = response.headers
    assert headers.get_list("x-content-type-options") == ["nosniff"]
    assert headers.get_list("referrer-policy") == [REFERRER_POLICY]
    assert headers.get_list("permissions-policy") == [PERMISSIONS_POLICY]
    assert "x-frame-options" not in headers
    assert "strict-transport-security" not in headers


def csp_of(response, mode: str = RO) -> str:  # type: ignore[no-untyped-def]
    other = ENFORCE if mode == RO else RO
    assert other not in response.headers  # never both
    values = response.headers.get_list(mode)
    assert len(values) == 1
    return values[0]


# --- every response type ------------------------------------------------------------------


def request_cases(db: FakeDatabase) -> list[tuple[str, str, dict[str, str], int, str]]:
    """(method, path, headers, expected status, "html" or "api")."""
    return [
        ("GET", "/", {}, 200, "html"),
        ("GET", "/trip/42", {}, 200, "html"),
        ("HEAD", "/search", {}, 200, "html"),
        ("GET", "/assets/index-AbC123.js", {}, 200, "api"),
        ("GET", "/assets/index-XyZ789.css", {}, 200, "api"),
        ("GET", "/assets/missing.js", {}, 404, "api"),
        ("GET", "/health", {}, 200, "api"),
        ("GET", "/api/v1/health", {}, 200, "api"),
        ("GET", "/ready", {}, 503, "api"),
        ("POST", "/health", {}, 405, "api"),
        ("GET", "/api/v1/places?q=GVA", {}, 401, "api"),
        ("GET", "/api/v1/places?q=GVA", bearer(db), 200, "api"),
        ("GET", "/api/v1/places?q=GVA&limit=0", bearer(db), 422, "api"),
        ("POST", "/api/v1/auth/telegram", {"Content-Type": "application/json"}, 400, "api"),
        ("GET", "/api/v1/_test/limited", bearer(db), 429, "api"),
        ("GET", "/api/v1/_test/boom", bearer(db), 500, "api"),
        ("GET", "/api/v1/nothing", bearer(db), 404, "api"),
        ("GET", "/openapi.json", {}, 200, "api"),
    ]


def test_every_response_type_gets_the_headers(client: TestClient, db: FakeDatabase) -> None:
    for method, path, headers, status, kind in request_cases(db):
        response = client.request(
            method, path, headers=headers, content=b"[]" if method == "POST" else None
        )
        assert response.status_code == status, (method, path)
        assert_common(response)
        expected = miniapp_csp(DEFAULT_ANCESTORS) if kind == "html" else API_CSP
        assert csp_of(response) == expected, (method, path)


def test_429_and_500_keep_their_own_headers(client: TestClient, db: FakeDatabase) -> None:
    limited = client.get("/api/v1/_test/limited", headers=bearer(db))
    boom = client.get("/api/v1/_test/boom", headers=bearer(db))

    assert limited.headers["retry-after"] == "7"
    assert limited.json()["error"]["code"] == "rate_limited"
    assert boom.json()["error"]["code"] == "internal_error"
    assert "boom" not in boom.text


def test_401_keeps_www_authenticate(client: TestClient) -> None:
    response = client.get("/api/v1/places", params={"q": "GVA"})

    assert response.headers["www-authenticate"] == "Bearer"
    assert_common(response)


def test_route_headers_are_replaced_not_duplicated(client: TestClient, db: FakeDatabase) -> None:
    response = client.get("/api/v1/_test/own-headers", headers=bearer(db))

    assert_common(response)
    assert ENFORCE not in response.headers  # the route's own CSP is removed
    assert csp_of(response) == API_CSP
    assert response.headers.get_list("x-content-type-options") == ["nosniff"]


def test_no_cors_headers(client: TestClient) -> None:
    response = client.get("/", headers={"Origin": "https://other.example"})

    assert not [h for h in response.headers if h.startswith("access-control-")]


# --- the CSP itself -----------------------------------------------------------------------


def directives(policy: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for part in policy.split(";"):
        tokens = part.split()
        if tokens:
            assert tokens[0] not in result, f"duplicate directive {tokens[0]}"
            result[tokens[0]] = tokens[1:]
    return result


def test_miniapp_csp_is_strict() -> None:
    policy = directives(miniapp_csp(DEFAULT_ANCESTORS))

    assert policy["default-src"] == ["'none'"]
    assert policy["script-src"] == ["'self'", TELEGRAM_SCRIPT_ORIGIN]
    for name in ("style-src", "img-src", "font-src", "connect-src", "manifest-src"):
        assert policy[name] == ["'self'"]
    assert policy["object-src"] == ["'none'"]
    assert policy["base-uri"] == ["'none'"]
    assert policy["form-action"] == ["'none'"]
    assert policy["frame-ancestors"] == [DEFAULT_ANCESTORS]
    tokens = [t for values in policy.values() for t in values]
    for forbidden in (
        "'unsafe-inline'",
        "'unsafe-eval'",
        "'unsafe-hashes'",
        "*",
        "data:",
        "blob:",
        "http:",
        "https:",
    ):
        assert forbidden not in tokens
    assert not [t for t in tokens if "*" in t]


def test_api_csp_allows_nothing() -> None:
    policy = directives(API_CSP)

    assert policy["default-src"] == ["'none'"]
    assert policy["frame-ancestors"] == ["'none'"]


def test_report_only_is_the_default(client: TestClient) -> None:
    response = client.get("/")

    assert csp_of(response, RO) == miniapp_csp(DEFAULT_ANCESTORS)
    assert load_settings(_env_file=None).csp_mode == "report-only"


def test_enforce_mode(dist: Path, db: FakeDatabase) -> None:
    app = build(settings_for(dist, csp_mode="enforce"), db)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        html = test_client.get("/")
        api = test_client.get("/health")

    assert csp_of(html, ENFORCE) == miniapp_csp(DEFAULT_ANCESTORS)
    assert csp_of(api, ENFORCE) == API_CSP
    assert_common(html)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://web.telegram.org", "https://web.telegram.org"),
        (
            "https://web.telegram.org https://webk.telegram.org",
            "https://web.telegram.org https://webk.telegram.org",
        ),
        ("https://web.telegram.org,https://web.telegram.org", "https://web.telegram.org"),
        ("https://a.example:8443", "https://a.example:8443"),
        ("'none'", "'none'"),
        ("", "'none'"),
    ],
)
def test_frame_ancestors_setting(dist: Path, db: FakeDatabase, value: str, expected: str) -> None:
    settings = settings_for(dist, csp_frame_ancestors=value)
    with TestClient(build(settings, db)) as test_client:
        policy = directives(csp_of(test_client.get("/")))

    assert " ".join(policy["frame-ancestors"]) == expected


@pytest.mark.parametrize(
    "value",
    [
        "*",
        "https://*.telegram.org",
        "http://web.telegram.org",
        "https://web.telegram.org/k/",
        "https://web.telegram.org?x=1",
        "https://user@web.telegram.org",
        "https://WEB.telegram.org",
        "'self'",
        "https:",
        "web.telegram.org",
        "https://web.telegram.org:99999",
        "https://web.telegram.org; script-src *",
    ],
)
def test_unsafe_frame_ancestors_are_rejected_without_echo(value: str) -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_settings(_env_file=None, csp_frame_ancestors=value)

    message = str(excinfo.value)
    assert "CSP_FRAME_ANCESTORS" in message
    assert value not in message


def test_invalid_csp_mode_is_rejected() -> None:
    with pytest.raises(ConfigurationError):
        load_settings(_env_file=None, csp_mode="off")


# --- docs ---------------------------------------------------------------------------------


def test_docs_outside_production_have_no_csp_but_the_other_headers(client: TestClient) -> None:
    docs = client.get("/docs")
    openapi = client.get("/openapi.json")

    assert docs.status_code == 200
    assert RO not in docs.headers and ENFORCE not in docs.headers
    assert_common(docs)
    assert csp_of(openapi) == API_CSP


def test_docs_in_production_are_404_with_the_api_csp(dist: Path, db: FakeDatabase) -> None:
    app = build(settings_for(dist, app_env="production"), db)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        for path in ("/docs", "/redoc", "/openapi.json"):
            response = test_client.get(path)
            assert response.status_code == 404
            assert csp_of(response) == API_CSP
            assert_common(response)


# --- HSTS, X-Frame-Options, root_path -----------------------------------------------------


def test_no_hsts_by_default_even_on_https(dist: Path, db: FakeDatabase) -> None:
    app = build(settings_for(dist), db)
    with TestClient(app, base_url="https://testserver") as test_client:
        assert "strict-transport-security" not in test_client.get("/").headers
        assert "strict-transport-security" not in test_client.get("/health").headers


def test_hsts_only_when_enabled_and_only_on_https(dist: Path, db: FakeDatabase) -> None:
    app = build(settings_for(dist, hsts_max_age=31_536_000), db)
    with TestClient(app, base_url="https://testserver") as secure:
        assert secure.get("/health").headers.get_list("strict-transport-security") == [
            "max-age=31536000"
        ]
    with TestClient(app, base_url="http://testserver") as plain:
        assert "strict-transport-security" not in plain.get("/health").headers


def test_x_frame_options_is_never_sent(client: TestClient, db: FakeDatabase) -> None:
    for method, path, headers, _status, _kind in request_cases(db):
        response = client.request(method, path, headers=headers)
        assert "x-frame-options" not in response.headers, path


def test_root_path(dist: Path, db: FakeDatabase) -> None:
    app = build(settings_for(dist), db)
    with TestClient(app, root_path="/prefix", raise_server_exceptions=False) as test_client:
        html = test_client.get("/prefix/")
        docs = test_client.get("/prefix/docs")
        api = test_client.get("/prefix/health")

    assert csp_of(html) == miniapp_csp(DEFAULT_ANCESTORS)  # 'self' is the origin, not the path
    assert '"/prefix/assets/index-AbC123.js"' in html.text
    assert RO not in docs.headers
    assert csp_of(api) == API_CSP


def test_websocket_scope_passes_through(dist: Path, db: FakeDatabase) -> None:
    from starlette.websockets import WebSocketDisconnect

    app = build(settings_for(dist), db)
    with TestClient(app) as test_client, pytest.raises(WebSocketDisconnect) as excinfo:
        with test_client.websocket_connect("/api/v1/_test/ws"):
            pass
    assert excinfo.value.code == 1008  # still closed by the auth middleware


# --- the real Mini App build against the policy -------------------------------------------


class _Collector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[tuple[str, str]] = []
        self.inline_scripts = 0
        self.inline_styles = 0
        self.style_attrs = 0
        self.event_handlers = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "script":
            if values.get("src"):
                self.urls.append(("script", values["src"] or ""))
            else:
                self.inline_scripts += 1
        if tag == "style":
            self.inline_styles += 1
        if tag == "link" and values.get("href"):
            self.urls.append((values.get("rel") or "link", values["href"] or ""))
        if "style" in values:
            self.style_attrs += 1
        self.event_handlers += sum(1 for name in values if name.startswith("on"))


@pytest.mark.skipif(not (REAL_DIST / "index.html").is_file(), reason="miniapp/dist is not built")
def test_real_build_fits_the_strict_csp(db: FakeDatabase) -> None:
    app = build(settings_for(REAL_DIST), db)
    with TestClient(app) as test_client:
        response = test_client.get("/")
        policy = directives(csp_of(response))
        parser = _Collector()
        parser.feed(response.text)

        assert parser.inline_scripts == 0
        assert parser.inline_styles == 0
        assert parser.style_attrs == 0
        assert parser.event_handlers == 0
        assert parser.urls
        for kind, url in parser.urls:
            if url.startswith("/"):  # same origin: 'self'
                served = test_client.get(url)
                assert served.status_code == 200, url
                continue
            origin = re.match(r"https://[^/]+", url)
            assert origin is not None, url
            directive = "script-src" if kind == "script" else "style-src"
            assert origin.group(0) in policy[directive], url
        assert TELEGRAM_SCRIPT_ORIGIN in policy["script-src"]
