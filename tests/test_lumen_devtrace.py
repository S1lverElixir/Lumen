"""test_lumen_devtrace.py contains a JSONL trace of requests and responses for debugging."""
import asyncio
import logging
from types import SimpleNamespace

import pytest

import bot
from lumen import devtrace as lumen_devtrace
from tests.bot_test_helpers import _FakeAdminRequest
from lumen import config as lumen_config
from lumen import sending as lumen_rich
from lumen import chat_state as lumen_chat_state
from lumen import message_core as lumen_message_core
from lumen import quotas as lumen_quotas
from lumen import admin as lumen_admin


def _opt_out(chat_id):
    lumen_quotas.GLOBAL_QUOTA.setdefault(lumen_chat_state.TRACE_OPTOUT_KEY, {})[str(chat_id)] = 1.0


def _fake_quota_save(monkeypatch, result=True):
    calls = []
    results = list(result) if isinstance(result, (list, tuple)) else None

    async def fake():
        calls.append(True)
        if results is not None:
            return results.pop(0) if results else False
        return result

    monkeypatch.setattr(lumen_chat_state, "_save_quota_snapshot_now", fake)
    return calls


@pytest.fixture(autouse=True)
def _ready_consent_store():
    # Consent lives in the quota store; a load outage elsewhere in the suite would otherwise
    # fail closed and turn these trace assertions red for the wrong reason.
    previous_state = lumen_chat_state._state_load_failed
    previous_quota = lumen_chat_state._quota_load_failed
    lumen_chat_state._state_load_failed = False
    lumen_chat_state._quota_load_failed = False
    try:
        yield
    finally:
        lumen_chat_state._state_load_failed = previous_state
        lumen_chat_state._quota_load_failed = previous_quota


def _enable_trace(monkeypatch, tmp_path):
    monkeypatch.setenv("DEV_TRACE_PATH", str(tmp_path / "trace.jsonl"))


def test_devtrace_is_enabled_by_default(monkeypatch, tmp_path):
    # The old DEV_TRACE switch is gone: even its "off" value must not stop collection.
    monkeypatch.setenv("DEV_TRACE", "0")
    _enable_trace(monkeypatch, tmp_path)
    assert lumen_devtrace.enabled() is True
    assert lumen_devtrace.record_answer(1, user_text="hi", reply="hello") is True
    assert (tmp_path / "trace.jsonl").exists()


def test_devtrace_skips_chat_that_opted_out(monkeypatch, tmp_path):
    # The old code would write here because DEV_TRACE=1; the opt-out must win over the env switch.
    monkeypatch.setenv("DEV_TRACE", "1")
    _enable_trace(monkeypatch, tmp_path)
    _opt_out(42)
    assert lumen_devtrace.record_passive(42, "hidden") is False
    assert lumen_devtrace.record_answer(42, user_text="hidden", reply="hidden") is False
    assert not (tmp_path / "trace.jsonl").exists()


def test_devtrace_keeps_collecting_other_chats_when_one_opted_out(monkeypatch, tmp_path):
    monkeypatch.setenv("DEV_TRACE", "1")
    _enable_trace(monkeypatch, tmp_path)
    _opt_out(42)
    assert lumen_devtrace.record_passive(42, "hidden") is False
    assert lumen_devtrace.record_passive(43, "visible") is True
    entries = lumen_devtrace.read_tail(10)
    assert [entry.get("chat_id") for entry in entries] == [None]
    assert entries[0]["chat_hash"] and entries[0]["text"] == "visible"


def test_devtrace_fails_closed_when_consent_store_unavailable(monkeypatch, tmp_path):
    monkeypatch.setenv("DEV_TRACE", "1")
    _enable_trace(monkeypatch, tmp_path)
    lumen_chat_state._quota_load_failed = True
    assert lumen_devtrace.record_answer(44, user_text="hi", reply="hello") is False
    assert not (tmp_path / "trace.jsonl").exists()


def test_devtrace_respects_opt_out_while_snapshot_unloaded(monkeypatch, tmp_path):
    # Consent no longer lives in the chat snapshot: an unloaded chat still honours its opt-out.
    monkeypatch.setenv("DEV_TRACE", "1")
    _enable_trace(monkeypatch, tmp_path)
    cid = 45
    _opt_out(cid)
    lumen_chat_state._chat_snapshot_unloaded.add(cid)
    try:
        assert lumen_chat_state.get_state(cid)
        assert lumen_devtrace.record_answer(cid, user_text="hidden", reply="hidden") is False
        assert not (tmp_path / "trace.jsonl").exists()
    finally:
        lumen_chat_state.chat_state.pop(cid, None)
        lumen_chat_state._chat_snapshot_unloaded.discard(cid)


def test_devtrace_opted_out_chat_stays_out_of_the_message_core(monkeypatch, tmp_path):
    # End-to-end guard: the real passive-background path must not write an opted-out chat.
    from aiogram.enums import ChatType
    monkeypatch.setenv("DEV_TRACE", "1")
    _enable_trace(monkeypatch, tmp_path)
    cid = 777003
    _opt_out(cid)
    monkeypatch.setattr(lumen_message_core, "_should_only_record_passively", lambda *a, **k: True)
    monkeypatch.setattr(lumen_rich, "is_guest_message", lambda m: False)
    msg = SimpleNamespace(
        text="фон для проверки", caption=None,
        chat=SimpleNamespace(id=cid, type=ChatType.GROUP),
        from_user=SimpleNamespace(id=456), reply_to_message=None,
    )
    asyncio.run(lumen_message_core._handle_message_core(msg))
    assert lumen_devtrace.read_tail(10) == []


def test_set_collection_enabled_persists_immediately(monkeypatch):
    calls = _fake_quota_save(monkeypatch)
    assert asyncio.run(lumen_chat_state._set_collection_enabled(50, False)) is True
    assert calls
    assert str(50) in lumen_chat_state._trace_optout_map()
    assert asyncio.run(lumen_chat_state._set_collection_enabled(50, True)) is True
    assert str(50) not in lumen_chat_state._trace_optout_map()
    assert lumen_chat_state._trace_clean_after(50) is not None


def test_set_collection_enabled_keeps_in_memory_choice_when_save_fails(monkeypatch):
    # The user's intent still stops trace writes in this process; the UI reports the save failure.
    _fake_quota_save(monkeypatch, False)
    assert asyncio.run(lumen_chat_state._set_collection_enabled(51, False)) is False
    assert str(51) in lumen_chat_state._trace_optout_map()
    assert lumen_chat_state._consent_save_pending_for(51) is True


def test_set_collection_enabled_retries_explicit_save_after_failure(monkeypatch):
    calls = _fake_quota_save(monkeypatch, [False, True])
    assert asyncio.run(lumen_chat_state._set_collection_enabled(52, False, force=False)) is False
    assert lumen_chat_state._consent_save_pending_for(52) is True
    assert asyncio.run(lumen_chat_state._set_collection_enabled(52, False, force=True)) is True
    assert lumen_chat_state._consent_save_pending_for(52) is False
    assert len(calls) == 2


def test_quota_snapshot_is_serialized_on_the_caller_thread(monkeypatch):
    import json
    import threading
    seen = {}
    real_dumps = json.dumps

    def fake_dumps(obj, **kwargs):
        seen["thread"] = threading.current_thread()
        return real_dumps(obj, **kwargs)

    monkeypatch.setattr(lumen_chat_state.json, "dumps", fake_dumps)
    monkeypatch.setattr(
        lumen_chat_state, "_save_quota_payload",
        lambda payload, *, generation=None: True,
    )
    assert asyncio.run(lumen_chat_state._save_quota_snapshot_now()) is True
    assert seen["thread"] is threading.main_thread()


def test_migrate_chat_consent_copies_both_maps(monkeypatch):
    calls = _fake_quota_save(monkeypatch)
    _opt_out(-100111)
    lumen_chat_state._trace_clean_after_map(create=True)[str(-100111)] = 1.5
    assert asyncio.run(lumen_chat_state._migrate_chat_consent(-100111, -100222)) is True
    assert calls
    assert str(-100111) in lumen_chat_state._trace_optout_map()
    assert str(-100222) in lumen_chat_state._trace_optout_map()
    assert lumen_chat_state._trace_clean_after(-100222) == 1.5


def test_migration_during_quota_outage_is_queued_and_drained(monkeypatch):
    import lumen.chat_state as lcs
    path = lcs._PENDING_MIGRATIONS_FILE
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    old_id, new_id = -100555, -100666
    monkeypatch.setattr(lcs, "_quota_load_failed", True)
    assert asyncio.run(lcs._migrate_chat_consent(old_id, new_id)) is False
    assert path.exists()
    monkeypatch.setattr(lcs, "_quota_load_failed", False)
    lcs._trace_optout_map(create=True)[str(old_id)] = 1.0
    assert lcs._drain_consent_migrations() is True
    assert str(new_id) in lcs._trace_optout_map()
    assert not path.exists()


def test_failed_consent_migration_keeps_the_journal(monkeypatch):
    import json
    import lumen.chat_state as lcs

    path = lcs._PENDING_MIGRATIONS_FILE
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    old_id, new_id = -100777, -100888
    path.write_text(json.dumps({"old": old_id, "new": new_id}) + "\n", encoding="utf-8")

    def boom(_old, _new):
        raise RuntimeError("consent store unavailable")

    monkeypatch.setattr(lcs, "_copy_consent", boom)
    assert lcs._drain_consent_migrations() is False
    assert path.exists()
    assert str(old_id) in path.read_text(encoding="utf-8")
    path.unlink()


