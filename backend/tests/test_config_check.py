"""``python -m app.core.config``: the check before a start (names only, never a value)."""

from __future__ import annotations

import pytest

from app.core.config import main

MARKER = "777003"


def _web(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    base = {
        "PARTNER_LINKS_WEB_ENABLED": "true",
        "TRAVELPAYOUTS_WEB_TRS": "1001",
        "TRAVELPAYOUTS_WEB_MARKER": MARKER,
        "TRAVELPAYOUTS_API_TOKEN": "fake-travelpayouts-token",
        "DATABASE_URL": "postgresql://fake-user:fake-password@db:5432/fake",
    }
    for key, value in (base | values).items():
        monkeypatch.setenv(key, value)


def test_a_complete_configuration_is_ok(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _web(monkeypatch)
    main()
    assert capsys.readouterr().out == "configuration OK\n"


def test_one_marker_for_the_website_and_the_mini_app_is_accepted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _web(
        monkeypatch,
        PARTNER_LINKS_MINIAPP_ENABLED="true",
        TRAVELPAYOUTS_MINIAPP_TRS="1002",
        TRAVELPAYOUTS_MINIAPP_MARKER=MARKER,
    )
    main()
    assert capsys.readouterr().out == "configuration OK\n"


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"TRAVELPAYOUTS_WEB_TRS": ""}, "TRAVELPAYOUTS_WEB_TRS"),
        ({"TRAVELPAYOUTS_WEB_MARKER": "0777003"}, "TRAVELPAYOUTS_WEB_MARKER"),
        ({"PARTNER_LINKS_MINIAPP_ENABLED": "true"}, "TRAVELPAYOUTS_MINIAPP_TRS"),
        (
            {
                "PARTNER_LINKS_MINIAPP_ENABLED": "true",
                "TRAVELPAYOUTS_MINIAPP_TRS": "1001",
                "TRAVELPAYOUTS_MINIAPP_MARKER": MARKER,
            },
            "TRAVELPAYOUTS_MINIAPP_TRS",
        ),
    ],
    ids=["no trs", "bad marker", "mini app without values", "one trs for both"],
)
def test_a_wrong_one_names_the_variable_and_no_value(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, str], named: str
) -> None:
    _web(monkeypatch, **changes)
    with pytest.raises(SystemExit) as caught:
        main()
    message = str(caught.value)
    assert named in message
    for value in (MARKER, "fake-travelpayouts-token", "fake-password"):
        assert value not in message
