"""Failure branches of chat-state restore, deletion, consent and shutdown flush."""

import asyncio
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lumen import chat_state as lcs
from lumen import quotas as lq


def test_restore_single_chat_rejects_bad_shapes_and_trims_media_buckets(monkeypatch, caplog):
    with patch.dict(lcs.chat_state, {}, clear=True), caplog.at_level(logging.WARNING, logger="bot"):
        lcs._restore_single_chat(10, "not-a-dict")
        lcs._restore_single_chat(11, {
            "recent_media_ids": {
                "a": "not-a-list",
                "b": [["u1", "m1"], "bad", ["u2", 5], ["u3", "m3", "extra"], ["u4", "m4"]],
                "c": "also-not-a-list",
            },
            "history": None,
            "ctx": ["", 5, "Name: hello", "plain line"],
        })
        assert 10 not in lcs.chat_state
        state = lcs.chat_state[11]

    assert "snapshot is not a dict" in caplog.text
    assert list(state["recent_media_ids"]) == ["b"]
    assert [list(item) for item in state["recent_media_ids"]["b"]] == [["u1", "m1"], ["u4", "m4"]]
    assert state["history"] == [
        {"role": "user", "content": "hello", "addressed": False, "sender": "Name"},
        {"role": "user", "content": "plain line", "addressed": False},
    ]

    monkeypatch.setattr(lcs, "MAX_MEDIA_BUCKETS_PER_CHAT", 2)
    with patch.dict(lcs.chat_state, {}, clear=True):
        lcs._restore_single_chat(12, {
            "recent_media_ids": {
                "a": [["u1", "m1"]],
                "b": [["u2", "m2"]],
                "c": [["u3", "m3"]],
                "d": [["u4", "m4"]],
            },
            "history": [],
        })
        trimmed = lcs.chat_state[12]
    assert list(trimmed["recent_media_ids"]) == ["c", "d"]


@pytest.mark.parametrize("snapshot", [
    {"history": "not-a-list"},
    {"gemini_history": "not-a-list"},
    {"or_history": "not-a-list"},
])
def test_restore_single_chat_skips_non_list_history_variants(snapshot, caplog):
    with patch.dict(lcs.chat_state, {}, clear=True), caplog.at_level(logging.WARNING, logger="bot"):
        lcs._restore_single_chat(12, snapshot)
    assert 12 not in lcs.chat_state
    assert "is not a list" in caplog.text


def test_restore_single_chat_accepts_old_flat_media_list_and_concatenates_split_history():
    snapshot = {
        "recent_media_ids": ["flat", "list"],
        "gemini_history": [{"role": "user", "content": "old gem"}],
        "or_history": [{"role": "assistant", "content": "old or"}],
    }
    with patch.dict(lcs.chat_state, {}, clear=True):
        lcs._restore_single_chat(13, snapshot)
        state = lcs.chat_state[13]
    assert state["recent_media_ids"] == {}
    assert [item["content"] for item in state["history"]] == ["old gem", "old or"]


def test_finish_chat_deletions_early_guards(monkeypatch, caplog):
    monkeypatch.setattr(lcs, "_state_load_failed", False)
    saved = []
    monkeypatch.setattr(lcs, "_save_chat_index_payload", lambda *a, **kw: saved.append(True) or True)
    assert lcs._finish_chat_deletions(set()) == set()
    assert saved == []

    monkeypatch.setattr(lcs, "_state_load_failed", True)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lcs._finish_chat_deletions({1}) == set()
    assert "deletion index publication blocked" in caplog.text

    monkeypatch.setattr(lcs, "_state_load_failed", False)
    monkeypatch.setattr(lcs, "_read_replacement_journal_unlocked", lambda: (_ for _ in ()).throw(OSError("journal")))
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lcs._finish_chat_deletions({1}) == set()
    assert "Reading chat deletion journal failed" in caplog.text

    monkeypatch.setattr(lcs, "_read_replacement_journal_unlocked", lambda: {})
    monkeypatch.setattr(lcs, "_storage_delete_text", lambda *a, **kw: (_ for _ in ()).throw(OSError("delete")))
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lcs._finish_chat_deletions({1}, delete_snapshots=True) == set()
    assert "Removing interrupted chat snapshot" in caplog.text