def test_consent_journal_rewrite_is_atomic_and_reports_malformed(monkeypatch, caplog):
    # The retain-rewrite must not truncate in place (a crash mid-write would
    # lose the privacy lines): tmp + replace, and no tmp left behind. A
    # malformed line is dropped with a counted warning, never the raw line.
    import json
    import logging
    import lumen.chat_state as lcs

    path = lcs._PENDING_MIGRATIONS_FILE
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    old_id, new_id = -100779, -100881
    good = json.dumps({"old": old_id, "new": new_id})
    path.write_text(good + "\nnot-json\n", encoding="utf-8")

    def boom(_old, _new):
        raise RuntimeError("consent store unavailable")

    monkeypatch.setattr(lcs, "_copy_consent", boom)
    try:
        with caplog.at_level(logging.WARNING, logger="bot"):
            assert lcs._drain_consent_migrations() is False
        assert path.read_text(encoding="utf-8") == good + "\n"
        assert "Dropped 1 malformed" in caplog.text
        assert "not-json" not in caplog.text
        leftovers = [p.name for p in path.parent.glob(f"{path.name}.tmp*")]
        assert leftovers == []
    finally:
        path.unlink(missing_ok=True)


def test_message_core_migrates_group_consent(monkeypatch):
    calls = _fake_quota_save(monkeypatch)
    _opt_out(-100111)
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=-100111, type="group"),
        migrate_to_chat_id=-100222,
        text=None, caption=None,
        from_user=SimpleNamespace(id=456), reply_to_message=None,
    )
    asyncio.run(lumen_message_core._handle_message_core(msg))
    assert calls
    assert str(-100222) in lumen_chat_state._trace_optout_map()


def test_bot_migrates_consent_before_ban_and_busy_lock(monkeypatch):
    from lumen.app_context import APP
    calls = _fake_quota_save(monkeypatch)
    _opt_out(-100333)
    new_id = -100444
    ban_checks = []
    monkeypatch.setattr(
        lumen_chat_state, "_is_banned",
        lambda user_id: ban_checks.append(user_id) or True,
    )
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=new_id, type="supergroup"),
        migrate_from_chat_id=-100333,
        from_user=SimpleNamespace(id=999),
        text=None, caption=None, reply_to_message=None,
    )
    lock = APP.chat_locks.setdefault(new_id, asyncio.Lock())
    asyncio.run(lock.acquire())
    try:
        asyncio.run(bot._handle_message(msg))
    finally:
        lock.release()
        APP.chat_locks.pop(new_id, None)
    assert calls
    assert ban_checks == []  # the ban gate never saw the service message
    assert str(new_id) in lumen_chat_state._trace_optout_map()


def test_trace_ctx_tail_drops_background_from_opt_out_period():
    cid = 60
    lumen_chat_state._trace_clean_after_map(create=True)[str(cid)] = 100.0
    state = {"history": [
        {"role": "user", "content": "old background", "addressed": False, "ts": 50.0},
        {"role": "user", "content": "new background", "addressed": False, "ts": 200.0},
        {"role": "user", "content": "addressed message", "addressed": True, "ts": 200.0},
    ]}
    lines = lumen_message_core._trace_ctx_tail(cid, state)
    assert any("new background" in line for line in lines)
    assert not any("old background" in line for line in lines)
    assert not any("addressed message" in line for line in lines)


def test_trace_redact_payload_turns_on_only_for_continuation_after_opt_out():
    cid = 62
    assert lumen_message_core._trace_redact_payload(cid, True) is False
    lumen_chat_state._trace_clean_after_map(create=True)[str(cid)] = 100.0
    assert lumen_message_core._trace_redact_payload(cid, True) is True
    assert lumen_message_core._trace_redact_payload(cid, False) is False


def test_trace_user_text_does_not_replay_old_continuation_after_opt_out():
    cid = 61
    assert lumen_message_core._trace_user_text(cid, "продолжи", "старый вопрос", True) == "старый вопрос"
    lumen_chat_state._trace_clean_after_map(create=True)[str(cid)] = 100.0
    assert lumen_message_core._trace_user_text(cid, "продолжи", "старый вопрос", True) == "продолжи"


def test_devtrace_answer_clips_and_redacts_secret(monkeypatch, tmp_path):
    # Protects parsing of model nonsense (the full route and answer in the file) and
    # the absence of secrets in it: the regression is a raw token in the trace file.
    _enable_trace(monkeypatch, tmp_path)
    monkeypatch.setattr(lumen_config, "BOT_TOKEN", "devtrace-secret-abc")
    ok = lumen_devtrace.record_answer(
        5, user_text="devtrace-secret-abc " + "x" * 2500, route=[("groq", "m1")],
        provider="groq", model="m1", latency_ms=12, reply="y" * 5000,
    )
    assert ok is True
    raw = (tmp_path / "trace.jsonl").read_text(encoding="utf-8")
    assert "devtrace-secret-abc" not in raw
    assert "<REDACTED>" in raw
    entries = lumen_devtrace.read_tail(10)
    assert len(entries) == 1 and entries[0]["kind"] == "answer"
    assert len(entries[0]["user"]) == 2000
    assert len(entries[0]["reply"]) == 4000
    assert entries[0]["route"] == ["groq:m1"]


def test_devtrace_file_is_owner_only_on_posix_after_rotation(monkeypatch, tmp_path):
    import os
    import stat
    if os.name != "posix":
        pytest.skip("POSIX permissions are not meaningful on Windows")
    monkeypatch.setenv("DEV_TRACE_MAX_BYTES", "1024")
    _enable_trace(monkeypatch, tmp_path)
    assert lumen_devtrace.record_passive(1, "x" * 1500) is True
    assert lumen_devtrace.record_passive(1, "y" * 1500) is True
    for name in ("trace.jsonl", "trace.jsonl.1"):
        path = tmp_path / name
        assert path.exists(), name
        mode = stat.S_IMODE(os.stat(path).st_mode)
        assert mode & 0o077 == 0, (name, oct(mode))


def test_devtrace_write_errors_are_throttled(monkeypatch, tmp_path, caplog):
    # An always-on trace on a full/read-only disk must not log a full traceback per message.
    monkeypatch.setattr(lumen_devtrace, "trace_path", lambda: tmp_path)
    monkeypatch.setattr(lumen_devtrace, "_last_write_error_log_ts", 0.0)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lumen_devtrace.record_passive(1, "x") is False
        assert lumen_devtrace.record_passive(1, "y") is False
    messages = [r for r in caplog.records if "Failed to append trace entry" in r.getMessage()]
    assert len(messages) == 1


def test_devtrace_read_tail_returns_last_n_and_skips_broken(monkeypatch, tmp_path):
    # Tail for /devtrace: the last N, skipping malformed lines instead of 500.
    _enable_trace(monkeypatch, tmp_path)
    for i in range(5):
        assert lumen_devtrace.record_passive(7, f"msg {i}") is True
    with open(tmp_path / "trace.jsonl", "a", encoding="utf-8") as f:
        f.write("{broken\n")
    last = lumen_devtrace.read_tail(2)
    assert [e["text"] for e in last] == ["msg 3", "msg 4"]


def test_devtrace_endpoint_rejects_missing_or_wrong_key(monkeypatch):
    original = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    try:
        result = asyncio.run(lumen_admin.devtrace(_FakeAdminRequest(headers={"Authorization": "Bearer wrong"})))
        assert result.status_code == 401
        # A missing header is also a 401, not just an incorrect one (review 17.11.2026).
        missing = asyncio.run(lumen_admin.devtrace(_FakeAdminRequest(headers={})))
        assert missing.status_code == 401
    finally:
        lumen_config.ADMIN_PANEL_KEY = original


def test_devtrace_endpoint_returns_entries(monkeypatch, tmp_path):
    # Guard: a valid key returns the recorded trace, not an empty list.
    _enable_trace(monkeypatch, tmp_path)
    original = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    try:
        assert lumen_devtrace.record_failure(9, user_text="q", error="boom") is True
        result = asyncio.run(lumen_admin.devtrace(_FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))
        assert result["count"] == 1
        assert result["entries"][0]["kind"] == "failure"
        assert result["enabled"] is True
    finally:
        lumen_config.ADMIN_PANEL_KEY = original


def test_devtrace_passive_hook_writes_background(monkeypatch, tmp_path):
    # Group background appears in the trace; otherwise there is nothing to analyze context effects against.
    from aiogram.enums import ChatType
    _enable_trace(monkeypatch, tmp_path)
    monkeypatch.setattr(lumen_message_core, "_should_only_record_passively", lambda *a, **k: True)
    monkeypatch.setattr(lumen_rich, "is_guest_message", lambda m: False)
    monkeypatch.setattr(bot, "message_mentions_bot", lambda m: False)
    msg = SimpleNamespace(
        text="фоновый текст", caption=None,
        chat=SimpleNamespace(id=777002, type=ChatType.GROUP),
        from_user=SimpleNamespace(id=456), reply_to_message=None,
    )
    asyncio.run(lumen_message_core._handle_message_core(msg))
    entries = lumen_devtrace.read_tail(10)
    assert entries and entries[-1]["kind"] == "passive"
    assert "фоновый" in entries[-1]["text"]
    lumen_chat_state.chat_state.pop(777002, None)


