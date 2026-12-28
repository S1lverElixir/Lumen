"""Regression tests for bugs found on 2026-12-28."""
import json

from lumen import chat_state as lumen_chat_state
from lumen.formatting import _md_to_html, _md_to_rich_html


def _fake_store(monkeypatch):
    stored: dict[str, str] = {}

    def fake_write(key, path, text):
        stored[key] = text

    def fake_read(key, path):
        return stored.get(key)

    monkeypatch.setattr(lumen_chat_state, "_storage_write_text", fake_write)
    monkeypatch.setattr(lumen_chat_state, "_storage_read_text", fake_read)
    return stored


def test_failed_consent_migration_save_keeps_the_durable_copy(monkeypatch, tmp_path):
    """A failed quota save must keep a parked migration in the durable store too.

    The local journal lives on the ephemeral container disk; dropping the
    durable copy while the local one stays means a restart loses the opt-out.
    """
    stored = _fake_store(monkeypatch)
    journal = tmp_path / "journal.jsonl"
    monkeypatch.setattr(lumen_chat_state, "_PENDING_MIGRATIONS_FILE", journal)
    lumen_chat_state._queue_consent_migration(111, 222)
    assert {"old": 111, "new": 222} in json.loads(stored["lumen:consent_migrations"])

    monkeypatch.setattr(lumen_chat_state, "_copy_consent", lambda old, new: True)
    monkeypatch.setattr(lumen_chat_state, "mark_quota_dirty", lambda: None)
    saved_flag = lumen_chat_state._consent_migration_unsaved
    lumen_chat_state._consent_migration_unsaved = False
    try:
        monkeypatch.setattr(lumen_chat_state, "_save_quota_payload", lambda *a, **k: False)
        assert lumen_chat_state._drain_consent_migrations() is True
        pairs = json.loads(stored["lumen:consent_migrations"])
        assert {"old": 111, "new": 222} in pairs, (
            "the durable copy of a parked consent migration was dropped on a failed save"
        )
    finally:
        lumen_chat_state._consent_migration_unsaved = saved_flag


def test_rich_path_closes_a_fence_glued_to_the_last_code_line():
    """A truncated fence glued to its last code line must stay literal code in rich too.

    The HTML stream path closes such a fence; the rich final path left the
    backticks and markdown operators in prose (asterisks became italics).
    """
    text = "```python\nx = 2 * 3 ** 2\nprint(1)```"
    rich = _md_to_rich_html(text)
    assert rich == _md_to_html(text)
    assert "&lt;i&gt;" not in rich and "<i>" not in rich
    assert "<pre>" in rich
