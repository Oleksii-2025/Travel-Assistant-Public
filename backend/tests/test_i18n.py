from __future__ import annotations

import json
import logging
import re
import shutil
from importlib.resources import files
from pathlib import Path

import pytest

from app.modules.i18n import (
    DEFAULT_LANGUAGE,
    FALLBACK_LANGUAGE,
    SUPPORTED_LANGUAGES,
    LocaleError,
    MissingParameterError,
    MissingTranslationError,
    Translator,
    get_translator,
    load_catalog,
    normalize_language_code,
)
from app.modules.i18n.service import KEY_PATTERN

LOCALES_DIR = Path(str(files("app.modules.i18n") / "locales"))

# Keys whose text is intentionally identical in every language (native language names
# shown in the language picker).
SAME_IN_ALL_LANGUAGES = {f"language.name.{code}" for code in SUPPORTED_LANGUAGES}

# Keys the future Telegram bot needs.
REQUIRED_KEYS = {
    "welcome.greeting",
    "welcome.choose_language",
    "language.prompt",
    "language.changed",
    "menu.title",
    "menu.search",
    "menu.settings",
    "menu.open_miniapp",
    "menu.help",
    "settings.title",
    "settings.saved",
    "search.direction_prompt",
    "search.summary_title",
    "search.confirm",
    "search.cancelled",
    "search.results_unavailable",
    "search.destination_prompt",  # 6.6
    "search.origin_prompt",
    "search.choose_place",
    "search.summary_trip_type",
    "search.timed_out",
    "search.not_available",
    "search.nothing_to_cancel",
    "errors.generic",
    "errors.unknown_command",
    "errors.invalid_date",
    "errors.unknown_place",
    "help.text",
    "help.search",
    "help.buttons",
}

# Button-only UX: no user-facing text names a slash command,
# including /start. A slash followed by a letter is how a command looks in a message.
COMMAND_IN_TEXT = re.compile(r"/[A-Za-z]")
# Wording that would promise features which do not work yet (prices, buying, the app).
PROMISE_WORDS = {
    "en": ("prices shown", "book on", "open the app"),
    "fr": ("prix affichés", "l'achat se fait", "ouvrir l'application"),
    "de": ("angezeigte preise", "gebucht wird", "app öffnen"),
    "it": ("prezzi indicati", "l'acquisto avviene", "aprire l'app"),
    "ru": ("цены указаны", "покупка —", "открыть приложение"),
}


@pytest.fixture
def translator() -> Translator:
    return Translator(load_catalog(), strict=True)


@pytest.fixture
def locales_copy(tmp_path: Path) -> Path:
    for language in SUPPORTED_LANGUAGES:
        shutil.copy(LOCALES_DIR / f"{language}.json", tmp_path / f"{language}.json")
    return tmp_path


def _edit(directory: Path, language: str, **changes: str | None) -> None:
    path = directory / f"{language}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for key, value in changes.items():
        key = key.replace("__", ".")
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


# --- languages -------------------------------------------------------------------------


def test_supported_and_default_languages() -> None:
    assert SUPPORTED_LANGUAGES == ("fr", "de", "it", "en", "ru")
    assert DEFAULT_LANGUAGE == "en"
    assert FALLBACK_LANGUAGE == "fr"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("fr", "fr"),
        ("de-CH", "de"),
        ("it_CH", "it"),
        ("EN", "en"),
        (" ru ", "ru"),
        ("pt-BR", None),
        ("", None),
        (None, None),
    ],
)
def test_normalize_language_code(code: str | None, expected: str | None) -> None:
    assert normalize_language_code(code) == expected


# --- locale files ----------------------------------------------------------------------


def test_all_five_locales_load_with_identical_keys() -> None:
    catalog = load_catalog()

    assert set(catalog) == set(SUPPORTED_LANGUAGES)
    reference = set(catalog[FALLBACK_LANGUAGE])
    for language, messages in catalog.items():
        assert set(messages) == reference, language
    assert all(KEY_PATTERN.match(key) for key in reference)