def _deletion_harness(monkeypatch, pending):
    monkeypatch.setattr(lcs, "_state_load_failed", False)
    monkeypatch.setattr(lcs, "_read_replacement_journal_unlocked", lambda: dict(pending))
    monkeypatch.setattr(lcs, "_replacement_journal_lock", lcs.threading.RLock())
    monkeypatch.setattr(lcs, "_replacement_state_lock", lcs.threading.RLock())
    monkeypatch.setattr(lcs, "_index_generation", 0)
    monkeypatch.setattr(lcs, "_index_extra_ids", set())
    monkeypatch.setattr(lcs, "_legacy_migration_pending_ids", set())
    monkeypatch.setattr(lcs, "_deletion_index_pending_ids", set())
    monkeypatch.setattr(lcs, "_pending_chat_deletions", set())
    monkeypatch.setattr(lcs, "_replacement_generations", {})
    monkeypatch.setattr(lcs, "_replacement_ambiguous_clears", {})
    saved = {}

    def fake_save(payload, generation=None):
        saved["payload"] = payload
        saved["generation"] = generation
        return True

    monkeypatch.setattr(lcs, "_save_chat_index_payload", fake_save)
    monkeypatch.setattr(lcs, "_index_document", lambda **kw: [])
    return saved


def test_finish_chat_deletions_publication_exception_and_stale_order(monkeypatch, caplog):
    pending = {1: ("delete", "g1")}
    _deletion_harness(monkeypatch, pending)
    monkeypatch.setattr(lcs, "_index_document", lambda **kw: (_ for _ in ()).throw(RuntimeError("index")))
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lcs._finish_chat_deletions({1}) == set()
    assert "Publishing chat deletion index failed" in caplog.text

    _deletion_harness(monkeypatch, {1: ("delete", None)})
    clear_calls = []

    def clear_forbidden(cid):
        clear_calls.append(cid)
        return True

    monkeypatch.setattr(lcs, "_clear_deletion_journal_locked", clear_forbidden)
    order = SimpleNamespace(generation=99)
    assert lcs._finish_chat_deletions({1}, generation=1, order=order) == set()
    assert clear_calls == []


def test_finish_chat_deletions_recreated_chat_is_not_cleared(monkeypatch, caplog):
    pending = {1: ("delete", "g1")}
    _deletion_harness(monkeypatch, pending)

    def clear_then_recreate(cid):
        # Simulate a chat recreated in the tiny window after the journal clear.
        lcs._recreated_chat_ids.add(cid)
        return True

    monkeypatch.setattr(lcs, "_clear_deletion_journal_locked", clear_then_recreate)
    lcs._pending_chat_deletions.add(1)
    order = SimpleNamespace(generation=1)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lcs._finish_chat_deletions({1}, generation=1, order=order) == set()
    assert 1 in lcs._pending_chat_deletions


def test_finish_chat_deletions_journal_clear_failures_and_reconcile(monkeypatch, caplog):
    pending = {
        1: ("delete", "g1"),
        2: ("replacement", "g2"),
        3: ("replacement", "g3"),
    }
    _deletion_harness(monkeypatch, pending)
    monkeypatch.setattr(lcs, "_clear_deletion_journal_locked", lambda cid: False)

    def replacement_clear(cid, gen):
        if cid == 2:
            raise OSError("journal write")
        return False

    monkeypatch.setattr(lcs, "_clear_replacement_journal_locked", replacement_clear)
    reconciled = []
    monkeypatch.setattr(lcs, "_reconcile_replacement_state_locked", lambda cid: reconciled.append(cid))
    lcs._pending_chat_deletions.update({1, 2, 3, 4, 5})
    with patch.dict(lcs.chat_state, {4: {"history": []}}, clear=True), caplog.at_level(logging.WARNING, logger="bot"):
        completed = lcs._finish_chat_deletions({1, 2, 3, 4, 5})

    assert completed == {5}
    assert reconciled == [5]
    assert "deletion journal could not be cleared" in caplog.text
    assert "replacement journal could not be cleared" in caplog.text
    assert {1, 2, 3, 4} <= lcs._pending_chat_deletions
    assert 5 not in lcs._pending_chat_deletions


