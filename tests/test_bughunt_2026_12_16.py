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


def test_removed_lang_caption_poisons_the_rest_of_the_album(monkeypatch):
    from lumen import media_flow as lumen_media_flow

    chat_id = 910002
    mgid = "mg-lang-removed"
    user = SimpleNamespace(id=710002)

    def _photo_msg(caption=None):
        photo = SimpleNamespace(file_id="file_lang_album", mime_type=None, file_name=None)
        return SimpleNamespace(
            chat=SimpleNamespace(id=chat_id, type=bot.ChatType.PRIVATE), from_user=user,
            media_group_id=mgid, text=None, caption=caption, reply_to_message=None,
            photo=[photo], video=None, animation=None, video_note=None,
            voice=None, audio=None, document=None, sticker=None,
            entities=[], caption_entities=[],
            forward_origin=None, forward_from=None, forward_from_chat=None, forward_date=None,
            sender_chat=None,
        )

    downloaded, handled = [], []

    async def fake_fetch(file_id, mime):
        downloaded.append(file_id)
        return (b"x", "image/jpeg")

    async def fake_core(message, extra_media=None, **kwargs):
        handled.append(message)

    monkeypatch.setattr(lumen_media_flow, "_fetch_media", fake_fetch)
    monkeypatch.setattr(lumen_message_core, "_handle_message_core", fake_core)
    try:
        bot._mg_buffers[mgid] = [_photo_msg()]
        asyncio.run(bot._handle_message(_photo_msg(caption="/lang")))
        assert mgid in lumen_message_core._mg_poisoned
        asyncio.run(lumen_message_core._process_media_group_buffers(mgid))
        assert downloaded == []
        assert handled == []
        assert chat_id not in lumen_chat_state.chat_state
    finally:
        bot._mg_buffers.pop(mgid, None)
        bot._mg_tasks.pop(mgid, None)
        lumen_message_core._mg_poisoned.pop(mgid, None)
        lumen_chat_state.chat_state.pop(chat_id, None)
