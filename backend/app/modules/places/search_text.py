"""Text forms used by the place search: normalization, German digraphs, transliteration.

These forms are compared, never displayed: names shown to users come from the catalog.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Final

_NOT_WORD: Final = re.compile(r"[^\w]+|_+")
_CYRILLIC: Final = re.compile(r"[а-яё]")
# Letters without a Unicode decomposition: "København", "Łódź", "Kadıköy".
_SPECIAL_LETTERS: Final = str.maketrans(
    {"ø": "o", "ł": "l", "đ": "d", "ð": "d", "ı": "i", "æ": "ae", "œ": "oe", "þ": "th"}
)
_GERMAN: Final = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue"})  # "Zuerich", "Muenchen"
_LETTERS: Final = dict(
    zip("абвгдезиклмнопрстуфыэ", "a b v g d e z i k l m n o p r s t u f y e".split(), strict=True)
) | {"ё": "e", "ь": "", "ъ": "", "ч": "ch", "ш": "sh"}
# The common Latin spellings of the letters that differ between systems: English-style
# (Parizh, Tsyurikh), passport (Tsiurikh), scientific-style (Parij, Cjurih), informal.
_SYSTEMS: Final = tuple(
    str.maketrans(_LETTERS | dict(zip("жхцщюяй", row.split(), strict=True)))
    for row in (
        "zh kh ts shch yu ya y",
        "zh kh ts shch iu ia i",
        "j h c sch ju ja j",
        "zh h ts sch yu ya i",
    )
)


def normalize(text: str) -> str:
    """Lower-case text without diacritics, punctuation or repeated spaces.

    ``ё`` becomes ``е`` (and ``й`` becomes ``и``) like every other letter with a
    diacritic; the same function is applied to queries and catalog strings.
    """
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(_NOT_WORD.sub(" ", stripped.casefold()).split())


def fold(text: str) -> str:
    """``normalize``, also for the letters it keeps (``København``: kobenhavn)."""
    return normalize(text).translate(_SPECIAL_LETTERS)


def spellings(text: str) -> frozenset[str]:
    """``text`` normalized, also with German digraphs (``Zürich``: zurich, zuerich)."""
    german = unicodedata.normalize("NFC", text).casefold().translate(_GERMAN)
    return frozenset(filter(None, (fold(text), fold(german))))


def transliterations(text: str) -> frozenset[str]:
    """Latin spellings of a Russian text (``Париж``: parizh, parij); empty for others."""
    lowered = unicodedata.normalize("NFC", text).casefold()
    if not _CYRILLIC.search(lowered):
        return frozenset()
    return frozenset(filter(None, (normalize(lowered.translate(t)) for t in _SYSTEMS)))