def test_drain_consent_migrations_read_error(monkeypatch, tmp_path, caplog):
    journal = tmp_path / "journal_dir"
    journal.mkdir()
    monkeypatch.setattr(lcs, "_PENDING_MIGRATIONS_FILE", journal)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lcs._drain_consent_migrations() is False
    assert "Reading consent migration journal failed" in caplog.text


def test_drain_consent_migrations_drops_malformed_and_retains_failed(monkeypatch, tmp_path, caplog):
    journal = tmp_path / "migrations.jsonl"
    journal.write_text('not-json\n{"old": 1, "new": 2}\n{"old": 3, "new": 4}\n', encoding="utf-8")
    monkeypatch.setattr(lcs, "_PENDING_MIGRATIONS_FILE", journal)
    monkeypatch.setattr(lcs, "mark_quota_dirty", lambda: None)

    def copy(old, new):
        if old == 1:
            raise RuntimeError("temp failure")
        return False

    monkeypatch.setattr(lcs, "_copy_consent", copy)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lcs._drain_consent_migrations() is False
    assert "malformed consent migration" in caplog.text
    assert "Consent migration failed old_chat=1 new_chat=2" in caplog.text
    assert journal.read_text(encoding="utf-8") == '{"old": 1, "new": 2}\n'


def test_drain_consent_migrations_retain_replace_failure_and_unlink_failure(monkeypatch, tmp_path, caplog):
    journal = tmp_path / "migrations.jsonl"
    journal.write_text('{"old": 1, "new": 2}\n', encoding="utf-8")
    monkeypatch.setattr(lcs, "_PENDING_MIGRATIONS_FILE", journal)
    monkeypatch.setattr(lcs, "_copy_consent", lambda old, new: (_ for _ in ()).throw(RuntimeError("boom")))
    real_replace = Path.replace

    def broken_replace(self, target):
        raise OSError("replace failed")

    monkeypatch.setattr(Path, "replace", broken_replace)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lcs._drain_consent_migrations() is False
    assert "Retaining consent migration journal failed" in caplog.text
    monkeypatch.setattr(Path, "replace", real_replace)

    class _UnlinkFail:
        def exists(self):
            return True

        def read_text(self, encoding="utf-8"):
            return '{"old": 1, "new": 2}\n'

        def unlink(self):
            raise OSError("cannot unlink")

    monkeypatch.setattr(lcs, "_PENDING_MIGRATIONS_FILE", _UnlinkFail())
    monkeypatch.setattr(lcs, "_copy_consent", lambda old, new: False)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lcs._drain_consent_migrations() is False
    assert "Clearing consent migration journal failed" in caplog.text


def test_migrate_chat_consent_paths(monkeypatch):
    monkeypatch.setattr(lcs, "_collection_settings_available", lambda: True)
    monkeypatch.setattr(lcs, "_copy_consent", lambda old, new: False)
    assert asyncio.run(lcs._migrate_chat_consent(1, 2)) is True

    monkeypatch.setattr(lcs, "_copy_consent", lambda old, new: True)
    monkeypatch.setattr(lcs, "mark_quota_dirty", lambda: None)
    synced = []
    dirty = []
    monkeypatch.setattr(lcs, "_sync_chat_consent_state", lambda cid: synced.append(cid))
    monkeypatch.setattr(lcs, "mark_state_dirty", lambda cid: dirty.append(cid))

    async def save_ok():
        return True

    monkeypatch.setattr(lcs, "_save_quota_snapshot_now", save_ok)
    with patch.dict(lcs.chat_state, {2: {"history": []}}, clear=True):
        assert asyncio.run(lcs._migrate_chat_consent(1, 2)) is True
    assert synced == [2]
    assert dirty == [2]

    async def save_fail():
        return False

    monkeypatch.setattr(lcs, "_save_quota_snapshot_now", save_fail)
    queued = []
    monkeypatch.setattr(lcs, "_queue_consent_migration", lambda old, new: queued.append((old, new)))
    with patch.dict(lcs.chat_state, {}, clear=True):
        assert asyncio.run(lcs._migrate_chat_consent(1, 2)) is False
    assert queued == [(1, 2)]

    monkeypatch.setattr(lcs, "_copy_consent", lambda old, new: (_ for _ in ()).throw(RuntimeError("copy")))
    monkeypatch.setattr(lcs, "_queue_consent_migration", lambda old, new: (_ for _ in ()).throw(OSError("queue")))
    assert asyncio.run(lcs._migrate_chat_consent(1, 2)) is False


