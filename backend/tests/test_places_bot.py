"""The real places service in the bot.

* ``PlacesAdapter`` keeps the ``PlacesPort`` contract (``PlaceOption``) over
  ``PlacesService`` and the real ``places.json``;
* production wiring: ``python -m app.bot`` gives the bot the real adapter, never
  ``None`` and never a fake; a missing or invalid catalog stops the start-up;
* the unchanged search dialog works end to end with the real catalog.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from app.bot import __main__ as bot_main
from app.bot.places_adapter import PlacesAdapter
from app.bot.services import SERVICES_KEY, BotServices, PlaceOption, PlacesPort
from app.modules.places import PlacesService
from app.modules.places import __main__ as places_main
from app.modules.places import catalog as catalog_module
from tests.fakes import FAKE_SECRETS
from tests.test_bot_menu import TOKEN
from tests.test_bot_search import (
    S,
    SearchBot,
    _start,
    make_search_bot,
    zurich_clock,  # noqa: F401 - fixture: "today" for the date steps
)


@pytest.fixture(scope="module")
def adapter() -> PlacesAdapter:
    return PlacesAdapter(PlacesService.from_file())


# --- the adapter --------------------------------------------------------------------------


def test_adapter_implements_the_places_port(adapter: PlacesAdapter) -> None:
    port: PlacesPort = adapter  # static check of the Protocol
    assert callable(port.swiss_airports) and callable(port.find) and callable(port.get)


@pytest.mark.parametrize("language", ["fr", "de", "it", "en", "ru"])
def test_adapter_swiss_airports(adapter: PlacesAdapter, language: str) -> None:
    airports = adapter.swiss_airports(language)
    assert [p.code for p in airports] == ["ZRH", "GVA", "BSL"]  # the approved order
    assert all(isinstance(p, PlaceOption) for p in airports)


def test_adapter_names_are_localized_without_the_code(adapter: PlacesAdapter) -> None:
    assert adapter.get("GVA", "de") == PlaceOption("GVA", "Flughafen Genf")
    assert adapter.get("GVA", "ru") == PlaceOption("GVA", "Женевский международный аэропорт")
    assert adapter.get("PAR", "it") == PlaceOption("PAR", "Parigi")


def test_adapter_find_and_get(adapter: PlacesAdapter) -> None:
    assert [p.code for p in adapter.find("Genf", "de")] == ["GVA"]
    assert [p.code for p in adapter.find("Paris", "fr")] == ["PAR", "CDG", "ORY", "BVA"]
    assert [p.code for p in adapter.find("Mulhouse", "fr")] == ["BSL"]
    assert adapter.find("Atlantis", "en") == []
    # The project-approved search alias; the shown name stays the catalog's.
    assert adapter.find("Женева", "fr") == [PlaceOption("GVA", "aéroport international de Genève")]
    assert adapter.get("XXX", "en") is None
    assert adapter.get("MLH", "en") is None


# --- production wiring --------------------------------------------------------------------


@pytest.fixture
def configured_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("DATABASE_URL", FAKE_SECRETS["database_url"])


def _run_main() -> tuple[int, BotServices | None]:
    started: list[BotServices] = []

    async def run_bot(application: object) -> None:
        started.append(application.bot_data[SERVICES_KEY])  # type: ignore[attr-defined]

    with patch.object(bot_main, "run_bot", run_bot), patch.object(bot_main.Database, "dispose"):
        code = bot_main.main()
    return code, (started[0] if started else None)


@pytest.mark.usefixtures("configured_env")
def test_production_bot_gets_the_real_places_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # the catalog path does not depend on the working directory
    code, services = _run_main()

    assert code == bot_main.EXIT_OK
    assert services is not None
    assert services.places is not None
    assert isinstance(services.places, PlacesAdapter)
    assert [p.code for p in services.places.swiss_airports("en")] == ["ZRH", "GVA", "BSL"]
    assert [p.code for p in services.places.find("Genève", "fr")] == ["GVA"]


@pytest.mark.usefixtures("configured_env")
def test_places_catalog_path_from_the_environment_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As in the Docker image: an absolute PLACES_CATALOG_PATH, any working directory."""
    copy = tmp_path / "image" / "places.json"
    copy.parent.mkdir()
    copy.write_bytes(catalog_module.DEFAULT_CATALOG_PATH.read_bytes())
    monkeypatch.setattr(catalog_module, "DEFAULT_CATALOG_PATH", tmp_path / "absent.json")
    monkeypatch.setenv("PLACES_CATALOG_PATH", str(copy))
    monkeypatch.chdir(tmp_path)

    code, services = _run_main()

    assert code == bot_main.EXIT_OK
    assert services is not None and isinstance(services.places, PlacesAdapter)
    assert services.settings.places_catalog_path == copy
    assert [p.code for p in services.places.swiss_airports("en")] == ["ZRH", "GVA", "BSL"]


