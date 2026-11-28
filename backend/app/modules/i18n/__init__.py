"""i18n module: supported languages and translations."""

from app.modules.i18n.languages import (
    DEFAULT_LANGUAGE,
    FALLBACK_LANGUAGE,
    SUPPORTED_LANGUAGES,
    Language,
    is_supported,
    normalize_language_code,
)
from app.modules.i18n.service import (
    LocaleError,
    MissingParameterError,
    MissingTranslationError,
    Translator,
    get_translator,
    load_catalog,
)

__all__ = [
    "DEFAULT_LANGUAGE",
    "FALLBACK_LANGUAGE",
    "SUPPORTED_LANGUAGES",
    "Language",
    "LocaleError",
    "MissingParameterError",
    "MissingTranslationError",
    "Translator",
    "get_translator",
    "is_supported",
    "load_catalog",
    "normalize_language_code",
]
