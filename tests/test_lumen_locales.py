"""Locale loader validation: file set, JSON shape and key consistency."""

import json
import shutil
from pathlib import Path

import pytest

from lumen import lang as lumen_lang

LOCALES = Path(lumen_lang.__file__).with_name("locales")


def _copy_all(tmp_path):
    target = tmp_path / "locales"
    shutil.copytree(LOCALES, target)
    return target


def test_locale_loader_rejects_missing_or_extra_language_file(monkeypatch, tmp_path):
    target = _copy_all(tmp_path)
    (target / "en.json").unlink()
    monkeypatch.setattr(lumen_lang, "_LOCALES_DIR", target)
    with pytest.raises(ValueError, match="locale files mismatch"):
        lumen_lang._load_locales()

    target = _copy_all(tmp_path / "extra")
    (target / "xx.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(lumen_lang, "_LOCALES_DIR", target)
    with pytest.raises(ValueError, match="locale files mismatch"):
        lumen_lang._load_locales()


def test_locale_loader_rejects_malformed_json_and_non_object(monkeypatch, tmp_path):
    target = tmp_path / "locales"
    target.mkdir()
    (target / "en.json").write_text("{", encoding="utf-8")
    monkeypatch.setattr(lumen_lang, "_LOCALES_DIR", target)
    monkeypatch.setattr(lumen_lang, "SUPPORTED_LANGS", ("en",))
    with pytest.raises(ValueError):
        lumen_lang._load_locales()

    (target / "en.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="root must be an object"):
        lumen_lang._load_locales()


def test_locale_loader_rejects_mismatched_keys_or_pick_scenarios(monkeypatch, tmp_path):
    target = tmp_path / "locales"
    target.mkdir()
    en = json.loads((LOCALES / "en.json").read_text(encoding="utf-8"))
    fr = json.loads(json.dumps(en))
    fr["strings"]["only_in_fr"] = "extra"
    (target / "en.json").write_text(json.dumps(en, ensure_ascii=False), encoding="utf-8")
    (target / "fr.json").write_text(json.dumps(fr, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(lumen_lang, "_LOCALES_DIR", target)
    monkeypatch.setattr(lumen_lang, "SUPPORTED_LANGS", ("en", "fr"))
    monkeypatch.setattr(lumen_lang, "DEFAULT_LANG", "en")
    with pytest.raises(ValueError, match="string keys differ"):
        lumen_lang._load_locales()

    fr = json.loads(json.dumps(en))
    del fr["picks"]["games"]
    (target / "fr.json").write_text(json.dumps(fr, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="pick scenarios differ"):
        lumen_lang._load_locales()
