"""Regression tests for the 2026-12-17 bug-hunt pass."""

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