"""test_lumen_devtrace.py contains a JSONL trace of requests and responses for debugging."""
import asyncio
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
    assert [entry["chat_id"] for entry in entries] == [43]
    assert entries[0]["text"] == "visible"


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
    calls = []
    monkeypatch.setattr(lumen_quotas, "save_global_quota", lambda: calls.append(True) or True)
    assert asyncio.run(lumen_chat_state._set_collection_enabled(50, False)) is True
    assert calls
    assert str(50) in lumen_chat_state._trace_optout_map()
    assert asyncio.run(lumen_chat_state._set_collection_enabled(50, True)) is True
    assert str(50) not in lumen_chat_state._trace_optout_map()
    assert lumen_chat_state._trace_clean_after(50) is not None


def test_set_collection_enabled_keeps_in_memory_choice_when_save_fails(monkeypatch):
    # The user's intent still stops trace writes in this process; the UI reports the save failure.
    monkeypatch.setattr(lumen_quotas, "save_global_quota", lambda: False)
    assert asyncio.run(lumen_chat_state._set_collection_enabled(51, False)) is False
    assert str(51) in lumen_chat_state._trace_optout_map()


def test_migrate_chat_consent_copies_both_maps(monkeypatch):
    calls = []
    monkeypatch.setattr(lumen_quotas, "save_global_quota", lambda: calls.append(True) or True)
    _opt_out(-100111)
    lumen_chat_state._trace_clean_after_map()[str(-100111)] = 1.5
    assert asyncio.run(lumen_chat_state._migrate_chat_consent(-100111, -100222)) is True
    assert calls
    assert str(-100111) not in lumen_chat_state._trace_optout_map()
    assert str(-100222) in lumen_chat_state._trace_optout_map()
    assert lumen_chat_state._trace_clean_after(-100222) == 1.5


def test_message_core_migrates_group_consent(monkeypatch):
    calls = []
    monkeypatch.setattr(lumen_quotas, "save_global_quota", lambda: calls.append(True) or True)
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


def test_trace_ctx_tail_drops_background_from_opt_out_period():
    cid = 60
    lumen_chat_state._trace_clean_after_map()[str(cid)] = 100.0
    state = {"history": [
        {"role": "user", "content": "old background", "addressed": False, "ts": 50.0},
        {"role": "user", "content": "new background", "addressed": False, "ts": 150.0},
        {"role": "user", "content": "addressed message", "addressed": True, "ts": 150.0},
    ]}
    lines = lumen_message_core._trace_ctx_tail(cid, state)
    assert any("new background" in line for line in lines)
    assert not any("old background" in line for line in lines)
    assert not any("addressed message" in line for line in lines)


def test_trace_user_text_does_not_replay_old_continuation_after_opt_out():
    cid = 61
    assert lumen_message_core._trace_user_text(cid, "продолжи", "старый вопрос", True) == "старый вопрос"
    lumen_chat_state._trace_clean_after_map()[str(cid)] = 100.0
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


def test_devtrace_file_is_owner_only_on_posix(monkeypatch, tmp_path):
    import os
    import stat
    if os.name != "posix":
        pytest.skip("POSIX permissions are not meaningful on Windows")
    _enable_trace(monkeypatch, tmp_path)
    assert lumen_devtrace.record_passive(1, "private") is True
    mode = stat.S_IMODE(os.stat(tmp_path / "trace.jsonl").st_mode)
    assert mode & 0o077 == 0, oct(mode)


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
