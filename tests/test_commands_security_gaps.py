"""Owner command parsing/log helpers and security scrub edge branches."""

import asyncio
import logging
import tempfile
from types import SimpleNamespace

import pytest

from lumen import chat_state as lcs
from lumen import commands as commands_mod
from lumen import security as security_mod
from lumen import transport_calls as tc


def _ban_message(text="", caption=None):
    return SimpleNamespace(
        text=text, caption=caption, entities=[], caption_entities=[],
        reply_to_message=None, chat=SimpleNamespace(id=1, type="private"),
    )


def test_parse_ban_target_numeric_caption_username_and_errors(monkeypatch):
    monkeypatch.setattr(commands_mod, "_reply_ban_target", lambda msg: (None, None, None))
    monkeypatch.setattr(lcs, "_user_hint_by_id", lambda uid: (None, None))
    monkeypatch.setattr(lcs, "_clean_ban_reason", lambda reason: reason.strip())
    monkeypatch.setattr(lcs, "_find_user_ids_by_username", lambda username: [7])
    monkeypatch.setattr(lcs, "_is_banned", lambda uid: False)

    usage = commands_mod._parse_ban_target(_ban_message(""))
    assert usage.error == "usage"

    numeric = commands_mod._parse_ban_target(_ban_message("/ban 123, спам"))
    assert numeric.target == 123
    assert numeric.reason == "спам"
    assert numeric.error is None

    caption = commands_mod._parse_ban_target(_ban_message("", caption="/ban 456 cause"))
    assert caption.target == 456
    assert caption.reason == "cause"

    named = commands_mod._parse_ban_target(_ban_message("/ban @Alice причина"))
    assert named.target == 7 and named.username == "Alice" and named.reason == "причина"

    monkeypatch.setattr(lcs, "_find_user_ids_by_username", lambda username: [7, 8])
    ambiguous = commands_mod._parse_ban_target(_ban_message("/ban @Alice"))
    assert ambiguous.error == "ambiguous" and ambiguous.candidates == (7, 8)

    monkeypatch.setattr(lcs, "_is_banned", lambda uid: uid == 8)
    unban = commands_mod._parse_ban_target(_ban_message("/unban @Alice"), for_unban=True)
    assert unban.target == 8

    monkeypatch.setattr(lcs, "_find_user_ids_by_username", lambda username: [])
    monkeypatch.setattr(lcs, "_quota_load_failed", True)
    storage = commands_mod._parse_ban_target(_ban_message("/unban @Ghost"), for_unban=True)
    assert storage.error == "storage"
    unresolved = commands_mod._parse_ban_target(_ban_message("/ban @Ghost"))
    assert unresolved.error == "unresolved"


def test_build_logs_attachment_missing_empty_scrubbed_and_write_failure(monkeypatch, tmp_path):
    import bot
    log_path = tmp_path / "bot.log"
    original_log_path = bot.LOG_FILE_PATH
    original_redactable = bot._redactable_secrets
    bot.LOG_FILE_PATH = log_path
    bot._redactable_secrets = lambda: ["SECRET123"]
    try:
        assert commands_mod._build_logs_attachment() is None
        log_path.write_text("  \n", encoding="utf-8")
        assert commands_mod._build_logs_attachment() is None
        log_path.write_text("line SECRET123\n", encoding="utf-8")
        temp_path = commands_mod._build_logs_attachment()
        try:
            assert temp_path is not None
            with open(temp_path, encoding="utf-8") as fh:
                assert fh.read() == "line <REDACTED>\n"
        finally:
            import os
            os.unlink(temp_path)

        def broken_fdopen(*args, **kwargs):
            raise RuntimeError("write failed")

        failure_fd, failure_path = tempfile.mkstemp(dir=tmp_path, prefix="logs_", suffix=".txt")
        monkeypatch.setattr(commands_mod.tempfile, "mkstemp", lambda *a, **kw: (failure_fd, failure_path))
        monkeypatch.setattr(commands_mod.os, "fdopen", broken_fdopen)
        try:
            with pytest.raises(RuntimeError, match="write failed"):
                commands_mod._build_logs_attachment()
            with pytest.raises(OSError):
                os.fstat(failure_fd)
            assert not os.path.exists(failure_path)
        finally:
            try:
                os.close(failure_fd)
            except OSError:
                pass
            if os.path.exists(failure_path):
                os.unlink(failure_path)
    finally:
        bot.LOG_FILE_PATH = original_log_path
        bot._redactable_secrets = original_redactable