def test_find_user_ids_by_username_ignores_malformed_entries():
    assert lcs._find_user_ids_by_username(123) == []
    assert lcs._find_user_ids_by_username("  @  ") == []
    state = {
        "bad": "not-a-dict",
        "user_names": "not-a-dict",
        1: {"user_names": {
            "41": {"username": "@Alice"},
            "bad-id": {"username": "alice"},
            "42": "not-a-dict",
            "43": {"username": "other"},
        }},
    }
    ban_meta = {
        lcs.BAN_META_KEY: {
            "not-int": {"username": "alice"},
            "55": {"username": " ALICE "},
            "56": "not-a-dict",
            "57": {"username": "other"},
        },
    }
    with patch.dict(lcs.chat_state, state, clear=True), patch.dict(lq.GLOBAL_QUOTA, ban_meta, clear=True):
        assert lcs._find_user_ids_by_username("alice") == [41, 55]


def test_merge_chat_consent_from_snapshot_updates_clean_and_clears_stale_optout(monkeypatch):
    now = time.time()
    quota = {
        lcs.TRACE_OPTOUT_KEY: {"5": now - 50},
        lcs.TRACE_CLEAN_AFTER_KEY: {"5": now - 100},
    }
    dirty = []
    monkeypatch.setattr(lcs, "mark_quota_dirty", lambda: dirty.append(True))
    with patch.dict(lq.GLOBAL_QUOTA, quota, clear=True), \
         patch.dict(lcs.chat_state, {5: {"history": []}}, clear=True):
        lcs._merge_chat_consent_from_snapshot(5, {"trace_clean_after": now - 10})
        assert lq.GLOBAL_QUOTA[lcs.TRACE_CLEAN_AFTER_KEY]["5"] == pytest.approx(now - 10)
        assert "5" not in lq.GLOBAL_QUOTA[lcs.TRACE_OPTOUT_KEY]
        assert lcs.chat_state[5]["trace_clean_after"] == pytest.approx(now - 10)
        assert len(dirty) == 1


def test_merge_chat_consent_from_snapshot_logs_exception(monkeypatch, caplog):
    monkeypatch.setattr(lcs, "_consent_stamp", lambda value: (_ for _ in ()).throw(RuntimeError("bad")))
    with caplog.at_level(logging.WARNING, logger="bot"):
        lcs._merge_chat_consent_from_snapshot(6, {"trace_optout": 1})
    assert "Restoring consent for chat 6 failed: bad" in caplog.text


def test_set_collection_enabled_unchanged_unavailable_and_exception(monkeypatch):
    monkeypatch.setattr(lcs, "_trim_consent_map", lambda bucket: None)
    monkeypatch.setattr(lcs, "mark_quota_dirty", lambda: None)
    monkeypatch.setattr(lcs, "_trace_clean_after_map", lambda create=False: {})
    optout = {"9": 123.0}
    monkeypatch.setattr(lcs, "_trace_optout_map", lambda create=False: optout)
    quota = {lcs.TRACE_OPTOUT_KEY: optout}
    with patch.dict(lq.GLOBAL_QUOTA, quota, clear=True), patch.dict(lcs.chat_state, {}, clear=True):
        assert asyncio.run(lcs._set_collection_enabled(9, False)) is True

    monkeypatch.setattr(lcs, "_collection_settings_available", lambda: False)
    monkeypatch.setattr(lcs, "_consent_save_pending", set())
    with patch.dict(lq.GLOBAL_QUOTA, quota, clear=True), patch.dict(lcs.chat_state, {}, clear=True):
        assert asyncio.run(lcs._set_collection_enabled(8, False)) is False
    assert 8 in lcs._consent_save_pending

    monkeypatch.setattr(lcs, "_trace_optout_map", lambda create=False: (_ for _ in ()).throw(RuntimeError("maps")))
    assert asyncio.run(lcs._set_collection_enabled(8, False)) is False


