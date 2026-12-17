"""Regression tests for the bug hunt round 4 (2026-12-17)."""

import time
from unittest.mock import patch

from lumen import chat_state as lumen_chat_state
from lumen import quotas as lq
from lumen import transport_calls as lumen_transport_calls


def test_merge_consent_maps_keeps_newer_local_optout():
    # During a quota outage the person can turn collection on and then off again:
    # local holds optout=now, clean=now-10, while the last remote snapshot still
    # has an older optout. The merge must keep the newer opt-out, not the older
    # remote one that the clean-after pass then lifts.
    now = time.time()
    local = {
        lumen_chat_state.TRACE_OPTOUT_KEY: {"42": now},
        lumen_chat_state.TRACE_CLEAN_AFTER_KEY: {"42": now - 10},
    }
    with patch.dict(lq.GLOBAL_QUOTA, {
        lumen_chat_state.TRACE_OPTOUT_KEY: {"42": now - 20},
        lumen_chat_state.TRACE_CLEAN_AFTER_KEY: {},
    }, clear=True):
        lq._merge_consent_maps(local)
        assert lq.GLOBAL_QUOTA[lumen_chat_state.TRACE_OPTOUT_KEY].get("42") == now


def test_startup_consent_migration_sees_chat_mirror(monkeypatch, tmp_path):
    # The pending-migration journal is drained at startup. It used to run before
    # chat snapshots were restored, so an opt-out that survived only in the chat
    # mirror was copied to nowhere and the journal line was dropped.
    import json

    old_id, new_id = -100900, -100901
    mirror_ts = 1_700_000_000.0
    journal = tmp_path / "migrations.jsonl"
    journal.write_text(json.dumps({"old": old_id, "new": new_id}) + "\n", encoding="utf-8")
    snapshot = lumen_chat_state._serialize_chat_state(
        {"history": [], "recent_media_ids": {}}, trace_optout=mirror_ts,
    )

    def _read(key, path):
        if key == lumen_chat_state.CHAT_INDEX_KEY:
            return json.dumps([old_id])
        if key == lumen_chat_state._chat_storage_key(old_id):
            return json.dumps(snapshot)
        return None

    def _load_quota():
        lq.GLOBAL_QUOTA.clear()
        return True

    monkeypatch.setattr(lumen_chat_state, "_PENDING_MIGRATIONS_FILE", journal)
    monkeypatch.setattr(lumen_chat_state, "_load_replacement_journal", lambda: True)
    monkeypatch.setattr(lumen_chat_state, "_restore_pending_replacement_chats", lambda: set())
    monkeypatch.setattr(lumen_chat_state, "_startup_read_text", _read)
    monkeypatch.setattr(lumen_chat_state, "_save_quota_payload", lambda *a, **k: True)
    monkeypatch.setattr(lumen_chat_state, "_finish_interrupted_chat_deletions", lambda pending: set())
    monkeypatch.setattr(lq, "load_global_quota", _load_quota)
    with patch.dict(lumen_chat_state.chat_state, {}, clear=True):
        lumen_chat_state._load_state_from_disk()
        assert str(new_id) in lumen_chat_state._trace_optout_map()


def test_empty_telegram_base_url_means_default():
    # TELEGRAM_API_BASE_URL= in .env used to become a relative aiogram base
    # "/bot{token}/{method}", so every Telegram call failed.
    normalize = lumen_transport_calls._normalize_telegram_base_url
    assert normalize("") == "https://api.telegram.org"
    assert normalize("   ") == "https://api.telegram.org"


def test_export_reason_ignores_provably_missing_chat_snapshot(monkeypatch):
    # An index id whose per-chat key is provably absent has nothing to back up.
    # Counting it as "not loaded" blocked /export_state forever, stopping the
    # daily backup workflow.
    from lumen import admin as lumen_admin

    monkeypatch.setattr(lumen_chat_state, "_chat_snapshot_unloaded", set())
    monkeypatch.setattr(lumen_chat_state, "_legacy_migration_pending_ids", set())
    monkeypatch.setattr(lumen_chat_state, "_pending_chat_deletions", set())
    monkeypatch.setattr(lumen_chat_state, "_deleting_chat_ids", set())
    monkeypatch.setattr(lumen_chat_state, "_index_extra_ids", {42})
    monkeypatch.setattr(lumen_chat_state, "_chat_snapshot_missing", {42})
    with patch.dict(lumen_chat_state.chat_state, {}, clear=True):
        assert lumen_admin._export_snapshot_incomplete_reason() is None