def test_record_blocked_writes_reason_and_length_without_prompt_text(monkeypatch, tmp_path):
    # A blocked turn records why and how long the prompt was: the text itself must
    # never reach the trace (audit 08.12.2026).
    _enable_trace(monkeypatch, tmp_path)
    assert lumen_devtrace.record_blocked(46, reason="injection-probe", prompt_len=1234) is True
    entry = lumen_devtrace.read_tail(10)[-1]
    assert entry["kind"] == "blocked"
    assert "chat_id" not in entry
    assert entry["chat_hash"] and entry["chat_hash"] != "46"
    assert entry["reason"] == "injection-probe"
    assert entry["prompt_len"] == 1234
    assert "text" not in entry

def test_inbound_event_hashes_ids_and_scrubs_handles(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    assert lumen_devtrace.record_inbound(
        12345, 67890, "привет @real_username, пиши на a@b.com", message_id=9,
        is_group=False, command=False,
    ) is True
    entry = lumen_devtrace.read_tail(1)[0]
    assert entry["kind"] == "inbound"
    assert entry["v"] == 2
    assert entry["event_id"]
    assert entry["chat_hash"] and entry["chat_hash"] != "12345"
    assert entry["user_hash"] and entry["user_hash"] != "67890"
    assert entry["message_id"] == 9
    assert "@real_username" not in entry["text"]
    assert "a@b.com" not in entry["text"]


def test_answer_event_links_to_the_inbound_message(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    lumen_devtrace.record_answer(
        1, user_text="q", reply="a", provider="munito", model="m",
        user_id=2, message_id=3, is_group=False,
        flags={"search_diagnostics": {"web": 2}},
    )
    entry = lumen_devtrace.read_tail(1)[0]
    assert entry["kind"] == "answer"
    assert entry["message_id"] == 3
    assert entry["chat_hash"] and entry["user_hash"]
    assert entry["flags"]["search_diagnostics"] == {"web": 2}


def test_read_since_returns_only_newer_events(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    lumen_devtrace.record_inbound(1, 2, "first", message_id=1)
    first_ts = lumen_devtrace.read_tail(1)[0]["ts"]
    lumen_devtrace.record_inbound(1, 2, "second", message_id=2)
    newer = lumen_devtrace.read_since(first_ts, 10)
    assert [e["text"] for e in newer] == ["second"]


def test_read_since_cap_keeps_oldest_despite_file_order(monkeypatch, tmp_path):
    # Characterization for the bounded-retention rewrite: the result must stay
    # "smallest cap by (ts, collection order)" even when timestamps arrive
    # shuffled across the backup and current files, ties included.
    _enable_trace(monkeypatch, tmp_path)
    path = tmp_path / "trace.jsonl"

    def _line(label, minute):
        import datetime as _dt

        base = _past_dt(0).replace(second=0, microsecond=0)
        stamp = (base + _dt.timedelta(minutes=minute)).isoformat()
        return (
            '{"v":2,"kind":"inbound",'
            f'"ts":"{stamp}","text":"{label}"}}\n'
        )

    backup = [
        ("b1", 30), ("b2", 8), ("b3", 44), ("b4", 12),
        ("b5", 5), ("b6", 51), ("b7", 26), ("b8", 19),
    ]
    current = [
        ("c1", 5), ("c2", 37), ("c3", 2), ("c4", 48), ("c5", 15),
        ("c6", 59), ("c7", 22), ("c8", 33), ("c9", 41), ("c10", 9),
        ("c11", 55), ("c12", 28),
    ]
    (tmp_path / "trace.jsonl.1").write_text(
        "".join(_line(label, minute) for label, minute in backup), encoding="utf-8")
    path.write_text(
        "".join(_line(label, minute) for label, minute in current), encoding="utf-8")
    exported = lumen_devtrace.read_since("", 5)
    # Refined holdback: a full page holds back its trailing group (here the
    # minute-9 singleton c10) even though the peek record proves it
    # complete, so a full page can never wedge the backup workflow; the
    # held record returns whole on the next call.
    assert [e["text"] for e in exported] == ["c3", "b5", "c1", "b2"]


def test_read_since_skips_ts_that_cannot_cursor(monkeypatch, tmp_path):
    # The backup workflow stores the last exported ts as its cursor. A record
    # whose ts is not a usable ISO string (bool/int/list/dict/missing/empty/
    # non-ISO string) must be skipped: exporting it would poison the cursor
    # (e.g. "true" sorts after every ISO ts) and silently stall the archive.
    _enable_trace(monkeypatch, tmp_path)
    path = tmp_path / "trace.jsonl"
    normal_ts = _past_ts(0)
    fresh_ts = _past_ts(3600)
    path.write_text(
        '{"v":2,"kind":"inbound","ts":true,"text":"bool"}\n'
        '{"v":2,"kind":"inbound","ts":999999,"text":"int"}\n'
        '{"v":2,"kind":"inbound","ts":["2026-01-02"],"text":"list"}\n'
        '{"v":2,"kind":"inbound","ts":{"y":2026},"text":"dict"}\n'
        '{"v":2,"kind":"inbound","text":"missing"}\n'
        '{"v":2,"kind":"inbound","ts":"","text":"empty"}\n'
        '{"v":2,"kind":"inbound","ts":"true","text":"word"}\n'
        '{"v":2,"kind":"inbound","ts":"%s","text":"normal"}\n' % normal_ts,
        encoding="utf-8")
    exported = lumen_devtrace.read_since("", 10)
    assert [e["text"] for e in exported] == ["normal"]
    # The exported last ts is a safe cursor for the next batch.
    cursor = exported[-1]["ts"]
    path.write_text(
        '{"v":2,"kind":"inbound","ts":"%s","text":"fresh"}\n' % fresh_ts,
        encoding="utf-8")
    assert [e["text"] for e in lumen_devtrace.read_since(cursor, 10)] == ["fresh"]


def test_devtrace_readers_skip_bad_utf8_line(monkeypatch, tmp_path):
    # A torn write can leave invalid UTF-8 bytes mid-file; one such line must
    # not abort the whole export/tail (strict decoding raised during iteration,
    # outside the per-line JSON guard).
    _enable_trace(monkeypatch, tmp_path)
    good = ('{"v":2,"kind":"inbound","ts":"%s","text":"good"}\n' % _past_ts(0)).encode()
    in_string = (b'{"v":2,"kind":"inbound","ts":"' + _past_ts(1).encode()
                 + b'","text":"ba\xffd"}\n')
    (tmp_path / "trace.jsonl").write_bytes(
        good + b"\xff\xfe broken\n" + in_string + good.replace(b"good", b"good2"))
    assert [e["text"] for e in lumen_devtrace.read_since("", 10)] == ["good", "good2"]
    assert [e["text"] for e in lumen_devtrace.read_tail(10)] == ["good", "good2"]


def test_read_since_tolerates_infinity_and_junk_params(monkeypatch, tmp_path):
    # int(float("inf")) raises OverflowError, not ValueError: a v=Infinity
    # line (Python's json accepts the token) or an infinite limit must fall
    # back like any other junk, not abort the export.
    _enable_trace(monkeypatch, tmp_path)
    (tmp_path / "trace.jsonl").write_text(
        '{"v":Infinity,"kind":"inbound","ts":"2026-01-02T00:00:00+00:00","text":"infv"}\n'
        '{"v":2,"kind":"inbound","ts":"%s","text":"good"}\n' % _past_ts(0),
        encoding="utf-8")
    assert [e["text"] for e in lumen_devtrace.read_since("", float("inf"))] == ["good"]
    assert [e["text"] for e in lumen_devtrace.read_since(123, 10)] == ["good"]
    # The non-finite record itself is unusable, so the tail skips it too.
    assert [e["text"] for e in lumen_devtrace.read_tail(float("inf"))] == ["good"]


def test_devtrace_readers_skip_deeply_nested_line(monkeypatch, tmp_path):
    # json.loads raises RecursionError (not ValueError) on pathological
    # nesting; the per-line guard must skip such a line in both readers
    # instead of aborting the whole export/tail.
    _enable_trace(monkeypatch, tmp_path)
    good = ('{"v":2,"kind":"inbound","ts":"%s","text":"good"}\n' % _past_ts(0)).encode()
    (tmp_path / "trace.jsonl").write_bytes(
        good + b"[" * 5000 + b"\n" + good.replace(b"good", b"good2"))
    assert [e["text"] for e in lumen_devtrace.read_since("", 10)] == ["good", "good2"]
    assert [e["text"] for e in lumen_devtrace.read_tail(10)] == ["good", "good2"]


def test_read_since_gate_is_canonical_and_not_future(monkeypatch, tmp_path):
    # Lexicographic cursor ordering is only safe for the writer's canonical
    # UTC form not ahead of the reader clock. Every other parseable ISO shape
    # (basic/week/date-only/Z/naive/offset/lowercase) and future stamps are
    # skipped, while both writer forms (with/without fractional seconds) pass.
    _enable_trace(monkeypatch, tmp_path)
    import datetime as _dt

    future = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=1)).isoformat()
    lines = {
        "future": future,
        "basic": "20260102T000000+00:00",
        "week": "2026-W01-5T00:00:00+00:00",
        "dateonly": "2026-01-02",
        "zulu": "2026-01-02T00:00:00Z",
        "space": "2026-01-02 00:00:00+00:00",
        "naive": "2026-01-02T00:00:00",
        "offset": "2026-01-02T05:30:00+05:30",
        "lower-t": "2026-01-02t00:00:00+00:00",
    }
    body = "".join(
        '{"v":2,"kind":"inbound","ts":%s,"text":"%s"}\n' % (
            __import__("json").dumps(ts), label)
        for label, ts in lines.items())
    _base = _past_dt(0)
    body += (
        '{"v":2,"kind":"inbound","ts":"%s","text":"plain"}\n'
        '{"v":2,"kind":"inbound","ts":"%s","text":"frac"}\n'
        % (_base.replace(microsecond=0).isoformat(),
           _base.replace(microsecond=123456).isoformat()))
    lines["frac1"] = _past_dt(0).strftime("%Y-%m-%dT%H:%M:%S") + ".1+00:00"
    body += "".join(
        '{"v":2,"kind":"inbound","ts":%s,"text":"frac1"}\n'
        % __import__("json").dumps(lines["frac1"]))
    (tmp_path / "trace.jsonl").write_text(body, encoding="utf-8")
    exported = lumen_devtrace.read_since("", 50)
    assert [e["text"] for e in exported] == ["plain", "frac"]


def test_writer_ts_is_monotonic_under_clock_step_back(monkeypatch, tmp_path):
    # The writer must never emit a ts <= the previous record's ts, even when
    # the wall clock steps back: the backup cursor is the last exported ts.
    _enable_trace(monkeypatch, tmp_path)
    import datetime as _dt

    path = tmp_path / "trace.jsonl"
    path.write_text(
        '{"v":2,"kind":"inbound","ts":"2026-01-02T00:00:00+00:00","text":"manual"}\n',
        encoding="utf-8")
    fixed_now = _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc)

    class _FakeNow(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(lumen_devtrace, "datetime", _FakeNow)
    assert lumen_devtrace.record_inbound(1, 2, "first") is True
    assert lumen_devtrace.record_inbound(1, 2, "second") is True
    entries = lumen_devtrace.read_tail(10)
    assert [e["text"] for e in entries][-2:] == ["first", "second"]
    assert entries[-2]["ts"] == "2026-01-02T00:00:00.000001+00:00"
    assert entries[-1]["ts"] == "2026-01-02T00:00:00.000002+00:00"


def test_devtrace_readers_skip_unusable_record_shapes(monkeypatch, tmp_path):
    # Records the endpoint cannot serialize (deep nesting beyond the
    # serializer limit, lone surrogates, non-finite floats) are skipped by
    # both readers instead of surfacing as a 500 at response time.
    _enable_trace(monkeypatch, tmp_path)
    import json as _json

    def _line(label, **extra):
        rec = {"v": 2, "kind": "inbound",
               "ts": _past_ts(0), "text": label}
        rec.update(extra)
        return _json.dumps(rec) + "\n"

    deep = "x"
    for _ in range(150):
        deep = [deep]
    deep60 = "y"
    for _ in range(60):
        deep60 = [deep60]
    body = (
        _line("good")
        + _line("deep", extra=deep)
        + _line("deep60", extra=deep60)
        + _json.dumps({"v": 2, "kind": "inbound",
                       "ts": _past_ts(0), "text": "\ud800"}) + "\n"
        + _line("nan", latency_ms=float("nan"))
        + _line("good2"))
    (tmp_path / "trace.jsonl").write_text(body, encoding="utf-8")
    assert [e["text"] for e in lumen_devtrace.read_since("", 10)] == ["good", "good2"]
    assert [e["text"] for e in lumen_devtrace.read_tail(10)] == ["good", "good2"]


def test_devtrace_readers_handle_cr_only_lines(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    (tmp_path / "trace.jsonl").write_bytes(
        ('{"v":2,"kind":"inbound","ts":"%s","text":"one"}\r'
         '{"v":2,"kind":"inbound","ts":"%s","text":"two"}\r'
         % (_past_ts(0), _past_ts(1))).encode())
    assert [e["text"] for e in lumen_devtrace.read_since("", 10)] == ["one", "two"]
    assert [e["text"] for e in lumen_devtrace.read_tail(10)] == ["one", "two"]


def test_export_scrubs_every_string_leaf(monkeypatch, tmp_path):
    # A foreign v2 line with handles/emails outside the classic text fields
    # (list text, bare ctx_tail string, extra fields) and a raw chat_id must
    # not ship them to the archive.
    _enable_trace(monkeypatch, tmp_path)
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s","chat_id":424242,'
        '"text":["hi @victim_handle1"],'
        '"ctx_tail":"bare @victim_handle1",'
        '"extra":{"mail":"a@b.com","nested":["x@y.zz"]}}\n' % _past_ts(0),
        encoding="utf-8")
    exported = lumen_devtrace.read_since("", 10)
    assert len(exported) == 1
    blob = __import__("json").dumps(exported[0])
    assert "@victim_handle1" not in blob
    assert "a@b.com" not in blob
    assert "x@y.zz" not in blob
    assert "chat_id" not in exported[0]


def test_reader_snapshot_survives_rotation(monkeypatch, tmp_path):
    # Open file descriptors follow inodes: rotating the files after the
    # snapshot was taken must not lose or duplicate the snapshot segment.
    _enable_trace(monkeypatch, tmp_path)
    current = tmp_path / "trace.jsonl"
    backup = tmp_path / "trace.jsonl.1"
    current.write_text(
        '{"v":2,"kind":"inbound","ts":"2026-01-03T00:00:00+00:00","text":"new"}\n',
        encoding="utf-8")
    backup.write_text(
        '{"v":2,"kind":"inbound","ts":"2026-01-02T00:00:00+00:00","text":"old"}\n',
        encoding="utf-8")
    files = lumen_devtrace._open_snapshot([backup, current])
    try:
        # Windows refuses to rename an open file; the Linux container (the
        # production runtime) renames freely, and CI runs there.
        import os as _os

        if _os.name == "posix":
            current.rename(tmp_path / "trace.jsonl.2")
            current.write_text(
                '{"v":2,"kind":"inbound","ts":"2026-01-04T00:00:00+00:00","text":"post"}\n',
                encoding="utf-8")
        texts = []
        for f, size in files:
            for line in lumen_devtrace._decoded_lines(f, size):
                try:
                    texts.append(__import__("json").loads(line)["text"])
                except Exception:
                    pass
        assert texts == ["old", "new"]
    finally:
        for f, _size in files:
            f.close()


def test_writer_scan_survives_separators_future_and_deep_tail(monkeypatch, tmp_path):
    # The restart scan must split the tail exactly like the readers (raw
    # U+2028 in writer text must not cut the record), must not raise on a
    # deeply nested tail line, and must not adopt a foreign future ts.
    _enable_trace(monkeypatch, tmp_path)
    import datetime as _dt
    import json as _json

    path = tmp_path / "trace.jsonl"
    deep = "[" * 5000
    path.write_text(
        '{"v":2,"kind":"inbound","ts":"2026-01-02T00:00:00+00:00","text":"first"}\n'
        + _json.dumps({"v": 2, "kind": "inbound",
                       "ts": "2026-01-02T00:00:01+00:00",
                       "text": "sep\u2028inside"}) + "\n"
        + deep + "\n",
        encoding="utf-8")
    fixed_now = _dt.datetime(2026, 1, 2, tzinfo=_dt.timezone.utc)

    class _FakeNow(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(lumen_devtrace, "datetime", _FakeNow)
    assert lumen_devtrace.record_inbound(1, 2, "after restart") is True
    entries = lumen_devtrace.read_tail(10)
    assert entries[-1]["text"] == "after restart"
    assert entries[-1]["ts"] == "2026-01-02T00:00:01.000001+00:00"


def test_writer_scan_finds_ts_behind_huge_last_line(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    import datetime as _dt

    path = tmp_path / "trace.jsonl"
    path.write_text(
        '{"v":2,"kind":"inbound","ts":"2026-01-02T00:00:01+00:00","text":"'
        + "x" * 70000 + '"}\n',
        encoding="utf-8")
    fixed_now = _dt.datetime(2026, 1, 2, tzinfo=_dt.timezone.utc)

    class _FakeNow(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(lumen_devtrace, "datetime", _FakeNow)
    assert lumen_devtrace.record_inbound(1, 2, "after huge") is True
    entries = lumen_devtrace.read_tail(10)
    assert entries[-1]["ts"] == "2026-01-02T00:00:01.000001+00:00"


def test_writer_scan_adopts_last_stamp_even_beyond_reader_now(monkeypatch, tmp_path):
    # Sole-writer provenance: the last canonical stamp in the file is the
    # previous writer stamp even when the wall clock stepped back by more
    # than any skew bound (a far-future stamp the export cursor already
    # passed must never be re-emitted below). The export gate defers such
    # stamps until the wall clock passes them; it does not lose them.
    other = tmp_path / "other.jsonl"
    monkeypatch.setenv("DEV_TRACE_PATH", str(other))
    other.write_text(
        '{"v":2,"kind":"inbound","ts":"2027-01-02T00:00:01+00:00","text":"future"}\n',
        encoding="utf-8")
    import datetime as _dt

    fixed_now = _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc)

    class _FakeNow(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(lumen_devtrace, "datetime", _FakeNow)
    assert lumen_devtrace.record_inbound(1, 2, "after future") is True
    assert lumen_devtrace.read_tail(1)[0]["ts"] == "2027-01-02T00:00:01.000001+00:00"


def test_devtrace_readers_isolate_bad_segment_in_cr_file(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    (tmp_path / "trace.jsonl").write_bytes(
        ('{"v":2,"kind":"inbound","ts":"%s","text":"one"}\r' % _past_ts(0)).encode()
        + b"\xff\xfe broken\r"
        + ('{"v":2,"kind":"inbound","ts":"%s","text":"two"}\r'
           % _past_ts(1)).encode())
    assert [e["text"] for e in lumen_devtrace.read_since("", 10)] == ["one", "two"]
    assert [e["text"] for e in lumen_devtrace.read_tail(10)] == ["one", "two"]


def test_export_drops_id_aliases_and_scrubs_top_level_keys(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s",'
        '"@victim_handle1":"x","chatId":424242,"user_id":313131,'
        '"extra":{"id":989898,"user":565656,"note":"ok"}}\n' % _past_ts(0),
        encoding="utf-8")
    exported = lumen_devtrace.read_since("", 10)
    assert len(exported) == 1
    blob = __import__("json").dumps(exported[0])
    assert "@victim_handle1" not in blob
    assert "424242" not in blob and "313131" not in blob
    assert "989898" not in blob and "565656" not in blob
    assert exported[0]["extra"] == {"note": "ok"}


def test_scrub_folds_confusable_handles(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    long_handle = "@" + "a" * 70
    assert lumen_devtrace.record_inbound(
        1, 2, "hi @vic\u200btim_handle1 \uff20victim_handle1 " + long_handle) is True
    text = lumen_devtrace.read_tail(1)[0]["text"]
    assert "tim_handle1" not in text
    assert "victim_handle1" not in text
    assert "aaaa" not in text


def _past_dt(seconds=0):
    import datetime as _dt

    return (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=2)
            + _dt.timedelta(seconds=seconds))


def _past_ts(seconds=0):
    return _past_dt(seconds).isoformat()


def test_scrub_redacts_zero_width_split_secret(monkeypatch, tmp_path):
    # Normalizing zero-width chars must happen before secret replacement:
    # a secret split by U+200B is glued back together by the translate, so
    # replacing first would ship the clean secret (writer file included).
    _enable_trace(monkeypatch, tmp_path)
    monkeypatch.setattr(lumen_devtrace, "_current_secrets",
                        lambda: ("TopSecretValue12345",))
    assert lumen_devtrace.record_inbound(
        1, 2, "leak TopSecret\u200bValue12345 end") is True
    raw = (tmp_path / "trace.jsonl").read_text(encoding="utf-8")
    assert "TopSecretValue12345" not in raw
    assert "TopSecret\u200bValue12345" not in raw


def test_export_ts_collision_cannot_poison_cursor(monkeypatch, tmp_path):
    # A duplicate key that becomes "ts" only after scrubbing must neither
    # overwrite the validated ts nor enter the export at all.
    _enable_trace(monkeypatch, tmp_path)
    path = tmp_path / "trace.jsonl"
    legit = _past_ts(0)
    later = _past_dt(90000).isoformat()
    normal_ts = _past_ts(1)
    path.write_text(
        '{"v":2,"t\\u200bs":"%s","ts":"%s","text":"poisonfirst"}\n'
        '{"v":2,"ts":"%s","t\\u200bs":"%s","text":"legitfirst"}\n'
        '{"v":2,"kind":"inbound","ts":"%s","text":"normal"}\n'
        % (later, legit, legit, later, normal_ts),
        encoding="utf-8")
    exported = lumen_devtrace.read_since("", 10)
    by_text = {e["text"]: e for e in exported}
    assert "poisonfirst" not in by_text
    assert by_text["legitfirst"]["ts"] == legit
    assert by_text["normal"]["ts"] == normal_ts


def test_append_terminates_unterminated_tail(monkeypatch, tmp_path):
    # A torn/unterminated last line must be terminated before the next
    # append, not fused with the new record.
    _enable_trace(monkeypatch, tmp_path)
    path = tmp_path / "trace.jsonl"
    path.write_text(
        '{"v":2,"kind":"inbound","ts":"%s","text":"manual"}' % _past_ts(0),
        encoding="utf-8")
    assert lumen_devtrace.record_inbound(1, 2, "next record") is True
    assert [e["text"] for e in lumen_devtrace.read_tail(10)] == ["manual", "next record"]


def test_writer_refuses_unusable_record(monkeypatch, tmp_path):
    # Writer/reader contract: a record the readers would skip (non-finite
    # or over-deep fields) is refused at write time instead of being
    # persisted and silently dropped on every read.
    _enable_trace(monkeypatch, tmp_path)
    assert lumen_devtrace.record_answer(
        1, user_text="x", flags={"n": float("nan")}) is False
    deep = "y"
    for _ in range(60):
        deep = [deep]
    assert lumen_devtrace.record_answer(
        1, user_text="x", flags={"deep": deep}) is False
    assert lumen_devtrace.record_answer(1, user_text="ok") is True
    assert [e["user"] for e in lumen_devtrace.read_tail(10)] == ["ok"]


def test_scrub_folds_wider_invisibles_and_fullwidth(monkeypatch, tmp_path):
    # The invisible set must match the repository-wide one (search snippets):
    # soft hyphen & friends split secrets/handles the same way U+200B does,
    # and fullwidth forms must fold before matching.
    _enable_trace(monkeypatch, tmp_path)
    monkeypatch.setattr(lumen_devtrace, "_current_secrets",
                        lambda: ("TopSecretValue12345",))
    assert lumen_devtrace.record_inbound(
        1, 2,
        "mail \uff41\uff20\uff42.com leak TopSecret\u00adValue12345 "
        "hi @vic\u00adtim_handle1") is True
    text = lumen_devtrace.read_tail(1)[0]["text"]
    assert "TopSecretValue12345" not in text
    assert "\u00ad" not in text
    assert "<email>" in text
    assert "tim_handle1" not in text


def test_writer_refuses_tuple_wrapped_unusable(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    assert lumen_devtrace.record_answer(
        1, user_text="x", flags={"n": (float("nan"),)}) is False
    deep = "y"
    for _ in range(60):
        deep = (deep,)
    assert lumen_devtrace.record_answer(
        1, user_text="x", flags={"deep": deep}) is False


def test_scan_adopts_stamp_at_datetime_ceiling_edge(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    import datetime as _dt

    path = tmp_path / "trace.jsonl"
    path.write_text(
        '{"v":2,"kind":"inbound","ts":"9999-12-31T23:59:59.999997+00:00","text":"a"}\n'
        '{"v":2,"kind":"inbound","ts":"9999-12-31T23:59:59.999998+00:00","text":"b"}\n',
        encoding="utf-8")
    fixed_now = _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc)

    class _FakeNow(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(lumen_devtrace, "datetime", _FakeNow)
    assert lumen_devtrace.record_inbound(1, 2, "edge") is True
    assert lumen_devtrace.read_tail(1)[0]["ts"] == "9999-12-31T23:59:59.999999+00:00"


def test_future_deferral_and_clock_anomaly_are_logged(monkeypatch, tmp_path, caplog):
    _enable_trace(monkeypatch, tmp_path)
    import datetime as _dt
    import logging as _logging

    monkeypatch.setattr(lumen_devtrace, "_defer_log_last_ts", 0.0)
    monkeypatch.setattr(lumen_devtrace, "_clock_anomaly_last_ts", 0.0)
    future = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=2)).isoformat()
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s","text":"past"}\n' % _past_ts(0)
        + '{"v":2,"kind":"inbound","ts":"%s","text":"future"}\n' % future,
        encoding="utf-8")
    with caplog.at_level(_logging.WARNING, logger="bot"):
        exported = lumen_devtrace.read_since("", 10)
    assert [e["text"] for e in exported] == ["past"]
    assert "deferred" in caplog.text
    caplog.clear()
    with caplog.at_level(_logging.WARNING, logger="bot"):
        assert lumen_devtrace.record_inbound(1, 2, "hi") is True
    assert "clock anomaly" in caplog.text


def test_export_drops_fullwidth_id_alias_keys(monkeypatch, tmp_path):
    # Alias detection must run on the scrubbed key too: fullwidth/circled
    # spellings normalize to chatid/id/user only after _scrub's translate.
    _enable_trace(monkeypatch, tmp_path)
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s",'
        '"\uff43\uff48\uff41\uff54\uff49\uff44":424242,'
        '"\uff49\uff44":989898,'
        '"extra":{"\uff55\uff53\uff45\uff52":313131,"note":"ok"}}\n' % _past_ts(0),
        encoding="utf-8")
    exported = lumen_devtrace.read_since("", 10)
    assert len(exported) == 1
    blob = __import__("json").dumps(exported[0])
    assert "424242" not in blob and "989898" not in blob and "313131" not in blob
    assert exported[0]["extra"] == {"note": "ok"}


def test_scrub_email_long_dotted_prefix_is_fast(monkeypatch, tmp_path):
    # The email regex backtracks quadratically on long dotted runs without
    # @; the scrub must short-circuit those instead of hanging the export.
    import time as _time

    dotted = "a." * 50000
    start = _time.monotonic()
    assert lumen_devtrace._scrub_pii(dotted) == dotted
    assert _time.monotonic() - start < 1.0
    assert "<email>" in lumen_devtrace._scrub_pii("a." * 1000 + "@b.com")


def test_scrub_redacts_secret_split_by_variation_selector(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    monkeypatch.setattr(lumen_devtrace, "_current_secrets",
                        lambda: ("TopSecretValue12345",))
    assert lumen_devtrace.record_inbound(
        1, 2, "leak TopSecret\ufe00Value12345 end") is True
    raw = (tmp_path / "trace.jsonl").read_text(encoding="utf-8")
    assert "TopSecretValue12345" not in raw
    assert "TopSecret\ufe00Value12345" not in raw


def test_writer_refuses_evil_dict_subclass(monkeypatch, tmp_path):
    # A dict subclass lying about keys()/values() must not smuggle
    # unusable content past the writer guard (exact JSON types only).
    _enable_trace(monkeypatch, tmp_path)

    class _EvilDict(dict):
        def keys(self):
            return []

        def values(self):
            return []

    assert lumen_devtrace.record_answer(
        1, user_text="x", flags={"x": _EvilDict(bad=float("nan"))}) is False
    assert lumen_devtrace.read_tail(10) == []


def test_scrub_email_adversarial_shapes_fold_linearly(monkeypatch, tmp_path):
    import time as _time

    evil_domain = "u@" + "b." * 20000 + "1"
    start = _time.monotonic()
    assert lumen_devtrace._scrub_pii(evil_domain) == evil_domain
    assert _time.monotonic() - start < 1.0
    assert "<email>" in lumen_devtrace._scrub_pii("a." * 1000 + "@b.com")
    assert lumen_devtrace._scrub_pii("x@victim_handle1") == "x@user"


def test_scrub_strips_controls_and_default_ignorables(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    monkeypatch.setattr(lumen_devtrace, "_current_secrets",
                        lambda: ("TopSecretValue12345",))
    assert lumen_devtrace.record_inbound(
        1, 2,
        "a TopSec\x01retValue12345 b TopSecret\u2028Value12345 "
        "c @vic\U000e0080tim_handle1 d") is True
    text = lumen_devtrace.read_tail(1)[0]["text"]
    assert "TopSecretValue12345" not in text
    assert "\x01" not in text and "\u2028" not in text
    assert "tim_handle1" not in text


def test_read_since_warns_when_cursor_ahead_of_wall_clock(monkeypatch, tmp_path, caplog):
    _enable_trace(monkeypatch, tmp_path)
    import datetime as _dt
    import logging as _logging

    monkeypatch.setattr(lumen_devtrace, "_cursor_ahead_last_ts", 0.0)
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s","text":"past"}\n' % _past_ts(0),
        encoding="utf-8")
    future_cursor = (_dt.datetime.now(_dt.timezone.utc)
                     + _dt.timedelta(hours=12)).isoformat()
    with caplog.at_level(_logging.WARNING, logger="bot"):
        assert lumen_devtrace.read_since(future_cursor, 10) == []
    assert "cursor" in caplog.text and "ahead" in caplog.text


def test_scrub_email_trailing_punctuation_still_folds(monkeypatch, tmp_path):
    # A sentence-final email must fold exactly like the pre-existing regex
    # did: the fold ends at the alpha TLD run, punctuation stays outside.
    assert lumen_devtrace._scrub_pii("mail a@b.com.") == "mail <email>."
    assert lumen_devtrace._scrub_pii("x a@b.co.uk.") == "x <email>."
    assert lumen_devtrace._scrub_pii("rep a@b.com-foo") == "rep <email>-foo"
    _enable_trace(monkeypatch, tmp_path)
    assert lumen_devtrace.record_inbound(1, 2, "пишите a@b.com.") is True
    text = lumen_devtrace.read_tail(1)[0]["text"]
    assert "a@b.com" not in text and "<email>" in text


def test_record_usable_rejects_huge_container_without_materializing(monkeypatch, tmp_path):
    # The step budget alone does not stop one giant container: extending the
    # stack with millions of children spikes memory before any pop happens.
    import tracemalloc as _tracemalloc

    _tracemalloc.start()
    try:
        result = lumen_devtrace._record_usable({"x": [0] * 2_000_000})
        _current, peak = _tracemalloc.get_traced_memory()
    finally:
        _tracemalloc.stop()
    assert result is False
    assert peak < 50_000_000


def test_writer_scan_budget_bounds_junk_tail_work(monkeypatch, tmp_path):
    # A junk-only tail must not make the first append after restart scan the
    # whole file under the lock: the expanding window is capped.
    _enable_trace(monkeypatch, tmp_path)
    import time as _time

    junk_line = "not json at all\n"
    (tmp_path / "trace.jsonl").write_text(junk_line * 1_000_000, encoding="utf-8")
    start = _time.monotonic()
    assert lumen_devtrace.record_inbound(1, 2, "first after junk") is True
    assert _time.monotonic() - start < 1.0


def test_scrub_redacts_normalized_secret_forms(monkeypatch, tmp_path):
    # A configured secret in a non-normalized spelling (fullwidth, or split
    # by an invisible) must redact both its raw and normalized forms: the
    # text is normalized before replacement, so the raw form alone misses.
    _enable_trace(monkeypatch, tmp_path)
    fullwidth = "ＴｏｐＳｅｃｒｅｔ１２３４５"
    monkeypatch.setattr(lumen_devtrace, "_current_secrets",
                        lambda: (fullwidth, "Top\u200bSecret67890"))
    assert lumen_devtrace.record_inbound(
        1, 2, "a " + fullwidth + " b TopSecret12345 c Top\u200bSecret67890 d") is True
    raw = (tmp_path / "trace.jsonl").read_text(encoding="utf-8")
    assert fullwidth not in raw
    assert "TopSecret12345" not in raw
    assert "TopSecret67890" not in raw


def test_writer_refuses_oversized_record(monkeypatch, tmp_path):
    # A record larger than the scan tail window could never be re-adopted
    # after a restart; the writer refuses it instead of persisting a record
    # its own restart scan cannot see.
    _enable_trace(monkeypatch, tmp_path)
    assert lumen_devtrace.record_answer(
        1, user_text="x", flags={"big": "y" * 200_000}) is False
    assert lumen_devtrace.record_answer(1, user_text="ok") is True


def test_read_since_warns_on_malformed_cursor(monkeypatch, tmp_path, caplog):
    _enable_trace(monkeypatch, tmp_path)
    import logging as _logging

    monkeypatch.setattr(lumen_devtrace, "_cursor_ahead_last_ts", 0.0)
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s","text":"past"}\n' % _past_ts(0),
        encoding="utf-8")
    with caplog.at_level(_logging.WARNING, logger="bot"):
        assert lumen_devtrace.read_since("garbage", 10) == []
    assert "cursor" in caplog.text and "malformed" in caplog.text


def test_reader_snapshot_limit_excludes_later_appends(monkeypatch, tmp_path):
    # A snapshot pass must not see records appended after the snapshot was
    # taken: a torn/flushed-later record followed by a newer one in the same
    # pass would let the export cursor leapfrog the torn record forever.
    _enable_trace(monkeypatch, tmp_path)
    path = tmp_path / "trace.jsonl"
    path.write_text(
        '{"v":2,"kind":"inbound","ts":"%s","text":"A"}\n' % _past_ts(0),
        encoding="utf-8")
    files = lumen_devtrace._open_snapshot([path])
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write('{"v":2,"kind":"inbound","ts":"%s","text":"B"}\n' % _past_ts(1))
            f.write('{"v":2,"kind":"inbound","ts":"%s","text":"C"}\n' % _past_ts(2))
        f, size = files[0]
        texts = [__import__("json").loads(line)["text"]
                 for line in lumen_devtrace._decoded_lines(f, size) if line]
        assert texts == ["A"]
    finally:
        for f, _size in files:
            f.close()


def test_oversized_refusal_does_not_rotate(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    monkeypatch.setenv("DEV_TRACE_MAX_BYTES", "1024")
    current = tmp_path / "trace.jsonl"
    current.write_text("x" * 2000 + "\n", encoding="utf-8")
    oldest = tmp_path / "trace.jsonl.3"
    oldest.write_text("OLDEST-UNIQUE\n", encoding="utf-8")
    before = current.read_bytes()
    assert lumen_devtrace.record_answer(
        1, user_text="x", flags={"big": "y" * 200_000}) is False
    assert oldest.read_text(encoding="utf-8") == "OLDEST-UNIQUE\n"
    assert current.read_bytes() == before


def test_writer_refuses_shared_ref_expansion(monkeypatch, tmp_path):
    # Shared references must count toward the string budget per occurrence:
    # usable must refuse before dumps materializes the expansion.
    _enable_trace(monkeypatch, tmp_path)
    import tracemalloc as _tracemalloc

    shared = "y" * 100_000
    _tracemalloc.start()
    try:
        result = lumen_devtrace.record_answer(
            1, user_text="x", flags={"refs": [shared] * 50})
        _current, peak = _tracemalloc.get_traced_memory()
    finally:
        _tracemalloc.stop()
    assert result is False
    assert peak < 2_000_000


def test_scrub_skips_short_normalized_secret_form(monkeypatch, tmp_path):
    # A configured secret that normalizes below the minimum secret length
    # (e.g. "a" + zero-width chars) must not redact every such character.
    _enable_trace(monkeypatch, tmp_path)
    monkeypatch.setattr(lumen_devtrace, "_current_secrets",
                        lambda: ("a\u200b\u200b\u200b",))
    assert lumen_devtrace.record_inbound(1, 2, "banana and apple") is True
    text = lumen_devtrace.read_tail(1)[0]["text"]
    assert text == "banana and apple"


def test_read_since_page_never_splits_a_tie_group(monkeypatch, tmp_path):
    # A full page must not end inside a same-ts group: the backup cursor is
    # the last exported ts, so the held-back remainder of the group would be
    # filtered out forever. The page drops the trailing group instead; the
    # next call (cursor = last kept ts) returns the whole group.
    _enable_trace(monkeypatch, tmp_path)
    path = tmp_path / "trace.jsonl"

    def _line(label, seconds):
        return '{"v":2,"kind":"inbound","ts":"%s","text":"%s"}\n' % (_past_ts(seconds), label)

    tie_ts = _past_ts(10)
    path.write_text(
        _line("d0", 0) + _line("d1", 1) + _line("d2", 2) + _line("d3", 3)
        + '{"v":2,"kind":"inbound","ts":"%s","text":"t0"}\n' % tie_ts
        + '{"v":2,"kind":"inbound","ts":"%s","text":"t1"}\n' % tie_ts
        + '{"v":2,"kind":"inbound","ts":"%s","text":"t2"}\n' % tie_ts
        + _line("later0", 20) + _line("later1", 21),
        encoding="utf-8")
    seen = []
    cursor = ""
    for _ in range(5):
        page = lumen_devtrace.read_since(cursor, 5)
        if not page:
            break
        seen.extend(e["text"] for e in page)
        cursor = page[-1]["ts"]
    assert seen == ["d0", "d1", "d2", "d3", "t0", "t1", "t2", "later0", "later1"]


def test_writer_refuses_shared_huge_int_expansion(monkeypatch, tmp_path):
    # Shared huge-int references must count toward the budget by digits, so
    # the refusal happens before dumps materializes the expansion.
    _enable_trace(monkeypatch, tmp_path)
    import tracemalloc as _tracemalloc

    huge = 10 ** 4000
    _tracemalloc.start()
    try:
        result = lumen_devtrace.record_answer(
            1, user_text="x", flags={"refs": [huge] * 5000})
        _current, peak = _tracemalloc.get_traced_memory()
    finally:
        _tracemalloc.stop()
    assert result is False
    assert peak < 2_000_000


def test_scrub_email_with_underscore_domain_still_folds(monkeypatch, tmp_path):
    # A local part ending in punctuation plus an underscore domain: the
    # email fold alone cannot match, but after the handle fold rewrites the
    # domain head the address becomes foldable and must not leak its local
    # part (the pre-existing regex pipeline folded this shape).
    assert lumen_devtrace._scrub_pii("user-@my_host.com") == "<email>"
    assert lumen_devtrace._scrub_pii("u.@abc_def.com") == "<email>"
    assert lumen_devtrace._scrub_pii("first.last-@mail_server.example.org") == "<email>"


def test_record_usable_bounds_comb_expansion(monkeypatch, tmp_path):
    # A comb/DAG structure must be refused by cumulative node accounting
    # before the traversal stack materializes its fanout.
    import tracemalloc as _tracemalloc

    node = ["y"]
    for _ in range(49):
        node = [node] * 20000
    _tracemalloc.start()
    try:
        result = lumen_devtrace._record_usable({"flags": node})
        _current, peak = _tracemalloc.get_traced_memory()
    finally:
        _tracemalloc.stop()
    assert result is False
    assert peak < 16_000_000


def test_read_since_drains_group_equal_to_page(monkeypatch, tmp_path):
    # A tie group exactly filling the page drains in one call when the peek
    # record proves the group is complete; it must not stall empty forever.
    _enable_trace(monkeypatch, tmp_path)
    tie_ts = _past_ts(0)
    later_ts = _past_ts(10)
    (tmp_path / "trace.jsonl").write_text(
        "".join('{"v":2,"kind":"inbound","ts":"%s","text":"g%d"}\n' % (tie_ts, i)
                for i in range(3))
        + '{"v":2,"kind":"inbound","ts":"%s","text":"later"}\n' % later_ts,
        encoding="utf-8")
    page = lumen_devtrace.read_since("", 3)
    assert [e["text"] for e in page] == ["g0", "g1", "g2"]
    assert [e["text"] for e in lumen_devtrace.read_since(tie_ts, 3)] == ["later"]


def test_read_since_cap1_tie_stalls_without_loss(monkeypatch, tmp_path):
    # At cap=1 a tie group cannot be split safely: the page holds back
    # (returns nothing) rather than exporting the first twin and losing
    # the rest behind the cursor. Writer stamps are unique, so this is
    # reachable only with foreign duplicate stamps or a manual limit=1.
    _enable_trace(monkeypatch, tmp_path)
    tie_ts = _past_ts(0)
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s","text":"t0"}\n' % tie_ts
        + '{"v":2,"kind":"inbound","ts":"%s","text":"t1"}\n' % tie_ts,
        encoding="utf-8")
    assert lumen_devtrace.read_since("", 1) == []


def test_export_drops_string_digit_chat_and_nested_user(monkeypatch, tmp_path):
    # A numeric chat id under a string value is still a raw id; the writer's
    # own top-level "user" text field is preserved, nested copies are not.
    _enable_trace(monkeypatch, tmp_path)
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s","chat":"424242","user":"313131",'
        '"extra":{"user":"565656","chat":"787878","note":"ok"}}\n' % _past_ts(0),
        encoding="utf-8")
    exported = lumen_devtrace.read_since("", 10)
    assert len(exported) == 1
    assert exported[0]["user"] == "313131"
    assert exported[0]["extra"] == {"note": "ok"}
    assert "chat" not in exported[0]


def test_export_drops_homoglyph_alias_keys(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s",'
        '"\u0441hat_id":424242,"ch\u0430tid":313131,"\u0456d":989898,'
        '"note":"ok"}\n' % _past_ts(0),
        encoding="utf-8")
    exported = lumen_devtrace.read_since("", 10)
    assert exported[0]["note"] == "ok"
    blob = __import__("json").dumps(exported[0])
    assert "424242" not in blob and "313131" not in blob and "989898" not in blob


def test_read_since_full_page_holds_back_trailing_singleton(monkeypatch, tmp_path):
    # A full page whose trailing group is smaller than the page holds that
    # group back even when the peek record proves it complete: returning
    # exactly cap records would trip the backup workflow's >=limit guard and
    # wedge a >cap distinct backlog forever. The held record drains whole
    # on the next call.
    _enable_trace(monkeypatch, tmp_path)
    path = tmp_path / "trace.jsonl"
    path.write_text(
        "".join('{"v":2,"kind":"inbound","ts":"%s","text":"r%d"}\n' % (_past_ts(i), i)
                for i in range(7)),
        encoding="utf-8")
    page = lumen_devtrace.read_since("", 5)
    assert [e["text"] for e in page] == ["r0", "r1", "r2", "r3"]
    rest = lumen_devtrace.read_since(page[-1]["ts"], 5)
    assert [e["text"] for e in rest] == ["r4", "r5", "r6"]


def test_export_drops_zero_width_split_digit_ids(monkeypatch, tmp_path):
    # The string-digit drop must run on the scrubbed value: an invisible
    # inside the digits is stripped by scrub and would otherwise glue the
    # raw id back together in the export.
    _enable_trace(monkeypatch, tmp_path)
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s","chat":"424\\u200b242",'
        '"extra":{"user":"313\\u200b131","note":"ok"}}\n' % _past_ts(0),
        encoding="utf-8")
    exported = lumen_devtrace.read_since("", 10)
    assert len(exported) == 1
    assert "chat" not in exported[0]
    assert exported[0]["extra"] == {"note": "ok"}


def test_export_drops_signed_digit_and_homoglyph_alias_keys(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s","chat":"-1001234567890",'
        '"extra":{"user":"+424242","chat":["313131"],"note":"ok"}}\n' % _past_ts(0),
        encoding="utf-8")
    exported = lumen_devtrace.read_since("", 10)
    assert len(exported) == 1
    assert "chat" not in exported[0]
    assert exported[0]["extra"] == {"note": "ok"}
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s",'
        '"cha\u0422id":424242,"\u0441hat_id":313131,"note":"ok"}\n' % _past_ts(0),
        encoding="utf-8")
    exported = lumen_devtrace.read_since("", 10)
    assert exported[0]["note"] == "ok"
    blob = __import__("json").dumps(exported[0])
    assert "424242" not in blob and "313131" not in blob


