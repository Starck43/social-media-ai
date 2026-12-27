"""Cyrillic → Latin transliteration for URL-safe slugs.

No external dependency: a compact GOST-style table covers the Russian alphabet
plus ASCII letters and digits. Characters outside the table pass through
translation, then the slug filter removes anything not ASCII alphanumeric.
"""

from __future__ import annotations

import re

_TRANSLITERATION_TABLE = str.maketrans(
    {
        "а": "a",
        "б": "b",
        "в": "v",
        "г": "g",
        "д": "d",
        "е": "e",
        "ё": "e",
        "ж": "zh",
        "з": "z",
        "и": "i",
        "й": "y",
        "к": "k",
        "л": "l",
        "м": "m",
        "н": "n",
        "о": "o",
        "п": "p",
        "р": "r",
        "с": "s",
        "т": "t",
        "у": "u",
        "ф": "f",
        "х": "kh",
        "ц": "ts",
        "ч": "ch",
        "ш": "sh",
        "щ": "shch",
        "ъ": "",
        "ы": "y",
        "ь": "",
        "э": "e",
        "ю": "yu",
        "я": "ya",
    }
)

_NON_SLUG_CHARACTERS = re.compile(r"[^a-z0-9]+")
_CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")

# Common Russian city names whose VK English directory spelling differs from
# mechanical GOST transliteration.
_VK_CITY_ALIASES: dict[str, str] = {
    "москва": "Moscow",
    "санкт-петербург": "Saint Petersburg",
    "санкт петербург": "Saint Petersburg",
    "петербург": "Saint Petersburg",
    "екатеринбург": "Yekaterinburg",
    "нижний новгород": "Nizhny Novgorod",
    "ростов-на-дону": "Rostov-on-Don",
    "ростов на дону": "Rostov-on-Don",
    "йошкар-ола": "Yoshkar-Ola",
    "набережные челны": "Naberezhnye Chelny",
    "великий новгород": "Veliky Novgorod",
    "улан-удэ": "Ulan-Ude",
    "южно-сахалинск": "Yuzhno-Sakhalinsk",
    "петропавловск-камчатский": "Petropavlovsk-Kamchatsky",
    "комсомольск-на-амуре": "Komsomolsk-on-Amur",
}


def has_cyrillic(text: str) -> bool:
    """Return True if text contains at least one Cyrillic character."""
    return bool(_CYRILLIC_RE.search(text or ""))


def translit_vk_city(text: str) -> str:
    """Transliterate a Russian city query into VK Latin directory spelling."""
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if not clean:
        return ""
    lowered = clean.lower()
    if lowered in _VK_CITY_ALIASES:
        return _VK_CITY_ALIASES[lowered]
    if lowered.startswith("моск") and len(lowered) <= 6:
        return "Moscow"[: len(lowered)] if len(lowered) < 6 else "Moscow"
    if lowered.startswith("санкт"):
        rest = lowered[len("санкт") :].lstrip(" -")
        return ("Saint " + rest.translate(_TRANSLITERATION_TABLE)).strip()
    if lowered.startswith("екат"):
        return "Yekat" + lowered[4:].translate(_TRANSLITERATION_TABLE)
    return lowered.translate(_TRANSLITERATION_TABLE)


def translit_slug(text: str) -> str:
    """Lowercase, transliterate Cyrillic, strip to ASCII alphanumerics."""
    return _NON_SLUG_CHARACTERS.sub("", text.lower().translate(_TRANSLITERATION_TABLE))
