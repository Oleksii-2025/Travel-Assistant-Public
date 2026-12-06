from __future__ import annotations

import logging
from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from telegram.request import HTTPXRequest

from app.core.config import Settings, get_settings, load_settings
from app.core.logging import _HANDLER_NAME as APP_LOG_HANDLER
from app.main import create_app
from tests.fakes import FAKE_MARKER, FAKE_SECRETS


@pytest.fixture(autouse=True)
def _isolated_configuration(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Tests never see the developer's real .env file or environment variables."""
    # Disable the default env file for every Settings() created during the test,
    # including any accidental get_settings() call. Tests that need a file pass
    # their own temporary path via _env_file explicitly.
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
    _remove_app_log_handler()


def _remove_app_log_handler() -> None:
    """configure_logging() binds its handler to the current sys.stderr, which pytest
    closes after the test; later records would then fail with 'I/O operation on
    closed file'. Each test that needs the handler creates it again."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if handler.get_name() == APP_LOG_HANDLER:
            root.removeHandler(handler)


@pytest.fixture(autouse=True)
def _no_telegram_network() -> Iterator[None]:
    """Safety net: no test may ever send a real request to the Telegram Bot API."""
    blocked = AsyncMock(side_effect=AssertionError("network access to Telegram in tests"))
    with patch.object(HTTPXRequest, "do_request", blocked):
        yield


@pytest.fixture(autouse=True)
def _no_real_http() -> Iterator[None]:
    """Tests of HTTP clients use ``httpx.MockTransport``; ``TestClient`` has its own transport.
    Only loopback servers started by a test itself (``test_access_log.py``) are allowed."""
    original = httpx.HTTPTransport.handle_request

    def guarded(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        if request.url.host not in {"127.0.0.1", "localhost", "::1"}:
            raise AssertionError(f"real network access in tests: {request.url.host}")
        return original(self, request)

    with patch.object(httpx.HTTPTransport, "handle_request", guarded):
        yield


@pytest.fixture
def settings() -> Settings:
    return load_settings(
        _env_file=None, app_env="test", travelpayouts_marker=FAKE_MARKER, **FAKE_SECRETS
    )


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings), raise_server_exceptions=False) as test_client:
        yield test_client
