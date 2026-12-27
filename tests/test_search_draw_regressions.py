"""Regression tests for search triggers, draw parsing and TTS splitting."""

from __future__ import annotations

from lumen import commands as lumen_commands


def test_draw_context_snippet_keeps_newest_messages():
    history = [
        {"role": "user", "content": f"message-{i}", "sender": "u", "ts": 1000 + i}
        for i in range(12)
    ]
    snippet = lumen_commands._draw_context_snippet({"history": history})
    assert "message-11" in snippet, "the newest message must be present in the draw context"
    assert "message-0" not in snippet, "the draw context must not keep only the oldest messages"

def test_continue_after_interrupt_does_not_resume_older_question_for_media_turn():
    from lumen import message_core as lumen_message_core

    state = {
        "interrupted": True,
        "history": [
            {"role": "user", "content": "old question about Mars", "addressed": True},
            {"role": "assistant", "content": "old answer about Mars"},
            {
                "role": "user",
                "content": "",
                "media": [{"file_id": "f1", "mime": "image/jpeg"}],
                "addressed": True,
            },
            {"role": "assistant", "content": "partial description of the photo"},
        ],
    }
    prompt = lumen_message_core._continue_after_interrupt(state, "продолжи")
    assert prompt is not None
    assert "old question about Mars" not in prompt
    assert "Continue the interrupted answer" in prompt

def test_strip_variants_phrase_keeps_subject_word_variant():
    from lumen.message_parse import _strip_variants_phrase

    assert _strip_variants_phrase("a variant of a red fox") == "a variant of a red fox"
    assert _strip_variants_phrase("вариант лисы в лесу") == "вариант лисы в лесу"
    assert _strip_variants_phrase("A ginger cat, 3 variants, photorealistic.") == "A ginger cat, photorealistic."

def test_tts_splitter_fits_documented_total_limit():
    import bot
    from lumen.commands import TTS_MAX_PARTS, _split_tts_chunks

    limit = bot.TTS_MAX_CHARS
    sentence = "а" * (limit - 141) + "."
    text = " ".join([sentence] * 6)
    assert len(text) <= limit * TTS_MAX_PARTS
    chunks = _split_tts_chunks(text, limit)
    assert len(chunks) <= TTS_MAX_PARTS
    assert all(len(chunk) <= limit for chunk in chunks)
    assert "".join("".join(chunks).split()) == "".join(text.split())

def test_devtrace_scrubs_quoted_local_part_email():
    from lumen.devtrace import _scrub_pii

    assert _scrub_pii('"quoted local"@example.com') == "<email>"
    assert _scrub_pii('write to "John Doe"@example.com.') == "write to <email>."
    assert _scrub_pii('"a\\"b"@example.com') == "<email>"

def test_trace_clean_after_uses_chat_mirror_when_quota_map_entry_is_evicted(monkeypatch):
    import time
    from lumen import chat_state as lumen_chat_state
    from lumen import message_core as lumen_message_core
    from lumen import quotas as lumen_quotas

    cid = -424242
    now = time.time()
    state = {
        "history": [
            {
                "role": "user",
                "content": "old background",
                "sender": "u",
                "ts": now - 1000,
                "addressed": False,
            }
        ],
        "trace_clean_after": now,
    }
    monkeypatch.setitem(lumen_quotas.GLOBAL_QUOTA, lumen_chat_state.TRACE_CLEAN_AFTER_KEY, {})
    monkeypatch.setitem(lumen_chat_state.chat_state, cid, state)
    assert lumen_chat_state._trace_clean_after(cid) == now
    assert lumen_message_core._trace_ctx_tail(cid, state) == []

def test_passive_album_records_media_in_message_order_when_caption_is_later(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from lumen import chat_state as lumen_chat_state
    from lumen import message_core as lumen_message_core

    cid = -424243
    chat = SimpleNamespace(id=cid, type="supergroup")

    def item(fid, caption=None):
        return SimpleNamespace(
            chat=chat,
            from_user=SimpleNamespace(id=777, username="u", first_name="U"),
            sender_chat=None,
            forward_origin=None,
            text=None,
            caption=caption,
            photo=[SimpleNamespace(file_id=fid, mime_type="image/jpeg")],
            document=None,
            video=None,
            audio=None,
            voice=None,
            animation=None,
            video_note=None,
            sticker=None,
            message_id=1,
            date=SimpleNamespace(timestamp=lambda: 1000.0),
            media_group_id="mg-order",
            reply_to_message=None,
            entities=[],
            caption_entities=[],
        )

    monkeypatch.setattr(lumen_message_core, "_album_passes_to_background", lambda _m: True)
    monkeypatch.setattr(lumen_chat_state, "_is_banned", lambda _uid: False)
    try:
        asyncio.run(
            lumen_message_core._process_media_group_buffers_locked(
                [item("fid1"), item("fid2", caption="caption"), item("fid3")]
            )
        )
        state = lumen_chat_state.chat_state[cid]
        assert [ref["file_id"] for ref in state["history"][-1]["media"]] == ["fid1", "fid2", "fid3"]
        assert [fid for fid, _mime in state["recent_media_ids"]["777"]] == ["fid1", "fid2", "fid3"]
    finally:
        lumen_chat_state.chat_state.pop(cid, None)
        lumen_chat_state._dirty_chat_ids.discard(cid)

def test_trailing_english_comparison_frame_splits_objects():
    from lumen import search as lumen_search

    assert lumen_search.comparison_objects("iPhone 15 and Galaxy S24 which is better") == [
        "iPhone 15",
        "Galaxy S24",
    ]
    assert lumen_search.comparison_objects("Sony WH-1000XM5 or Bose QC45 what is better") == [
        "Sony WH-1000XM5",
        "Bose QC45",
    ]