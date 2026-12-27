"""Localized bot messages in 25 languages.

Each language is one data file under `locales/<code>.json`: display name,
message strings, clarification picks, start examples, profile fields, and
singular forms. The loader validates that every language has the same keys and
exposes the lookup helpers used by the bot.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

# Menu order is alphabetical by language code.
SUPPORTED_LANGS: tuple[str, ...] = (
    "ar", "be", "bn", "de", "en", "es", "fa", "fil", "fr", "hi",
    "id", "it", "kk", "ms", "nl", "pl", "pt", "ru", "th", "tr",
    "uk", "ur", "uz", "vi", "zu",
)
DEFAULT_LANG = "en"
_PICK_SCENARIOS = ("books", "film", "games", "music", "series")
_LOCALES_DIR = Path(__file__).with_name("locales")


def normalize_lang(code: str | None) -> str:
    """Normalize a language code; empty or unknown codes fall back to English."""
    c = (code or "").strip().lower()
    if c in LANG_NAMES:
        return c
    base = c.replace("_", "-").split("-")[0]
    if base in LANG_NAMES:
        return base
    return DEFAULT_LANG


def _load_locales() -> tuple[
    dict[str, str],
    dict[str, dict[str, str]],
    dict[str, dict[str, dict[str, object]]],
    dict[str, str],
    dict[str, dict[str, str]],
    dict[str, dict[str, str]],
]:
    files = {path.stem for path in _LOCALES_DIR.glob("*.json")}
    expected = set(SUPPORTED_LANGS)
    if files != expected:
        missing = sorted(expected - files)
        extra = sorted(files - expected)
        raise ValueError(f"locale files mismatch: missing={missing}, extra={extra}")

    names: dict[str, str] = {}
    raw: dict[str, dict[str, Any]] = {}
    for lang in SUPPORTED_LANGS:
        path = _LOCALES_DIR / f"{lang}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{path.name}: root must be an object")
        names[lang] = str(data["name"])
        raw[lang] = data

    reference_strings = set(raw[DEFAULT_LANG]["strings"])
    for lang, data in raw.items():
        if set(data["strings"]) != reference_strings:
            raise ValueError(f"{lang}: string keys differ from {DEFAULT_LANG}")
        if set(data["picks"]) != set(_PICK_SCENARIOS):
            raise ValueError(f"{lang}: pick scenarios differ")

    strings: dict[str, dict[str, str]] = {
        key: {lang: raw[lang]["strings"][key] for lang in SUPPORTED_LANGS}
        for key in sorted(reference_strings)
    }
    picks = {lang: raw[lang]["picks"] for lang in SUPPORTED_LANGS}
    start_examples = {lang: str(raw[lang]["start_examples"]) for lang in SUPPORTED_LANGS}
    count_one: dict[str, dict[str, str]] = {}
    sec_one: dict[str, dict[str, str]] = {}
    for lang, data in raw.items():
        forms = data.get("forms", {})
        for key, text in forms.get("count_one", {}).items():
            count_one.setdefault(key, {})[lang] = text
        for key, text in forms.get("sec_one", {}).items():
            sec_one.setdefault(key, {})[lang] = text
    return names, strings, picks, start_examples, count_one, sec_one


LANG_NAMES, STRINGS, PICK_TABLE, _START_EXAMPLES, _COUNT_ONE_FORMS, _TIMED_ONE_FORMS = _load_locales()


def t(lang: str | None, key: str, **kwargs: object) -> str:
    """Return a localized string, substituting `{name}` placeholders."""
    lang = normalize_lang(lang)
    table = STRINGS.get(key, {})
    text = table.get(lang) or table.get(DEFAULT_LANG) or key
    if kwargs.get("count") == 1:
        text = _COUNT_ONE_FORMS.get(key, {}).get(lang, text)
    if kwargs.get("sec") == 1:
        text = _TIMED_ONE_FORMS.get(key, {}).get(lang, text)
    elif key == "progress_thinking" and kwargs.get("sec") == 0:
        cut = text.find("…")
        if cut != -1:
            return text[:cut + 1]
    if key == "start_text":
        examples = _START_EXAMPLES.get(lang)
        if examples:
            text = text.rstrip() + "\n\n" + examples
    if kwargs:
        try:
            return text.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            return text
    return text


def pick_texts(lang: str | None, scenario: str) -> tuple[str, list[str], str]:
    """Return (question, options, template) for a clarification scenario."""
    lang = normalize_lang(lang)
    table = PICK_TABLE.get(lang) or PICK_TABLE[DEFAULT_LANG]
    rec = table.get(scenario) or PICK_TABLE[DEFAULT_LANG].get(scenario, {})
    return (
        str(rec.get("q", "")),
        [str(o) for o in rec.get("opts", [])],
        str(rec.get("tpl", "{original} ({choice})")),
    )