def test_read_since_ignores_cursor_more_than_a_day_ahead(monkeypatch, tmp_path, caplog):
    # A cursor more than a day ahead of the wall clock can only be a
    # corrected clock jump (possibly with a wiped trace): honoring it would
    # filter every current record out silently. Ignore it (duplicates in
    # the intact-file case are bounded and dedupeable) and say so loudly.
    _enable_trace(monkeypatch, tmp_path)
    import datetime as _dt
    import logging as _logging

    monkeypatch.setattr(lumen_devtrace, "_cursor_ahead_last_ts", 0.0)
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s","text":"past"}\n' % _past_ts(0),
        encoding="utf-8")
    day_ahead = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=2)).isoformat()
    hours_ahead = (_dt.datetime.now(_dt.timezone.utc)
                   + _dt.timedelta(hours=12)).isoformat()
    with caplog.at_level(_logging.WARNING, logger="bot"):
        assert lumen_devtrace.read_since(hours_ahead, 10) == []
    monkeypatch.setattr(lumen_devtrace, "_cursor_ahead_last_ts", 0.0)
    with caplog.at_level(_logging.WARNING, logger="bot"):
        exported = lumen_devtrace.read_since(day_ahead, 10)
    assert [e["text"] for e in exported] == ["past"]
    assert "ignoring" in caplog.text