def test_save_quota_snapshot_now_failure_branches(monkeypatch, caplog):
    monkeypatch.setattr(lcs, "_quota_load_failed", True)
    assert asyncio.run(lcs._save_quota_snapshot_now()) is False

    monkeypatch.setattr(lcs, "_quota_load_failed", False)
    bad = {"bad": {1, 2}}
    with patch.dict(lq.GLOBAL_QUOTA, bad, clear=True), caplog.at_level(logging.WARNING, logger="bot"):
        assert asyncio.run(lcs._save_quota_snapshot_now()) is False
    assert "Failed to serialize quota snapshot for consent" in caplog.text

    with patch.dict(lq.GLOBAL_QUOTA, {"quota_day": "x"}, clear=True):
        monkeypatch.setattr(lcs, "_save_quota_payload", lambda *a, **kw: (_ for _ in ()).throw(OSError("io")))
        with caplog.at_level(logging.WARNING, logger="bot"):
            assert asyncio.run(lcs._save_quota_snapshot_now()) is False
        assert "Failed to save quota snapshot for consent (OSError)" in caplog.text

        monkeypatch.setattr(lcs, "_save_quota_payload", lambda *a, **kw: False)
        monkeypatch.setattr(lcs, "_quota_generation", 1)
        with caplog.at_level(logging.WARNING, logger="bot"):
            assert asyncio.run(lcs._save_quota_snapshot_now()) is False
        assert "Failed to save quota snapshot for consent" in caplog.text


def _patch_load(monkeypatch, *, index_raw=None, chats=None, legacy_raw=None, parse_index=None):
    monkeypatch.setattr(lcs, "_load_replacement_journal", lambda: True)
    monkeypatch.setattr(lcs, "_restore_pending_replacement_chats", lambda: set())
    monkeypatch.setattr(lcs, "_drain_consent_migrations", lambda: False)
    monkeypatch.setattr(lcs, "_fail_closed_if_consent_missing", lambda quota_loaded: None)
    monkeypatch.setattr(lcs, "_finish_interrupted_chat_deletions", lambda ids: None)
    monkeypatch.setattr(lq, "load_global_quota", lambda: True)
    monkeypatch.setattr(lcs, "_index_extra_ids", set())
    monkeypatch.setattr(lcs, "_unindexed_chat_ids", set())
    monkeypatch.setattr(lcs, "_legacy_migration_pending_ids", set())
    monkeypatch.setattr(lcs, "_created_during_outage", set())
    monkeypatch.setattr(lcs, "_deleted_chat_ids", set())
    monkeypatch.setattr(lcs, "_deletion_index_pending_ids", set())
    monkeypatch.setattr(lcs, "_recreated_chat_ids", set())
    monkeypatch.setattr(lcs, "_replacement_publication_dirty", set())
    monkeypatch.setattr(lcs, "_chat_snapshot_unloaded", set())
    monkeypatch.setattr(lcs, "_state_load_failed", False)
    monkeypatch.setattr(lcs, "_quota_load_failed", False)
    monkeypatch.setattr(lcs, "_index_retry_last_ts", 0.0)
    monkeypatch.setattr(lcs, "_replacement_journal_load_failed", False)
    monkeypatch.setattr(lcs, "_dirty_chat_ids", set())
    if parse_index is not None:
        monkeypatch.setattr(lcs, "_parse_index_document", parse_index)
    chats = chats or {}

    def fake_read(key, path=None):
        if key == lcs.CHAT_INDEX_KEY:
            return index_raw
        if key == "lumen:chat_state":
            return legacy_raw
        return chats.get(key)

    monkeypatch.setattr(lcs, "_storage_read_text", fake_read)
    return chats


def test_load_state_from_disk_skips_bad_ids_corrupt_json_and_invalid_snapshot(monkeypatch, caplog):
    chats = {
        lcs._chat_storage_key(1): "{bad json",
        lcs._chat_storage_key(2): json.dumps({"history": []}),
        lcs._chat_storage_key(3): json.dumps({"schema_version": 999, "history": []}),
    }
    _patch_load(
        monkeypatch,
        index_raw=json.dumps([1, 2, 3]),
        chats=chats,
        parse_index=lambda raw: ([1, "bad", 2, 3], set()),
    )
    with patch.dict(lcs.chat_state, {}, clear=True), caplog.at_level(logging.WARNING, logger="bot"):
        lcs._load_state_from_disk()
        assert 2 in lcs.chat_state
        assert 1 not in lcs.chat_state
        assert 3 not in lcs.chat_state
        # An unreadable snapshot is kept aside and the chat continues (plan P2);
        # before, the chat stayed frozen and lost every new message.
        assert not {1, 3} & lcs._chat_snapshot_unloaded
        assert {1, 3} <= lcs._index_extra_ids
        assert {1, 3} <= lcs._dirty_chat_ids
    assert "Failed to parse chat state 1" in caplog.text
    assert "Skip chat 3: restore failed" in caplog.text


