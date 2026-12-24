"""tests/test_reliability_streaming.py — the stream cleanup under cancellation.

The only unguarded await in the stream's finally was the markup cleanup: a
cancellation delivered there replaced the original exception and skipped the
Stop-keyboard cleanup and the per-chat edit gate, so the chat kept a dead Stop
square in the composer and stayed throttled for the rest of the process.
"""
import asyncio

import pytest

from lumen import chat_state as lumen_chat_state
from lumen import streaming as lumen_streaming
from tests.bot_test_helpers import _FakeIncomingMessage


class _CancellingStatus:
    """A status bubble whose markup cleanup is cancelled."""

    def __init__(self):
        self.message = None
        self.reply_markup = "square"
        self.has_stop_keyboard = True

    async def stop(self):
        return None

    async def clear_reply_markup(self):
        raise asyncio.CancelledError()


def test_cancellation_in_the_cleanup_still_clears_the_edit_gate(monkeypatch):
    """The edit gate is process state: a cancelled stream must not leak it."""
    chat_id = 999601
    incoming = _FakeIncomingMessage(chat_id)
    cleared = []
    monkeypatch.setattr(lumen_streaming, "_pace_clear_edit_gate", lambda cid: cleared.append(cid))

    async def pieces():
        yield "Часть ответа"
        await asyncio.sleep(0)

    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(lumen_streaming._run_streaming_reply(
                chat_id, "вопрос", incoming, provider="munito", model_id="probe-cancel",
                piece_agen=pieces(), status=_CancellingStatus(),
            ))
        assert cleared == [chat_id], (
            "the cancellation skipped the edit-gate cleanup: the chat stays throttled"
        )
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)
