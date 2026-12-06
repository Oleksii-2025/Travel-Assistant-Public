"""The backend serves the built Mini App from its own origin.

A small build in the shape Vite produces (``index.html`` with relative ``./assets/``
URLs, fingerprinted assets) is written to a temporary directory; one test also uses the
real ``miniapp/dist`` when it has been built. API, health and auth behaviour must not
change, and the SPA fallback must never answer API paths or read files outside the build.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.miniapp import IMMUTABLE, MiniAppSite
from app.core.config import Settings, load_settings
from app.core.errors import error_body
from app.main import create_app
from app.modules.auth import SessionTokenService
from app.modules.users import UsersService
from tests.fakes import FAKE_MARKER, FAKE_SECRETS
from tests.test_users import Clock, FakeDatabase

NOW = 1_800_000_000
TELEGRAM_ID = 777_000_111
JS_NAME = "index-AbC123.js"
CSS_NAME = "index-XyZ789.css"
JS = b'console.log("mini app bundle");\n'
CSS = b"body{color:#102a43}\n"
INDEX = f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="UTF-8" />
    <title>Travel Assistant</title>
    <script src="https://telegram.org/js/telegram-web-app.js"></script>
    <script type="module" crossorigin src="./assets/{JS_NAME}"></script>
    <link rel="stylesheet" crossorigin href="./assets/{CSS_NAME}">
  </head>
  <body><div id="root"></div></body>
</html>
"""
SECRET = "outside-the-build-0019"
REAL_DIST = Path(__file__).resolve().parents[2] / "miniapp" / "dist"


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    root = tmp_path / "dist"
    (root / "assets" / "nested").mkdir(parents=True)
    (root / "index.html").write_text(INDEX, encoding="utf-8")
    (root / "assets" / JS_NAME).write_bytes(JS)
    (root / "assets" / CSS_NAME).write_bytes(CSS)
    (root / "assets" / "index-AbC123.js.map").write_text("{}", encoding="utf-8")  # not served
    (root / "assets" / "nested" / "deep.js").write_bytes(b"nested")  # not served
    (root / "favicon.svg").write_text("<svg/>", encoding="utf-8")
    (tmp_path / "secret.txt").write_text(SECRET, encoding="utf-8")
    return root


def settings_for(dist: Path | None, **extra: object) -> Settings:
    values: dict[str, object] = {**FAKE_SECRETS, "travelpayouts_marker": FAKE_MARKER, **extra}
    if dist is not None:
        values["miniapp_dist_path"] = str(dist)
    return load_settings(_env_file=None, app_env="test", **values)


@pytest.fixture
def db() -> FakeDatabase:
    database = FakeDatabase(Clock())
    with database.unit_of_work() as repo:
        repo.get_or_create(TELEGRAM_ID, "fr")
    return database


@pytest.fixture
def client(dist: Path, db: FakeDatabase) -> Iterator[TestClient]:
    app = create_app(settings_for(dist), users=UsersService(db.unit_of_work), clock=lambda: NOW)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def bearer(db: FakeDatabase) -> dict[str, str]:
    tokens = SessionTokenService(FAKE_SECRETS["session_signing_key"], 43_200)
    token = tokens.issue(db.users[TELEGRAM_ID].id, TELEGRAM_ID, now=NOW).token
    return {"Authorization": f"Bearer {token}"}


def assert_index(response: object, prefix: str = "") -> None:
    assert response.status_code == 200  # type: ignore[attr-defined]
    assert response.headers["content-type"] == "text/html; charset=utf-8"  # type: ignore[attr-defined]
    assert response.headers["cache-control"] == "no-cache"  # type: ignore[attr-defined]
    assert response.headers["x-content-type-options"] == "nosniff"  # type: ignore[attr-defined]
    text = response.text  # type: ignore[attr-defined]
    assert f'src="{prefix}/assets/{JS_NAME}"' in text
    assert f'href="{prefix}/assets/{CSS_NAME}"' in text
    assert "./assets/" not in text


def assert_uniform_404(response: object) -> None:
    assert response.status_code == 404  # type: ignore[attr-defined]
    assert response.json() == error_body("not_found")  # type: ignore[attr-defined]


# --- index and assets ---------------------------------------------------------------------


def test_root_serves_index_with_absolute_asset_urls(client: TestClient) -> None:
    assert_index(client.get("/"))
    assert_index(client.get("/index.html"))


def test_js_asset(client: TestClient) -> None:
    response = client.get(f"/assets/{JS_NAME}")

    assert response.status_code == 200
    assert response.content == JS
    assert response.headers["content-type"] == "text/javascript; charset=utf-8"
    assert response.headers["cache-control"] == IMMUTABLE
    assert response.headers["x-content-type-options"] == "nosniff"


def test_css_asset(client: TestClient) -> None:
    response = client.get(f"/assets/{CSS_NAME}")

    assert response.status_code == 200
    assert response.content == CSS
    assert response.headers["content-type"] == "text/css; charset=utf-8"
    assert response.headers["cache-control"] == IMMUTABLE


