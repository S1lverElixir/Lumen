"""Regression tests from the bug-hunt audit."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import bot
from lumen import chat_state as lumen_chat_state
from lumen import message_core as lumen_message_core


def test_guest_removed_lang_command_never_reaches_core(monkeypatch):
    events = []
    fake_msg = SimpleNamespace(
        chat=SimpleNamespace(id=910001, type=bot.ChatType.PRIVATE),
        guest_query_id="g-lang",
        text="/lang",
        caption=None,
        from_user=SimpleNamespace(id=710001),
        sender_chat=None,
    )

    class _StubMessage:
        @staticmethod
        def model_validate(data, context=None):
            return fake_msg

    async def fake_core(message):
        events.append("core")

    async def fake_acquire(chat_id, timeout):
        events.append(("lock", chat_id))
        raise AssertionError("removed /lang must not take the chat lock")

    monkeypatch.setattr(lumen_message_core, "Message", _StubMessage)
    monkeypatch.setattr(lumen_message_core, "_handle_message_core", fake_core)
    monkeypatch.setattr(lumen_chat_state, "acquire_chat_lock", fake_acquire)

    asyncio.run(lumen_message_core._process_raw_update({
        "guest_message": {"message_id": 1, "guest_query_id": "g-lang"},
    }))

    assert events == []
    lumen_chat_state.chat_state.pop(910001, None)
