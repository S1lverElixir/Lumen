"""tests/test_reliability_state.py — state reliability contracts.

* The dirty mark has to sit next to the write of the question-answer pair. The
  handler marked the chat at its end, so a cancellation or an error between the
  append and that mark left the pair in memory only: the person had seen the
  answer, and the restart lost it.
* A stuck final flush must not keep the process alive (see
  tests/test_reliability_shutdown.py for the shutdown side).
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

from lumen import chat_state as lumen_chat_state
from lumen import route_execution as lumen_routes
from lumen import streaming as lumen_streaming
from lumen.app_context import APP
from tests.bot_test_helpers import _FakeGeminiResponse


def test_munito_answer_marks_the_chat_dirty_at_the_append(monkeypatch):
    """The pair is dirty before the trim: a failure after the append must not lose it."""
    chat_id = 999401

    async def fake_munito_request(path, method="GET", *, json_body=None, deadline=None, **kwargs):
        return {"choices": [{"message": {"content": "Ответ от Munito"}}]}

    async def boom_trim(history, state):
        # A cancellation or an error right after the append.
        raise RuntimeError("cancelled after the append")

    monkeypatch.setattr(lumen_routes, "_munito_request", fake_munito_request)
    monkeypatch.setattr(lumen_chat_state, "_trim_history", boom_trim)

    lumen_chat_state.chat_state[chat_id] = {"history": [], "memory_summary": "", "memory_pending": []}
    try:
        try:
            asyncio.run(lumen_routes.ask_munito_text(
                chat_id, "Вопрос", model_chain=["deepseek-ai/deepseek-v4.1-flash-1017"],
            ))
        except RuntimeError:
            pass
        else:
            raise AssertionError("the test expects the simulated failure after the append")
        assert chat_id in lumen_chat_state._dirty_chat_ids, (
            "the answered exchange is not marked dirty: it would be lost on the next restart"
        )
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)


def test_gemini_answer_marks_the_chat_dirty_at_the_append(monkeypatch):
    """Same contract on the Gemini route."""
    chat_id = 999402

    def fake_generate_content(*, model, contents, config=None):
        return _FakeGeminiResponse(text="Ответ от Gemini")

    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(side_effect=fake_generate_content)
    original_client = APP.client
    APP.client = fake_client

    async def boom_trim(history, state):
        raise RuntimeError("cancelled after the append")

    monkeypatch.setattr(lumen_chat_state, "_trim_history", boom_trim)

    lumen_chat_state.chat_state[chat_id] = {"history": [], "memory_summary": "", "memory_pending": []}
    try:
        try:
            asyncio.run(lumen_routes.ask_gemini(chat_id, "Вопрос"))
        except RuntimeError:
            pass
        else:
            raise AssertionError("the test expects the simulated failure after the append")
        assert chat_id in lumen_chat_state._dirty_chat_ids, (
            "the answered exchange is not marked dirty: it would be lost on the next restart"
        )
    finally:
        APP.client = original_client
        lumen_chat_state.chat_state.pop(chat_id, None)


def test_streaming_turn_marks_the_chat_dirty_at_the_append():
    """The streaming path records the pair in _remember_turn: the mark belongs there."""
    chat_id = 999403
    state = {"history": [], "memory_summary": "", "memory_pending": []}

    async def boom_trim(history, state_arg):
        raise RuntimeError("cancelled after the append")

    original_trim = lumen_chat_state._trim_history
    lumen_chat_state._trim_history = boom_trim
    try:
        try:
            asyncio.run(lumen_streaming._remember_turn(
                state, None, "Вопрос", "Ответ", {}, chat_id,
            ))
        except RuntimeError:
            pass
        else:
            raise AssertionError("the test expects the simulated failure after the append")
        assert chat_id in lumen_chat_state._dirty_chat_ids, (
            "the streamed exchange is not marked dirty: it would be lost on the next restart"
        )
    finally:
        lumen_chat_state._trim_history = original_trim