def test_head_requests(client: TestClient) -> None:
    asset = client.head(f"/assets/{JS_NAME}")
    index = client.head("/some/route")

    assert asset.status_code == 200
    assert asset.content == b""
    assert asset.headers["content-length"] == str(len(JS))
    assert index.status_code == 200
    assert index.headers["cache-control"] == "no-cache"


def test_top_level_build_file(client: TestClient) -> None:
    response = client.get("/favicon.svg")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert response.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize("path", ["/search", "/trip/123/details", "/route/", "/fr", "/a/b/c/d"])
def test_spa_fallback_serves_index(client: TestClient, path: str) -> None:
    assert_index(client.get(path))


@pytest.mark.parametrize(
    "path",
    [
        "/assets/index-missing.js",
        "/assets/",
        "/assets/index-AbC123.js.map",  # in the build, but not a served type
        "/assets/nested/deep.js",  # only the top level of assets/ is served
        "/favicon.ico",
        "/robots.txt",
        "/some/route/app.js",
        "/main.tsx",
    ],
)
def test_missing_files_are_404_not_html(client: TestClient, path: str) -> None:
    assert_uniform_404(client.get(path))


# --- path traversal -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_path",
    [
        "/assets/%2e%2e/index.html",
        "/assets/..%2fsecret.txt",
        "/assets/..%2f..%2fsecret.txt",
        "/assets/%2e%2e%2f%2e%2e%2fsecret.txt",
        "/assets/..%5c..%5csecret.txt",
        "/assets/%00index-AbC123.js",
        "/%2e%2e/secret.txt",
        "/..%2fsecret.txt",
        "/%2e%2e%2f%2e%2e%2fbackend%2fpyproject.toml",
        "/assets/C:%5cWindows%5cwin.ini",
    ],
)
def test_traversal_never_reads_outside_the_build(client: TestClient, raw_path: str) -> None:
    response = client.get(raw_path)

    assert SECRET not in response.text
    assert "[project]" not in response.text
    assert response.status_code in {200, 404}
    if response.status_code == 200:  # an extensionless path: only ever index.html
        assert_index(response)


def test_only_listed_files_are_served(dist: Path) -> None:
    site = MiniAppSite.load(dist, fallback=lambda *_: None)  # type: ignore[arg-type,return-value]

    assert sorted(site.assets) == sorted([JS_NAME, CSS_NAME])
    assert sorted(site.top_files) == ["favicon.svg"]
    for file in (*site.assets.values(), *site.top_files.values()):
        assert file.path.is_relative_to(dist.resolve())


def test_symlink_out_of_the_build_is_not_served(dist: Path, db: FakeDatabase) -> None:
    link = dist / "assets" / "leak.js"
    try:
        os.symlink(dist.parent / "secret.txt", link)
    except (OSError, NotImplementedError):
        pytest.skip("creating symlinks is not permitted here")
    app = create_app(settings_for(dist), users=UsersService(db.unit_of_work), clock=lambda: NOW)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        assert_uniform_404(test_client.get("/assets/leak.js"))


# --- API, health and docs are unchanged ------------------------------------------------------


@pytest.mark.parametrize("path", ["/health", "/api/v1/health"])
def test_health_is_unchanged(client: TestClient, path: str) -> None:
    response = client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json()["status"] == "ok"


@pytest.mark.parametrize("path", ["/ready", "/api/v1/ready"])
def test_ready_is_unchanged(client: TestClient, path: str) -> None:
    response = client.get(path)  # the fake DATABASE_URL is unreachable: 503 JSON

    assert response.status_code == 503
    assert response.headers["content-type"] == "application/json"
    assert set(response.json()["checks"]) == {"database", "places"}


def test_private_api_is_unchanged(client: TestClient, db: FakeDatabase) -> None:
    unknown = client.get("/api/v1/unknown")
    unknown_with_token = client.get("/api/v1/unknown", headers=bearer(db))
    places = client.get("/api/v1/places", params={"q": "GVA"}, headers=bearer(db))
    places_without_token = client.get("/api/v1/places", params={"q": "GVA"})

    assert unknown.status_code == 401
    assert_uniform_404(unknown_with_token)
    assert places.status_code == 200
    assert places.json()["items"][0]["code"] == "GVA"
    assert places_without_token.status_code == 401


def test_auth_endpoint_is_unchanged(client: TestClient) -> None:
    get = client.get("/api/v1/auth/telegram")
    post = client.post(
        "/api/v1/auth/telegram", content=b"[]", headers={"Content-Type": "application/json"}
    )

    assert get.status_code == 401  # another method on a public path: private
    assert post.status_code == 400
    assert post.json() == error_body("bad_request")


@pytest.mark.parametrize(
    "path",
    [
        "/api",
        "/api/",
        "/api/v2/anything",
        "/health/extra",
        "/ready/x",
        "/docs/x",
        "/redoc",
        "/openapi.json/x",
    ],
)
def test_reserved_paths_never_get_the_mini_app(client: TestClient, path: str) -> None:
    assert_uniform_404(client.get(path, follow_redirects=False))