def test_load_state_from_disk_marks_legacy_pending_chat_dirty(monkeypatch):
    _patch_load(
        monkeypatch,
        index_raw=json.dumps({"ids": [1], "legacy_pending": [1]}),
        chats={lcs._chat_storage_key(1): json.dumps({"history": []})},
    )
    with patch.dict(lcs.chat_state, {}, clear=True):
        lcs._load_state_from_disk()
        assert 1 in lcs.chat_state
    assert 1 in lcs._dirty_chat_ids


def test_load_state_from_disk_recovers_pending_chat_from_legacy_blob(monkeypatch):
    _patch_load(
        monkeypatch,
        index_raw=json.dumps({"ids": [1, 2], "legacy_pending": [1, 2]}),
        chats={},
        legacy_raw=json.dumps({"1": {"history": []}}),
    )
    with patch.dict(lcs.chat_state, {}, clear=True):
        lcs._load_state_from_disk()
        assert 1 in lcs.chat_state
        assert 2 not in lcs.chat_state
    assert 1 in lcs._dirty_chat_ids
    assert 2 in lcs._chat_snapshot_unloaded


def test_load_state_from_disk_reports_legacy_fallback_parse_failure(monkeypatch, caplog):
    _patch_load(
        monkeypatch,
        index_raw=json.dumps({"ids": [1], "legacy_pending": [1]}),
        chats={},
        legacy_raw="{not-json",
    )
    with patch.dict(lcs.chat_state, {}, clear=True), caplog.at_level(logging.WARNING, logger="bot"):
        lcs._load_state_from_disk()
    assert "Failed to parse legacy fallback" in caplog.text


def test_load_state_from_disk_outer_exception_keeps_write_guard(monkeypatch, caplog):
    _patch_load(monkeypatch, index_raw=None, chats={}, legacy_raw="{not-json")
    with patch.dict(lcs.chat_state, {}, clear=True), caplog.at_level(logging.WARNING, logger="bot"):
        lcs._load_state_from_disk()
    assert lcs._state_load_failed is True
    assert "Restoring states failed" in caplog.text


def test_legacy_load_excludes_recreated_chat_from_migration_gates(monkeypatch):
    # A journal-recovered replacement is published through its own barrier; putting it
    # into the legacy migration sets blocked every flush (index gated, chats unindexed).
    _patch_load(
        monkeypatch,
        index_raw=None,
        chats={},
        legacy_raw=json.dumps({"5": {"history": []}, "7": {"history": []}}),
    )

    def pending_restore():
        lcs.chat_state[5] = {"history": []}
        lcs._recreated_chat_ids.add(5)
        lcs._dirty_chat_ids.add(5)
        return set()

    monkeypatch.setattr(lcs, "_restore_pending_replacement_chats", pending_restore)
    with patch.dict(lcs.chat_state, {}, clear=True):
        lcs._load_state_from_disk()
        assert 5 in lcs.chat_state and 7 in lcs.chat_state
        assert 5 not in lcs._unindexed_chat_ids
        assert 5 not in lcs._legacy_migration_pending_ids
        assert 7 in lcs._unindexed_chat_ids
        assert 7 in lcs._legacy_migration_pending_ids