def test_locales_cover_the_keys_the_bot_needs() -> None:
    assert REQUIRED_KEYS <= set(load_catalog()[FALLBACK_LANGUAGE])


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_no_user_facing_text_mentions_a_slash_command(language: str) -> None:
    messages = load_catalog()[language]
    offending = sorted(key for key, text in messages.items() if COMMAND_IN_TEXT.search(text))
    assert offending == [], f"{language}: {offending}"


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_restart_is_explained_through_telegrams_start_button(language: str) -> None:
    """No profile / after deletion: Telegram's own Start button, not a typed command,
    and without promising that Telegram always shows it."""
    messages = load_catalog()[language]
    for key in ("errors.start_again", "deletedata.done"):
        assert "Start" in messages[key], f"{language}: {key}"
        assert "/start" not in messages[key], f"{language}: {key}"
    hedges = {
        "en": "if it is shown",
        "fr": "s'il est affiché",
        "de": "falls sie",
        "it": "se è visibile",
        "ru": "если она видна",
    }
    for key in ("errors.start_again", "deletedata.done"):
        assert hedges[language] in messages[key], f"{language}: {key}"


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_retry_deletion_texts_name_the_real_buttons(language: str) -> None:
    messages = load_catalog()[language]
    for key in ("deletedata.expired", "deletedata.failed"):
        assert messages["menu.settings"] in messages[key], f"{language}: {key}"
        assert messages["deletedata.button"] in messages[key], f"{language}: {key}"


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_welcome_and_help_promise_nothing_that_does_not_work(language: str) -> None:
    messages = load_catalog()[language]
    for key in ("welcome.intro", "help.text", "help.search", "help.buttons"):
        text = messages[key].lower()
        for words in PROMISE_WORDS[language]:
            assert words not in text, f"{language}: {key}"
    assert "search.open_miniapp_hint" not in messages  # no hint to an app that is not built


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_texts_name_the_real_button_labels(language: str) -> None:
    """Help and the time-out message point to buttons by their exact labels."""
    messages = load_catalog()[language]
    for key in ("menu.settings", "menu.help", "menu.back"):
        assert messages[key] in messages["help.buttons"], f"{language}: {key}"
    assert messages["menu.search"] in messages["help.search"]
    assert messages["menu.search"] in messages["search.timed_out"]


def test_locale_files_are_plain_utf8_json_objects() -> None:
    for language in SUPPORTED_LANGUAGES:
        raw = (LOCALES_DIR / f"{language}.json").read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{language}: no BOM"
        assert isinstance(json.loads(raw.decode("utf-8")), dict)


def test_translations_are_not_copies_of_another_language() -> None:
    catalog = load_catalog()
    for language in SUPPORTED_LANGUAGES:
        for other in SUPPORTED_LANGUAGES:
            if other == language:
                continue
            same = {
                key
                for key, text in catalog[language].items()
                if text == catalog[other][key] and key not in SAME_IN_ALL_LANGUAGES
            }
            assert not same, f"{language} == {other} for {sorted(same)}"


def test_russian_locale_is_cyrillic() -> None:
    cyrillic = re.compile(r"[а-яё]", re.IGNORECASE)
    for key, text in load_catalog()["ru"].items():
        if key not in SAME_IN_ALL_LANGUAGES:
            assert cyrillic.search(text), key


def test_language_names_are_native() -> None:
    names = {code: load_catalog()["en"][f"language.name.{code}"] for code in SUPPORTED_LANGUAGES}
    assert names == {
        "fr": "Français",
        "de": "Deutsch",
        "it": "Italiano",
        "en": "English",
        "ru": "Русский",
    }


def test_swiss_german_spelling_without_eszett() -> None:
    assert all("ß" not in text for text in load_catalog()["de"].values())


def test_no_misleading_price_wording() -> None:
    # Honest wording: no "best price", "guaranteed price", "from X CHF".
    forbidden = re.compile(
        r"best price|guarantee|meilleur prix|garanti|bester preis|garantiert|"
        r"miglior prezzo|garantit|лучш\w* цен|гарантир|\b(from|dès|ab|da|от) \d+ ?CHF",
        re.IGNORECASE,
    )
    for language, messages in load_catalog().items():
        for key, text in messages.items():
            assert not forbidden.search(text), f"{language}:{key}"


# --- translation -----------------------------------------------------------------------


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_translate_every_key_in_every_language(translator: Translator, language: str) -> None:
    catalog = load_catalog()
    params = {
        "language_name": "X",
        "airport": "GVA",
        "origin": "A",
        "destination": "B",
        "date": "D",
        "trip_type": "T",  # 6.6
        "minutes": 10,
        "value": "V",  # search.keep (Back / targeted editing)
        "session_hours": 12,  # privacy.miniapp
    }
    for key in translator.keys:
        text = translator.t(key, language, **params)
        assert text and "{" not in text, f"{language}:{key}"
        assert text != key
        if "{" not in catalog[language][key]:
            assert text == catalog[language][key]