def test_reserved_prefixes_match_whole_segments_only(client: TestClient) -> None:
    assert_index(client.get("/apiary"))
    assert_index(client.get("/healthy"))
    assert_index(client.get("/readyz"))


def test_trailing_slash_redirects_of_existing_routes_are_kept(client: TestClient) -> None:
    response = client.get("/health/", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"].endswith("/health")


def test_wrong_methods_keep_their_answers(client: TestClient) -> None:
    assert client.post("/health").status_code == 405
    assert client.post("/health").json() == error_body("method_not_allowed")
    assert_uniform_404(client.post("/"))
    assert_uniform_404(client.put("/search"))
    assert_uniform_404(client.delete(f"/assets/{JS_NAME}"))


def test_docs_and_openapi_are_unchanged(client: TestClient) -> None:
    docs = client.get("/docs")
    openapi = client.get("/openapi.json")

    assert docs.status_code == 200
    assert "swagger" in docs.text.lower()
    assert '<div id="root">' not in docs.text
    assert openapi.headers["content-type"] == "application/json"
    assert "/api/v1/places" in openapi.json()["paths"]


def test_no_cors_headers(client: TestClient) -> None:
    for response in (
        client.get("/", headers={"Origin": "https://other.example"}),
        client.get(f"/assets/{JS_NAME}", headers={"Origin": "https://other.example"}),
        client.options("/", headers={"Origin": "https://other.example"}),
    ):
        assert not [h for h in response.headers if h.lower().startswith("access-control-")]


# --- root_path and proxy headers -----------------------------------------------------------------


def test_root_path_prefixes_the_asset_urls(dist: Path, db: FakeDatabase) -> None:
    app = create_app(settings_for(dist), users=UsersService(db.unit_of_work), clock=lambda: NOW)
    with TestClient(app, root_path="/prefix", raise_server_exceptions=False) as test_client:
        assert_index(test_client.get("/prefix/"), prefix="/prefix")
        assert_index(test_client.get("/prefix/trip/1"), prefix="/prefix")
        asset = test_client.get(f"/prefix/assets/{JS_NAME}")
        assert asset.status_code == 200
        assert asset.content == JS
        assert test_client.get("/prefix/api/v1/places", params={"q": "GVA"}).status_code == 401
        assert test_client.get("/prefix/health").json()["status"] == "ok"


def test_client_forwarded_prefix_is_ignored(client: TestClient) -> None:
    response = client.get("/", headers={"X-Forwarded-Prefix": "/evil"})

    assert_index(response)
    assert "/evil" not in response.text


# --- configuration -----------------------------------------------------------------------------


def test_without_the_setting_nothing_is_served(db: FakeDatabase) -> None:
    app = create_app(settings_for(None), users=UsersService(db.unit_of_work))
    with TestClient(app, raise_server_exceptions=False) as test_client:
        assert_uniform_404(test_client.get("/"))
        assert_uniform_404(test_client.get("/search"))
    assert app.state.miniapp is None


@pytest.mark.parametrize("layout", ["missing", "no-index"])
def test_unusable_build_is_not_served_and_logged(
    tmp_path: Path, db: FakeDatabase, caplog: pytest.LogCaptureFixture, layout: str
) -> None:
    build = tmp_path / "dist"
    if layout == "no-index":
        (build / "assets").mkdir(parents=True)
    with caplog.at_level(logging.WARNING):
        app = create_app(settings_for(build), users=UsersService(db.unit_of_work))
    with TestClient(app, raise_server_exceptions=False) as test_client:
        assert_uniform_404(test_client.get("/"))
        assert test_client.get("/health").status_code == 200
    assert app.state.miniapp is None
    assert "Mini App not served" in caplog.text


def test_relative_dist_path_is_rejected() -> None:
    from app.core.config import ConfigurationError

    with pytest.raises(ConfigurationError) as excinfo:
        load_settings(_env_file=None, miniapp_dist_path="miniapp/dist")
    assert "MINIAPP_DIST_PATH" in str(excinfo.value)


# --- the real build -------------------------------------------------------------------------------


@pytest.mark.skipif(not (REAL_DIST / "index.html").is_file(), reason="miniapp/dist is not built")
def test_real_build_is_served(db: FakeDatabase) -> None:
    app = create_app(settings_for(REAL_DIST), users=UsersService(db.unit_of_work))
    site = app.state.miniapp
    assert site is not None
    with TestClient(app, raise_server_exceptions=False) as test_client:
        index = test_client.get("/")
        assert index.status_code == 200
        assert "./assets/" not in index.text
        for name, file in site.assets.items():
            response = test_client.get(f"/assets/{name}")
            assert response.status_code == 200
            assert response.headers["content-type"] == file.media_type
            assert f"/assets/{name}" in index.text or not name.startswith("index-")
        assert test_client.get("/api/v1/health").json()["status"] == "ok"
