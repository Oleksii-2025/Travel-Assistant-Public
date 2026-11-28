from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings, load_settings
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


@pytest.fixture
def settings() -> Settings:
    return load_settings(
        _env_file=None, app_env="test", travelpayouts_marker=FAKE_MARKER, **FAKE_SECRETS
    )


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings), raise_server_exceptions=False) as test_client:
        yield test_client