def test_formats_parameters(translator: Translator) -> None:
    text = translator.t("search.summary_route", "de", origin="Genf", destination="Lissabon")
    assert text == "Strecke: Genf → Lissabon"


def test_parameter_values_are_inserted_literally(translator: Translator) -> None:
    # User-provided values containing braces are not re-interpreted as templates.
    text = translator.t("language.changed", "en", language_name="{date} {0}")
    assert text == "The language is now: {date} {0}."


def test_extra_parameters_are_ignored(translator: Translator) -> None:
    assert translator.t("menu.title", "it", unused="x") == "Menu principale"


@pytest.mark.parametrize("language", ["es", "", None, "FR", "de-CH"])
def test_unsupported_language_falls_back_to_french(
    translator: Translator, language: str | None
) -> None:
    assert translator.t("menu.title", language) == "Menu principal"


def test_key_missing_in_a_language_falls_back_to_french(locales_copy: Path) -> None:
    catalog = load_catalog(locales_copy)
    del catalog["de"]["menu.title"]  # bypass the load-time consistency check on purpose

    assert Translator(catalog, strict=True).t("menu.title", "de") == "Menu principal"


def test_missing_key_strict_raises(translator: Translator) -> None:
    with pytest.raises(MissingTranslationError):
        translator.t("does.not_exist", "en")


def test_missing_key_non_strict_returns_key_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    lenient = Translator(load_catalog())
    with caplog.at_level(logging.WARNING):
        assert lenient.t("does.not_exist", "en") == "does.not_exist"
    assert "does.not_exist" in caplog.text


def test_missing_parameter_strict_raises(translator: Translator) -> None:
    with pytest.raises(MissingParameterError):
        translator.t("language.changed", "fr")


def test_missing_parameter_non_strict_keeps_placeholder(caplog: pytest.LogCaptureFixture) -> None:
    lenient = Translator(load_catalog())
    with caplog.at_level(logging.WARNING):
        text = lenient.t("search.summary_route", "en", origin="secret-user-input")
    assert text == "Route: secret-user-input → {destination}"
    assert "destination" in caplog.text
    assert "secret-user-input" not in caplog.text


def test_get_translator_is_cached_and_lenient() -> None:
    assert get_translator() is get_translator()
    assert get_translator().t("does.not_exist", "en") == "does.not_exist"


# --- load-time validation --------------------------------------------------------------


def test_rejects_locale_with_missing_key(locales_copy: Path) -> None:
    _edit(locales_copy, "it", menu__title=None)
    with pytest.raises(LocaleError, match="'it'.*missing: \\['menu.title'\\]"):
        load_catalog(locales_copy)


def test_rejects_locale_with_extra_key(locales_copy: Path) -> None:
    _edit(locales_copy, "ru", menu__extra="Лишний")
    with pytest.raises(LocaleError, match="extra: \\['menu.extra'\\]"):
        load_catalog(locales_copy)


def test_rejects_placeholder_mismatch(locales_copy: Path) -> None:
    _edit(locales_copy, "en", search__summary_route="Route: {origin} to {dest}")
    with pytest.raises(LocaleError, match="placeholders"):
        load_catalog(locales_copy)


@pytest.mark.parametrize(
    "template", ["{origin.__class__}", "{0}", "{origin!r}", "{origin:>10}", "{"]
)
def test_rejects_unsafe_or_broken_placeholders(locales_copy: Path, template: str) -> None:
    for language in SUPPORTED_LANGUAGES:
        _edit(locales_copy, language, menu__title=template)
    with pytest.raises(LocaleError):
        load_catalog(locales_copy)


@pytest.mark.parametrize("value", ["", "   ", 42])
def test_rejects_empty_or_non_string_values(locales_copy: Path, value: object) -> None:
    path = locales_copy / "de.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["menu.title"] = value
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(LocaleError, match="non-empty string"):
        load_catalog(locales_copy)


def test_rejects_invalid_json_and_missing_file(locales_copy: Path) -> None:
    (locales_copy / "fr.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(LocaleError, match="invalid JSON"):
        load_catalog(locales_copy)
    (locales_copy / "fr.json").unlink()
    with pytest.raises(LocaleError, match="missing"):
        load_catalog(locales_copy)