@pytest.mark.usefixtures("configured_env")
@pytest.mark.parametrize("name", ["missing.json", "broken.json"])
def test_missing_or_broken_catalog_from_the_environment_stops_the_start_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    path = tmp_path / name
    if name == "broken.json":
        path.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("PLACES_CATALOG_PATH", str(path))

    code, services = _run_main()

    assert code == bot_main.EXIT_CONFIG
    assert services is None
    assert "Places catalog error" in capsys.readouterr().err


@pytest.mark.usefixtures("configured_env")
def test_relative_catalog_path_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PLACES_CATALOG_PATH", "data/places/places.json")

    code, services = _run_main()

    assert code == bot_main.EXIT_CONFIG
    assert services is None
    err = capsys.readouterr().err
    assert "PLACES_CATALOG_PATH" in err and "absolute path" in err


# --- python -m app.modules.places (the Docker build-time check) --------------------------


def test_catalog_check_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert places_main.main() == places_main.EXIT_OK
    out = capsys.readouterr().out
    assert "places catalog ok" in out and "320 places" in out and "ZRH, GVA, BSL" in out


@pytest.mark.parametrize("content", [None, "{not json", '{"schema_version": 4}'])
def test_catalog_check_fails_with_exit_code_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    content: str | None,
) -> None:
    path = tmp_path / "places.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    monkeypatch.setenv("PLACES_CATALOG_PATH", str(path))

    assert places_main.main() == places_main.EXIT_CONFIG
    assert "Places catalog error" in capsys.readouterr().err


@pytest.mark.usefixtures("configured_env")
def test_missing_catalog_stops_the_start_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "places.json"
    monkeypatch.setattr(catalog_module, "DEFAULT_CATALOG_PATH", missing)

    code, services = _run_main()

    assert code == bot_main.EXIT_CONFIG
    assert services is None  # the bot never started with an empty catalog
    err = capsys.readouterr().err
    assert "Places catalog error" in err and "not found" in err and str(missing) in err


@pytest.mark.usefixtures("configured_env")
def test_invalid_catalog_stops_the_start_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "places.json"
    broken.write_text('{"schema_version": 4, "places": []}', encoding="utf-8")
    monkeypatch.setattr(catalog_module, "DEFAULT_CATALOG_PATH", broken)

    code, services = _run_main()

    assert code == bot_main.EXIT_CONFIG
    assert services is None
    err = capsys.readouterr().err
    assert "Places catalog error" in err and "places must be a non-empty list" in err
    assert TOKEN not in err


# --- the unchanged search dialog with the real catalog ---------------------------------


@pytest.fixture
def bot(adapter: PlacesAdapter) -> Iterator[SearchBot]:
    with make_search_bot(adapter) as built:  # type: ignore[arg-type]
        yield built


def test_main_menu_offers_search_with_the_real_catalog(bot: SearchBot) -> None:
    bot.run_steps(bot.message("/start", language_code="en"), bot.press("lang:en"))
    assert ("Search for a trip", "search:start") in bot.last_buttons()