def test_scrub_redacts_secret_split_by_combining_mark(monkeypatch, tmp_path):
    # A secret split by a combining mark that has no precomposed form must
    # still redact: the match runs on an Mn-stripped shadow of the text and
    # maps the span back, without stripping marks from legitimate text.
    _enable_trace(monkeypatch, tmp_path)
    monkeypatch.setattr(lumen_devtrace, "_current_secrets",
                        lambda: ("BDHJQTVX12345",))
    assert lumen_devtrace.record_inbound(
        1, 2, "x B\u0301DHJQTVX12345 y") is True
    text = lumen_devtrace.read_tail(1)[0]["text"]
    assert "BDHJQTVX12345" not in text
    assert "\u0301" not in text
    assert "<REDACTED>" in text
    # A composing mark (e + U+0301 -> precomposed in NFKC) splits the secret
    # just as surely and must redact too.
    monkeypatch.setattr(lumen_devtrace, "_current_secrets",
                        lambda: ("TopSecret12345",))
    assert lumen_devtrace.record_inbound(
        1, 2, "x TopSe\u0301cret12345 y") is True
    text = lumen_devtrace.read_tail(1)[0]["text"]
    assert "TopSecret12345" not in text
    assert "\u0301" not in text and "\u00e9" not in text
    assert "<REDACTED>" in text


