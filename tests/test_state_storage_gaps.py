"""State storage validation, replacement journal parsing and quota-day fallback."""

import logging
from datetime import datetime, timezone

import pytest

from lumen import state_storage as storage


def test_validate_replacement_journal_rejects_malformed_documents():
    assert storage._validate_replacement_journal("not-a-dict") is None
    base = {"schema_version": storage.CHAT_REPLACEMENT_SCHEMA_VERSION, "pending": {}}
    assert storage._validate_replacement_journal(base) == {}
    assert storage._validate_replacement_journal({**base, "schema_version": 999}) is None
    assert storage._validate_replacement_journal({**base, "pending": []}) is None
    assert storage._validate_replacement_journal({**base, "pending": {"1": "bad-generation"}}) is None
    assert storage._validate_replacement_journal({**base, "pending": {"1": {"kind": "other"}}}) is None
    assert storage._validate_replacement_journal({**base, "pending": {"x": {"kind": "delete"}}}) is None
    assert storage._validate_replacement_journal({**base, "pending": {"01": {"kind": "delete"}}}) is None
    gen = "a" * 32
    valid = storage._validate_replacement_journal({
        **base,
        "pending": {"7": gen, "8": {"kind": "delete"}},
    })
    assert valid == {7: ("replacement", gen), 8: ("delete", None)}


def test_finite_and_json_integer_helpers_survive_huge_python_integers():
    assert storage._is_finite_positive_number(10 ** 400) is False
    assert storage._is_finite_positive_number(0) is False
    assert storage._is_json_integer(10 ** 400) is False
    assert storage._is_json_integer(1.0) is True
    assert storage._is_json_integer(True) is False


def _valid_snapshot():
    return {
        "schema_version": storage.CHAT_STATE_SCHEMA_VERSION,
        "history": [],
        "memory_pending": [],
        "recent_media_ids": {},
        "user_names": {},
        "memory_summary": "",
        "lang": "ru",
        "memory_enabled": True,
        "last_draw_prompt": "",
        "last_activity": 0,
        "last_drawn_at": 0,
        "draw_versions": [],
        "draw_redo": [],
    }


@pytest.mark.parametrize("field,value", [
    ("schema_version", 999),
    ("last_draw_prompt", 123),
    ("replacement_generation", "bad generation"),
    ("trace_optout", -1),
    ("last_activity", float("nan")),
    ("last_drawn_message_id", "5"),
    ("draw_versions", [{"file_id": 5}]),
])
def test_validate_chat_snapshot_rejects_malformed_fields(field, value):
    snapshot = _valid_snapshot()
    assert storage._validate_chat_snapshot(snapshot) is True
    snapshot[field] = value
    assert storage._validate_chat_snapshot(snapshot) is False


def test_validate_chat_snapshot_rejects_malformed_history_media():
    snapshot = _valid_snapshot()
    snapshot["history"] = [{"role": "user", "content": "hi", "media": [
        {"file_id": ["bad"], "mime": "image/jpeg"},
    ]}]
    assert storage._validate_chat_snapshot(snapshot) is False
    snapshot["history"] = [{"role": "user", "content": "hi", "media": [
        {"file_id": "ok", "mime": "image/jpeg"},
    ]}]
    assert storage._validate_chat_snapshot(snapshot) is True


def test_quota_day_helpers_fall_back_to_utc_when_zoneinfo_fails(monkeypatch, caplog):
    import zoneinfo

    def broken_zone(name):
        raise RuntimeError("no tzdata")

    fixed = datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc)
    naive = datetime(2026, 12, 13, 23, 0)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is not None else naive

    monkeypatch.setattr(zoneinfo, "ZoneInfo", broken_zone)
    monkeypatch.setattr(storage, "datetime", FixedDatetime)
    monkeypatch.setattr(storage, "_TZ_FALLBACK_LOGGED", False)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert 0.0 <= storage._quota_day_reset_in_sec() <= 86400.0
        today = storage._current_quota_day()
        storage._current_quota_day()
    assert today == "2026-12-14"
    assert caplog.text.count("ZoneInfo(America/Los_Angeles) unavailable") == 1