def test_save_quota_snapshot_now_retries_when_superseded_by_concurrent_mutation(monkeypatch):
    # A normal quota mutation between serialize and write used to turn the consent save
    # into a false storage failure; the newer generation must be written instead.
    writes = []
    monkeypatch.setattr(lcs, "_quota_load_failed", False)
    monkeypatch.setattr(lcs, "_quota_generation", 0)
    monkeypatch.setattr(lcs, "_quota_dirty", True)
    monkeypatch.setattr(lcs, "_storage_write_text", lambda key, path, payload: writes.append(payload))
    lcs._quota_write_lock.acquire()

    async def scenario():
        task = asyncio.create_task(lcs._save_quota_snapshot_now())
        await asyncio.sleep(0.02)
        lcs.mark_quota_dirty()
        lcs._quota_write_lock.release()
        return await asyncio.wait_for(task, timeout=5)

    try:
        assert asyncio.run(scenario()) is True
    finally:
        if lcs._quota_write_lock.locked():
            lcs._quota_write_lock.release()
    assert writes


def test_load_state_from_disk_skips_recreated_chat_in_legacy_blob(monkeypatch):
    _patch_load(monkeypatch, index_raw=None, chats={}, legacy_raw=json.dumps({"5": {"history": []}}))
    recreated = set()

    def pending_restore():
        recreated.add(5)
        lcs._recreated_chat_ids.add(5)
        return set()

    monkeypatch.setattr(lcs, "_restore_pending_replacement_chats", pending_restore)
    with patch.dict(lcs.chat_state, {}, clear=True):
        lcs._load_state_from_disk()
        assert 5 not in lcs.chat_state


def test_flush_state_now_cancels_existing_and_recreated_deletions(monkeypatch):
    cancelled = []
    monkeypatch.setattr(lcs, "_state_loading", False)
    monkeypatch.setattr(lcs, "_state_load_failed", False)
    monkeypatch.setattr(lcs, "_index_dirty", False)
    monkeypatch.setattr(lcs, "_pending_chat_deletions", {10})
    monkeypatch.setattr(lcs, "_dirty_chat_ids", set())
    monkeypatch.setattr(lcs, "_recreated_chat_ids", set())
    monkeypatch.setattr(lcs, "_unindexed_chat_ids", set())
    monkeypatch.setattr(lcs, "_chat_snapshot_unloaded", set())
    monkeypatch.setattr(lcs, "_legacy_migration_pending_ids", set())
    monkeypatch.setattr(lcs, "_persist_migration_progress_sync", lambda ids: None)
    monkeypatch.setattr(lcs, "_cancel_chat_deletion", lambda cid: cancelled.append(cid))
    with patch.dict(lcs.chat_state, {10: {"history": []}}, clear=True):
        lcs._flush_state_now()
    assert cancelled == [10]

    cancelled.clear()
    monkeypatch.setattr(lcs, "_pending_chat_deletions", {11})

    def delete_and_recreate(cid):
        lcs.chat_state[cid] = {"history": []}
        return True

    monkeypatch.setattr(lcs, "_delete_chat_storage", delete_and_recreate)
    with patch.dict(lcs.chat_state, {}, clear=True):
        lcs._flush_state_now()
    assert cancelled == [11]


def test_flush_state_now_index_skip_and_dirty_filters(monkeypatch, caplog):
    monkeypatch.setattr(lcs, "_state_loading", False)
    monkeypatch.setattr(lcs, "_state_load_failed", True)
    monkeypatch.setattr(lcs, "_pending_chat_deletions", set())
    monkeypatch.setattr(lcs, "_dirty_chat_ids", {21, 22})
    monkeypatch.setattr(lcs, "_recreated_chat_ids", set())
    monkeypatch.setattr(lcs, "_unindexed_chat_ids", {21})
    monkeypatch.setattr(lcs, "_chat_snapshot_unloaded", set())
    monkeypatch.setattr(lcs, "_legacy_migration_pending_ids", set())
    monkeypatch.setattr(lcs, "_index_dirty", False)
    monkeypatch.setattr(lcs, "_recover_index_ids", lambda: False)
    monkeypatch.setattr(lcs, "_persist_migration_progress_sync", lambda ids: None)
    monkeypatch.setattr(lcs, "_save_chat_to_storage", lambda cid, st: (_ for _ in ()).throw(AssertionError("must not save")))
    with patch.dict(lcs.chat_state, {}, clear=True), caplog.at_level(logging.WARNING, logger="bot"):
        lcs._flush_state_now()
    assert "Skip index save: startup load failed" in caplog.text
    assert 21 in lcs._dirty_chat_ids
    assert 22 not in lcs._dirty_chat_ids
