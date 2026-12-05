"""test_lumen_devtrace.py contains a JSONL trace of requests and responses for debugging."""
import asyncio
from types import SimpleNamespace

import bot
from lumen import devtrace as lumen_devtrace
from tests.bot_test_helpers import _FakeAdminRequest
from lumen import config as lumen_config
from lumen import rich as lumen_rich
from lumen import chat_state as lumen_chat_state
from lumen import message_core as lumen_message_core
from lumen import admin as lumen_admin


def _enable_trace(monkeypatch, tmp_path):
    monkeypatch.setenv("DEV_TRACE", "1")
    monkeypatch.setenv("DEV_TRACE_PATH", str(tmp_path / "trace.jsonl"))


def test_devtrace_disabled_by_default_writes_nothing(monkeypatch, tmp_path):
    # Guard: without DEV_TRACE=1, the file is not created even on a direct call.
    monkeypatch.delenv("DEV_TRACE", raising=False)
    monkeypatch.setenv("DEV_TRACE_PATH", str(tmp_path / "trace.jsonl"))
    assert lumen_devtrace.record_answer(1, user_text="hi", reply="hello") is False
    assert not (tmp_path / "trace.jsonl").exists()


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
