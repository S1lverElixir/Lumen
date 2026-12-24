"""tests/test_reliability_consent.py — the consent-migration journal.

A group upgrade during a quota outage parks the pair "old chat -> new chat"
so the opt-out can be copied once the quota store is readable again. The
journal lived only in a local file, and that file is on the container's
ephemeral disk: a restart before the quota snapshot landed dropped the pair,
and the new chat id resumed trace collection without consent.
"""
import json

from lumen import chat_state as lumen_chat_state


def _fake_store(monkeypatch):
    stored: dict[str, str] = {}

    def fake_write(key, path, text):
        stored[key] = text

    def fake_read(key, path):
        return stored.get(key)

    monkeypatch.setattr(lumen_chat_state, "_storage_write_text", fake_write)
    monkeypatch.setattr(lumen_chat_state, "_storage_read_text", fake_read)
    return stored


def test_consent_migration_is_parked_in_the_durable_store(monkeypatch, tmp_path):
    """The pair must not live only on the ephemeral local disk."""
    stored = _fake_store(monkeypatch)
    monkeypatch.setattr(
        lumen_chat_state, "_PENDING_MIGRATIONS_FILE", tmp_path / "journal.jsonl",
    )
    lumen_chat_state._queue_consent_migration(111, 222)
    assert "lumen:consent_migrations" in stored, (
        "the consent migration was parked only in the local (ephemeral) journal"
    )
    pairs = json.loads(stored["lumen:consent_migrations"])
    assert {"old": 111, "new": 222} in pairs


def test_consent_migration_survives_a_restart(monkeypatch, tmp_path):
    """After a restart the local journal is gone; the durable pair is still applied."""
    stored = _fake_store(monkeypatch)
    journal = tmp_path / "journal.jsonl"
    monkeypatch.setattr(lumen_chat_state, "_PENDING_MIGRATIONS_FILE", journal)
    lumen_chat_state._queue_consent_migration(111, 222)

    # The restart: the ephemeral disk is empty, the durable store still has the pair.
    journal.unlink()
    applied = []
    monkeypatch.setattr(
        lumen_chat_state, "_copy_consent",
        lambda old, new: (applied.append((old, new)), False)[1],
    )
    monkeypatch.setattr(lumen_chat_state, "mark_quota_dirty", lambda: None)
    lumen_chat_state._drain_consent_migrations()
    assert (111, 222) in applied, (
        "the parked opt-out was lost on the restart: the new chat id would "
        "resume trace collection without consent"
    )


def test_applied_consent_migration_is_dropped_from_both_stores(monkeypatch, tmp_path):
    """A migrated pair must not be applied twice on the next drain."""
    stored = _fake_store(monkeypatch)
    journal = tmp_path / "journal.jsonl"
    monkeypatch.setattr(lumen_chat_state, "_PENDING_MIGRATIONS_FILE", journal)
    lumen_chat_state._queue_consent_migration(111, 222)
    applied = []
    monkeypatch.setattr(
        lumen_chat_state, "_copy_consent",
        lambda old, new: (applied.append((old, new)), True)[1],
    )
    monkeypatch.setattr(lumen_chat_state, "mark_quota_dirty", lambda: None)
    lumen_chat_state._drain_consent_migrations()
    assert (111, 222) in applied
    assert json.loads(stored["lumen:consent_migrations"]) == []