def test_swiss_airport_buttons_come_from_the_catalog(bot: SearchBot) -> None:
    bot.run_steps(*_start(bot, "de"), bot.press(S("from")))
    assert bot.last_buttons() == [
        ("Flughafen Zürich (ZRH)", "search:ap.ZRH"),
        ("Flughafen Genf (GVA)", "search:ap.GVA"),
        ("Flughafen Basel-Mülhausen (BSL)", "search:ap.BSL"),
        ("Zurück", "search:back"),
        ("Abbrechen", "search:cancel"),
    ]


def test_dialog_with_the_real_catalog_until_the_summary(bot: SearchBot) -> None:
    bot.run_steps(
        *_start(bot, "en"),
        bot.press(S("from")),
        bot.press(S("ap.GVA")),
        bot.message("Paris"),
    )
    # Several places match: the city first, then its airports (catalog order).
    assert [d for _, d in bot.last_buttons()] == [
        "search:pl.PAR",
        "search:pl.CDG",
        "search:pl.ORY",
        "search:pl.BVA",
        "search:back",
        "search:cancel",
    ]
    assert ("Paris (PAR)", "search:pl.PAR") in bot.last_buttons()

    bot.run_steps(bot.press(S("pl.PAR")), bot.press(S("oneway")), bot.message("15.01.2027"))

    assert bot.last_text() == "\n".join(
        [
            "Please check your search:",
            "",
            "Route: Geneva International Airport (GVA) → Paris (PAR)",
            "Trip: One way",
            "Outbound: 15.01.2027",
        ]
    )


def test_single_match_is_accepted_and_same_place_is_refused(bot: SearchBot) -> None:
    bot.run_steps(*_start(bot, "fr"), bot.press(S("to")), bot.press(S("ap.ZRH")))
    bot.run_steps(bot.message("Genève"))  # one match: accepted, next step
    assert bot.last_text() == bot.t.t("search.trip_type_prompt", "fr")

    bot.run_steps(*_start(bot, "fr"), bot.press(S("to")), bot.press(S("ap.GVA")))
    bot.run_steps(bot.message("Genf"))  # the same airport as the Swiss end
    assert bot.t.t("errors.same_place", "fr") in bot.last_text()


def test_unknown_place_is_refused(bot: SearchBot) -> None:
    bot.run_steps(*_start(bot, "en"), bot.press(S("from")), bot.press(S("ap.ZRH")))
    bot.run_steps(bot.message("Atlantis"))
    assert bot.t.t("errors.unknown_place", "en") in bot.last_text()


def test_back_and_targeted_edit_with_the_real_catalog(bot: SearchBot) -> None:
    bot.run_steps(
        *_start(bot, "ru"),
        bot.press(S("from")),
        bot.press(S("ap.ZRH")),
        bot.message("Женева"),  # project-approved alias, single match
        bot.press(S("back")),  # back to the place step: the value is kept
    )
    # Under the quick choice: Keep, then Back / Cancel.
    assert bot.last_buttons()[-3] == (
        "Оставить: Женевский международный аэропорт (GVA)",
        "search:keep",
    )
    bot.run_steps(bot.press(S("keep")), bot.press(S("oneway")), bot.message("15.01.2027"))
    assert "Цюрих (ZRH) → Женевский международный аэропорт (GVA)" in bot.last_text()

    bot.run_steps(bot.press(S("ed.ap")), bot.press(S("ap.BSL")))
    assert "Базель-Мюлуз-Фрайбург (BSL) → Женевский международный аэропорт (GVA)" in (
        bot.last_text()
    )
    assert "15.01.2027" in bot.last_text()


def test_a_place_button_not_offered_is_refused(bot: SearchBot) -> None:
    bot.run_steps(
        *_start(bot, "en"), bot.press(S("from")), bot.press(S("ap.GVA")), bot.message("Paris")
    )
    # A real code, but not one of the offered ones (current version: the code check runs).
    bot.run_steps(bot.press(bot.forged(S("pl.LHR"))))
    assert bot.t.t("errors.unknown_place", "en") in bot.last_text()
