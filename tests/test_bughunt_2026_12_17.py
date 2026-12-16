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