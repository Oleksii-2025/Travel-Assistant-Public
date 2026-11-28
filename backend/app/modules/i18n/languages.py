"""Supported interface languages — the single source for users, bot and Mini App.

* ``DEFAULT_LANGUAGE`` — language of a new user when Telegram gives no supported
  ``language_code`` (also the ``users.language`` server
  default of migration 0001).
* ``FALLBACK_LANGUAGE`` — locale used when a translation is missing in the
  requested language.
"""

from __future__ import annotations

from typing import Final, Literal, get_args

Language = Literal["fr", "de", "it", "en", "ru"]

SUPPORTED_LANGUAGES: Final[tuple[Language, ...]] = get_args(Language)
DEFAULT_LANGUAGE: Final[Language] = "en"
FALLBACK_LANGUAGE: Final[Language] = "fr"


def is_supported(language: object) -> bool:
    return isinstance(language, str) and language in SUPPORTED_LANGUAGES


def normalize_language_code(code: str | None) -> Language | None:
    """Map a Telegram/BCP 47 code to a supported language, or ``None``.

    ``"de-CH"`` -> ``"de"``, ``"FR"`` -> ``"fr"``, ``"pt-BR"`` -> ``None``.
    """
    if not code:
        return None
    primary = code.strip().replace("_", "-").split("-", 1)[0].lower()
    for language in SUPPORTED_LANGUAGES:
        if language == primary:
            return language
    return None