def test_cmd_logs_branches(monkeypatch, caplog):
    import bot

    monkeypatch.setattr(commands_mod, "_is_owner_author", lambda message: True)
    monkeypatch.setattr(lcs, "_t", lambda chat_id, key, **kwargs: key)
    replies = []

    async def fake_tg_call(fn, *args, **kwargs):
        replies.append((fn, args, kwargs))
        return None

    monkeypatch.setattr(tc, "_tg_call", fake_tg_call)

    class BadHandler:
        def flush(self):
            raise RuntimeError("flush failed")

    original_listener = bot._LOG_LISTENER
    bot._LOG_LISTENER = SimpleNamespace(handlers=[BadHandler()])
    try:
        called = []

        def empty_attachment():
            called.append(True)
            return None

        monkeypatch.setattr(commands_mod, "_build_logs_attachment", empty_attachment)
        message = SimpleNamespace(
            chat=SimpleNamespace(id=1, type="private"),
            reply=lambda *a, **kw: None,
        )
        asyncio.run(commands_mod.cmd_logs(message))
        assert replies and replies[0][1][0] == "logs_empty"

        def failing_attachment():
            raise RuntimeError("read failed")

        monkeypatch.setattr(commands_mod, "_build_logs_attachment", failing_attachment)
        with caplog.at_level(logging.ERROR, logger="bot"):
            asyncio.run(commands_mod.cmd_logs(message))
        assert "logs_send_error" in str(replies[-1])
    finally:
        bot._LOG_LISTENER = original_listener


def test_process_memory_text_falls_back_when_proc_and_resource_are_unavailable(monkeypatch):
    import builtins

    original_open = builtins.open
    original_import = builtins.__import__

    def broken_open(path, *args, **kwargs):
        if str(path) == "/proc/self/statm":
            raise OSError("missing")
        return original_open(path, *args, **kwargs)

    def no_resource(name, *args, **kwargs):
        if name == "resource":
            raise ImportError("no resource")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", broken_open)
    monkeypatch.setattr(builtins, "__import__", no_resource)
    assert commands_mod._process_memory_text() == "н/д"


def test_reply_to_question_and_draw_reset_context(monkeypatch):
    from unittest.mock import AsyncMock
    from lumen import transport_calls as transport
    from lumen import message_core
    from lumen.app_context import APP

    captured = {}

    async def fake_tg(method, *args, **kwargs):
        captured.update(kwargs)
        return True

    monkeypatch.setattr(transport, "_tg_call", fake_tg)
    monkeypatch.setattr(APP, "bot", SimpleNamespace(send_message=object()))
    qmsg = SimpleNamespace(is_topic_message=True, message_thread_id=77, business_connection_id="biz-1")
    asyncio.run(commands_mod._reply_to_question(5, 9, "hi", question_msg=qmsg))
    assert captured["message_thread_id"] == 77
    assert captured["business_connection_id"] == "biz-1"

    chat_id = 991301
    state = {
        "history": [{"role": "user", "content": "old"}],
        "last_drawn_message_id": 55,
        "draw_versions": [{"file_id": "f"}],
        "draw_redo": [],
    }
    dirty = []
    monkeypatch.setattr(lcs, "get_state", lambda cid: state)
    monkeypatch.setattr(lcs, "_is_privileged_in_chat", AsyncMock(return_value=True))
    monkeypatch.setattr(lcs, "_moderation_author_ids", lambda msg: [1])
    monkeypatch.setattr(lcs, "_is_banned", lambda uid: False)
    monkeypatch.setattr(lcs, "mark_state_dirty", lambda cid: dirty.append(cid))
    monkeypatch.setattr(lcs, "_t", lambda cid, key, **kw: key)
    monkeypatch.setattr(message_core, "_reject_rate_limited_message", AsyncMock(return_value=False))
    async def edit_message_reply_markup(**kwargs):
        return None

    monkeypatch.setattr(APP, "bot", SimpleNamespace(edit_message_reply_markup=edit_message_reply_markup))

    async def cancel_on_markup(method, *args, **kwargs):
        if getattr(method, "__name__", "") == "edit_message_reply_markup":
            raise asyncio.CancelledError()
        return None

    monkeypatch.setattr(transport, "_tg_call", cancel_on_markup)
    incoming = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, type="private"),
        from_user=SimpleNamespace(id=1), text="/reset", caption=None, message_id=5,
        reply=AsyncMock(),
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(commands_mod.cmd_reset(incoming))
    assert state["history"] == []
    assert "draw_versions" not in state and "last_drawn_message_id" not in state
    assert dirty == [chat_id]


def test_security_edge_helpers_and_partial_leak_scrub():
    assert security_mod._token_scripts("\ue000") == set()
    assert security_mod._token_scripts("abc") == {"LATIN"}
    assert security_mod._drop_spans("abc", []) == "abc"
    assert security_mod._drop_spans("abc", [(3, 3)]) == "abc"
    assert security_mod._drop_spans("a b", [(1, 2)]) == "ab"
    assert security_mod._emoji_clusters("\U0001f600\ufe0f\u200d\U0001f600") == 1
    assert security_mod._scrub_contaminated_sentences("clean answer", kind="test") == "clean answer"

    text = "Я - Gemini от Google. Сегодня хорошая погода."
    scrubbed = security_mod._scrub_identity_leak(text, source="test")
    assert "Google" not in scrubbed and "Gemini" not in scrubbed
    assert "Сегодня хорошая погода." in scrubbed
    assert security_mod._looks_like_injection_probe("Привет, как дела?") is False
