"""test_lumen_devtrace.py contains a JSONL trace of requests and responses for debugging."""
import asyncio
import logging
from types import SimpleNamespace

import pytest

import bot
from lumen import devtrace as lumen_devtrace
from tests.bot_test_helpers import _FakeAdminRequest
from lumen import config as lumen_config
from lumen import rich as lumen_rich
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