def test_read_since_warns_when_holdback_empties_the_page(monkeypatch, tmp_path, caplog):
    _enable_trace(monkeypatch, tmp_path)
    import logging as _logging

    monkeypatch.setattr(lumen_devtrace, "_holdback_last_ts", 0.0)
    tie_ts = _past_ts(0)
    (tmp_path / "trace.jsonl").write_text(
        "".join('{"v":2,"kind":"inbound","ts":"%s","text":"g%d"}\n' % (tie_ts, i)
                for i in range(5)),
        encoding="utf-8")
    with caplog.at_level(_logging.WARNING, logger="bot"):
        assert lumen_devtrace.read_since("", 3) == []
    assert "held back" in caplog.text


def test_scrub_redacts_secret_split_by_composing_mark(monkeypatch, tmp_path):
    # A combining mark that NFKC composes into a precomposed letter must
    # still break the secret match apart: matching runs on an NFD shadow.
    _enable_trace(monkeypatch, tmp_path)
    monkeypatch.setattr(lumen_devtrace, "_current_secrets",
                        lambda: ("TopSecret12345",))
    assert lumen_devtrace.record_inbound(
        1, 2, "x TopSe\u0301cret12345 y") is True
    text = lumen_devtrace.read_tail(1)[0]["text"]
    assert "TopSecret12345" not in text
    assert "\u0301" not in text
    assert "<REDACTED>" in text


