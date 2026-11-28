from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import __version__
from app.core.config import Settings, load_settings
from app.core.errors import error_body
from app.main import create_app
from tests.fakes import FAKE_SECRETS

HEALTH_PATHS = ["/health", "/api/v1/health"]


@pytest.mark.parametrize("path", HEALTH_PATHS)
def test_health_returns_status_and_version_only(client: TestClient, path: str) -> None:
    response = client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {"status": "ok", "version": __version__}


@pytest.mark.parametrize("path", HEALTH_PATHS)
def test_health_does_not_leak_configuration(client: TestClient, path: str) -> None:
    body = client.get(path).text

    for secret in FAKE_SECRETS.values():
        assert secret not in body
    for forbidden in ("TOKEN", "DATABASE", "postgres", "\\", "/app/", "env"):
        assert forbidden not in body


def test_app_version_comes_from_single_source(settings: Settings) -> None:
    assert create_app(settings).version == __version__


def test_unknown_route_uses_uniform_error_format(client: TestClient) -> None:
    response = client.get("/does-not-exist")

    assert response.status_code == 404
    assert response.json() == error_body("not_found")


def test_wrong_method_uses_uniform_error_format(client: TestClient) -> None:
    response = client.post("/health")

    assert response.status_code == 405
    assert response.json() == error_body("method_not_allowed")


def test_unhandled_error_hides_internal_details(settings: Settings) -> None:
    app = create_app(settings)
    leaked = f"boom {FAKE_SECRETS['telegram_bot_token']} C:\\internal\\path"

    @app.get("/_test/explode")
    async def explode() -> None:
        raise RuntimeError(leaked)

    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.get("/_test/explode")

    assert response.status_code == 500
    assert response.json() == error_body("internal_error", retryable=True)
    assert "boom" not in response.text
    assert FAKE_SECRETS["telegram_bot_token"] not in response.text


def test_validation_error_does_not_echo_input(settings: Settings) -> None:
    app = create_app(settings)

    @app.get("/_test/number")
    async def number(n: int) -> dict[str, int]:
        return {"n": n}

    with TestClient(app) as test_client:
        response = test_client.get("/_test/number", params={"n": "user-input-should-not-echo"})

    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["fields"] == ["query.n"]
    assert "user-input-should-not-echo" not in response.text


def test_docs_available_outside_production(client: TestClient) -> None:
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_docs_disabled_in_production() -> None:
    settings = load_settings(_env_file=None, app_env="production")
    with TestClient(create_app(settings)) as test_client:
        assert test_client.get("/docs").status_code == 404
        assert test_client.get("/openapi.json").status_code == 404
        assert test_client.get("/health").status_code == 200
