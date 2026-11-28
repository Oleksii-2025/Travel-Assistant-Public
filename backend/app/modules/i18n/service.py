"""Translations for the bot and server messages (FR/DE/IT/EN/RU).

Locales are flat JSON objects ``{"dotted.key": "text with {placeholders}"}`` in
``locales/<language>.json``. They are validated once, when loaded:

* every locale has exactly the same keys and, per key, the same placeholders;
* placeholders are plain names (``{origin}``); attribute/index access, conversions
  and format specs are rejected, so templates cannot reach into parameter objects.

Lookup order: requested language -> ``FALLBACK_LANGUAGE`` (``fr``). An unsupported
language goes straight to the fallback. A key missing everywhere is a programming
error: ``strict=True`` raises ``MissingTranslationError``; the default (production)
logs the key and returns it, so a user never sees a crash.

Parameter values are inserted as ``str(value)`` without escaping; callers that
render HTML/Markdown (e.g. Telegram parse modes) escape them first.
"""

from __future__ import annotations

import json
import logging
import re
import string
from collections.abc import Mapping
from functools import lru_cache
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Final

from app.modules.i18n.languages import (
    FALLBACK_LANGUAGE,
    SUPPORTED_LANGUAGES,
    Language,
    is_supported,
)

logger = logging.getLogger(__name__)

KEY_PATTERN: Final = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$")
_PLACEHOLDER_NAME: Final = re.compile(r"^[a-z][a-z0-9_]*$")
_FORMATTER: Final = string.Formatter()

Catalog = Mapping[Language, Mapping[str, str]]


class LocaleError(RuntimeError):
    """A locale file is missing, malformed or inconsistent with the others."""


class MissingTranslationError(KeyError):
    """No locale (not even the fallback) defines the key."""


class MissingParameterError(KeyError):
    """A template placeholder has no value."""


def _placeholders(template: str, *, where: str) -> frozenset[str]:
    names: set[str] = set()
    try:
        parsed = list(_FORMATTER.parse(template))
    except ValueError as exc:
        raise LocaleError(f"{where}: invalid template ({exc})") from None
    for _literal, field, spec, conversion in parsed:
        if field is None:
            continue
        if not _PLACEHOLDER_NAME.match(field) or spec or conversion:
            raise LocaleError(f"{where}: placeholder must be a plain {{name}}")
        names.add(field)
    return frozenset(names)


def _read_locale(source: Traversable | Path, language: Language) -> dict[str, str]:
    path = source / f"{language}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise LocaleError(f"locale '{language}': file is missing") from None
    except json.JSONDecodeError as exc:
        raise LocaleError(f"locale '{language}': invalid JSON (line {exc.lineno})") from None
    if not isinstance(data, dict):
        raise LocaleError(f"locale '{language}': top level must be an object")
    for key, value in data.items():
        if not KEY_PATTERN.match(key):
            raise LocaleError(f"locale '{language}': invalid key '{key}'")
        if not isinstance(value, str) or not value.strip():
            raise LocaleError(f"locale '{language}': '{key}' must be a non-empty string")
    return data


def load_catalog(source: Traversable | Path | None = None) -> dict[Language, dict[str, str]]:
    """Load and validate all supported locales from ``source`` (default: package data)."""
    directory = source if source is not None else files("app.modules.i18n") / "locales"
    catalog = {language: _read_locale(directory, language) for language in SUPPORTED_LANGUAGES}

    reference = catalog[FALLBACK_LANGUAGE]
    for language, messages in catalog.items():
        missing = sorted(reference.keys() - messages.keys())
        extra = sorted(messages.keys() - reference.keys())
        if missing or extra:
            raise LocaleError(
                f"locale '{language}': keys differ from '{FALLBACK_LANGUAGE}' "
                f"(missing: {missing}, extra: {extra})"
            )
        for key, template in messages.items():
            names = _placeholders(template, where=f"locale '{language}', '{key}'")
            expected = _placeholders(reference[key], where=f"locale '{FALLBACK_LANGUAGE}', '{key}'")
            if names != expected:
                raise LocaleError(
                    f"locale '{language}', '{key}': placeholders {sorted(names)} "
                    f"differ from '{FALLBACK_LANGUAGE}' {sorted(expected)}"
                )
    return catalog


class Translator:
    def __init__(self, catalog: Catalog, *, strict: bool = False) -> None:
        self._catalog = catalog
        self._strict = strict

    @property
    def keys(self) -> frozenset[str]:
        return frozenset(self._catalog[FALLBACK_LANGUAGE])

    def has(self, key: str) -> bool:
        return key in self._catalog[FALLBACK_LANGUAGE]

    def translate(self, key: str, language: str | None, /, **params: object) -> str:
        """Text for ``key`` in ``language`` with ``params`` inserted."""
        lang: Language = language if is_supported(language) else FALLBACK_LANGUAGE  # type: ignore[assignment]
        template = self._catalog[lang].get(key)
        if template is None:
            template = self._catalog[FALLBACK_LANGUAGE].get(key)
        if template is None:
            if self._strict:
                raise MissingTranslationError(key)
            logger.warning("Missing translation key: %s", key)
            return key
        return self._format(key, template, params)

    t = translate

    def _format(self, key: str, template: str, params: Mapping[str, object]) -> str:
        parts: list[str] = []
        for literal, field, _spec, _conversion in _FORMATTER.parse(template):
            parts.append(literal)
            if field is None:
                continue
            if field in params:
                parts.append(str(params[field]))
            elif self._strict:
                raise MissingParameterError(f"{key}: {field}")
            else:
                # Parameter values are user data: only names are logged.
                logger.warning("Missing parameter '%s' for translation key %s", field, key)
                parts.append("{" + field + "}")
        return "".join(parts)


@lru_cache(maxsize=1)
def get_translator() -> Translator:
    return Translator(load_catalog())