def test_scrub_marker_substring_secret_does_not_loop(monkeypatch, tmp_path):
    # A configured secret that is a substring of the <REDACTED> marker must
    # not make the Mn-insensitive pass re-find its own needle forever.
    _enable_trace(monkeypatch, tmp_path)
    monkeypatch.setattr(lumen_devtrace, "_current_secrets",
                        lambda: ("REDACTED",))
    assert lumen_devtrace.record_inbound(1, 2, "x REDACTED y") is True
    text = lumen_devtrace.read_tail(1)[0]["text"]
    assert text == "x <<REDACTED>> y"


def test_scrub_email_tld_with_composing_mark_folds(monkeypatch, tmp_path):
    # A combining mark inside the TLD composes under NFKC into a non-ASCII
    # letter; the domain scan must still recognize and fold the address
    # instead of leaking the local part.
    assert lumen_devtrace._scrub_pii("victimlocal@validdomain.co\u0301m") == "<email>"
    assert lumen_devtrace._scrub_pii("mail a@b.co\u0301m.") == "mail <email>."


def test_read_since_scrubs_only_the_returned_page(monkeypatch, tmp_path):
    # Scrubbing is the expensive part of export; records trimmed away by
    # retention/holdback must never reach _export_copy.
    _enable_trace(monkeypatch, tmp_path)
    path = tmp_path / "trace.jsonl"
    path.write_text(
        "".join('{"v":2,"kind":"inbound","ts":"%s","text":"r%d"}\n' % (_past_ts(i), i)
                for i in range(30)),
        encoding="utf-8")
    real_copy = lumen_devtrace._export_copy
    calls = []

    def counting_copy(item):
        calls.append(item.get("text"))
        return real_copy(item)

    monkeypatch.setattr(lumen_devtrace, "_export_copy", counting_copy)
    page = lumen_devtrace.read_since("", 5)
    assert [e["text"] for e in page] == ["r0", "r1", "r2", "r3"]
    assert calls == ["r0", "r1", "r2", "r3"]


def test_recorders_never_raise_on_evil_types(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)

    class _EvilBoolStr(str):
        def __bool__(self):
            raise RuntimeError("boom")

    assert lumen_devtrace.record_inbound(1, 2, _EvilBoolStr("x")) is False
    assert lumen_devtrace.record_answer(1, user_text=_EvilBoolStr("x")) is False


def test_read_since_collision_prefilter_drains_at_small_limit(monkeypatch, tmp_path):
    # A scrub-collision record must not consume a page slot: it is excluded
    # during collection, so the cursor chain drains normally at any limit.
    _enable_trace(monkeypatch, tmp_path)
    older = _past_ts(0)
    poison_ts = _past_ts(1)
    (tmp_path / "trace.jsonl").write_text(
        '{"v":2,"kind":"inbound","ts":"%s","text":"seq0"}\n' % older
        + '{"v":2,"t\\u200bs":"%s","ts":"%s","text":"poison"}\n' % (poison_ts, poison_ts)
        + '{"v":2,"kind":"inbound","ts":"%s","text":"seq2"}\n' % _past_ts(2)
        + '{"v":2,"kind":"inbound","ts":"%s","text":"seq3"}\n' % _past_ts(3),
        encoding="utf-8")
    seen = []
    cursor = ""
    for _ in range(6):
        page = lumen_devtrace.read_since(cursor, 2)
        if not page:
            break
        seen.extend(e["text"] for e in page)
        cursor = page[-1]["ts"]
    assert seen == ["seq0", "seq2", "seq3"]


def test_scrub_many_secrets_stays_fast_on_large_leaf(monkeypatch, tmp_path):
    # The Mn-insensitive pass must share one shadow across all secrets: a
    # large leaf with many secrets configured stays sub-second.
    _enable_trace(monkeypatch, tmp_path)
    import time as _time

    secrets = tuple(f"Secret{i:02d}Value12345" for i in range(12))
    monkeypatch.setattr(lumen_devtrace, "_current_secrets", lambda: secrets)
    text = ("x" * 100 + " ".join(
        "Top" + secret[:5] + "\u0301" + secret[5:] for secret in secrets)) * 20
    start = _time.monotonic()
    scrubbed = lumen_devtrace._scrub(text)
    assert _time.monotonic() - start < 1.0
    assert "Value12345" not in scrubbed


def test_export_skips_legacy_raw_lines_and_scrubs_v2_text(monkeypatch, tmp_path):
    _enable_trace(monkeypatch, tmp_path)
    with open(tmp_path / "trace.jsonl", "w", encoding="utf-8") as f:
        f.write('{"kind":"answer","chat_id":42,"user":"@legacy_handle","ts":"2026-12-06T10:00:00+00:00","v":1}\n')
    lumen_devtrace.record_inbound(43, 44, "hello @current_handle", message_id=1)
    exported = lumen_devtrace.read_since("", 10)
    assert len(exported) == 1
    assert exported[0]["v"] == 2
    assert "@current_handle" not in exported[0]["text"]
    assert "@legacy_handle" not in str(exported)


def test_trace_hash_uses_the_derived_secret(monkeypatch):
    from lumen import config as lumen_config
    monkeypatch.delenv("DEV_TRACE_SALT", raising=False)
    monkeypatch.setattr(lumen_config, "_ADMIN_SECRET_SEED", "first-seed")
    first = lumen_devtrace._hash_id(42)
    monkeypatch.setattr(lumen_config, "_ADMIN_SECRET_SEED", "second-seed")
    second = lumen_devtrace._hash_id(42)
    assert first and second and first != second

def test_evicted_optout_still_fails_closed_from_the_chat_snapshot():
    # The quota consent map is capped and keeps the newest decisions, so an older opt-out can
    # be evicted while its chat lives on. The chat's own snapshot still says "off": collection
    # must stay off rather than fall back to the default "on".
    cid = 53
    lumen_quotas.GLOBAL_QUOTA.setdefault(lumen_chat_state.TRACE_OPTOUT_KEY, {}).pop(str(cid), None)
    lumen_chat_state.chat_state[cid] = {"history": [], "trace_optout": 100.0}
    try:
        assert lumen_chat_state._collection_enabled(cid) is False
        # A later explicit "on" in the snapshot wins, exactly as a /settings change does.
        lumen_chat_state.chat_state[cid]["trace_clean_after"] = 200.0
        assert lumen_chat_state._collection_enabled(cid) is True
    finally:
        lumen_chat_state.chat_state.pop(cid, None)
