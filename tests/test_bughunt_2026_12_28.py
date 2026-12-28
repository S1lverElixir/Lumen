"""Regression tests for bugs found on 2026-12-28."""
import asyncio
import json

from lumen import chat_state as lumen_chat_state
from lumen.formatting import _md_to_html, _md_to_rich_html


def _fake_store(monkeypatch):
    stored: dict[str, str] = {}

    def fake_write(key, path, text):
        stored[key] = text

    def fake_read(key, path):
        return stored.get(key)

    monkeypatch.setattr(lumen_chat_state, "_storage_write_text", fake_write)
    monkeypatch.setattr(lumen_chat_state, "_storage_read_text", fake_read)
    return stored


def test_failed_consent_migration_save_keeps_the_durable_copy(monkeypatch, tmp_path):
    """A failed quota save must keep a parked migration in the durable store too.

    The local journal lives on the ephemeral container disk; dropping the
    durable copy while the local one stays means a restart loses the opt-out.
    """
    stored = _fake_store(monkeypatch)
    journal = tmp_path / "journal.jsonl"
    monkeypatch.setattr(lumen_chat_state, "_PENDING_MIGRATIONS_FILE", journal)
    lumen_chat_state._queue_consent_migration(111, 222)
    assert {"old": 111, "new": 222} in json.loads(stored["lumen:consent_migrations"])

    monkeypatch.setattr(lumen_chat_state, "_copy_consent", lambda old, new: True)
    monkeypatch.setattr(lumen_chat_state, "mark_quota_dirty", lambda: None)
    saved_flag = lumen_chat_state._consent_migration_unsaved
    lumen_chat_state._consent_migration_unsaved = False
    try:
        monkeypatch.setattr(lumen_chat_state, "_save_quota_payload", lambda *a, **k: False)
        assert lumen_chat_state._drain_consent_migrations() is True
        pairs = json.loads(stored["lumen:consent_migrations"])
        assert {"old": 111, "new": 222} in pairs, (
            "the durable copy of a parked consent migration was dropped on a failed save"
        )
    finally:
        lumen_chat_state._consent_migration_unsaved = saved_flag


def test_rich_path_closes_a_fence_glued_to_the_last_code_line():
    """A truncated fence glued to its last code line must stay literal code in rich too.

    The HTML stream path closes such a fence; the rich final path left the
    backticks and markdown operators in prose (asterisks became italics).
    """
    text = "```python\nx = 2 * 3 ** 2\nprint(1)```"
    rich = _md_to_rich_html(text)
    assert rich == _md_to_html(text)
    assert "&lt;i&gt;" not in rich and "<i>" not in rich
    assert "<pre>" in rich


def test_stop_note_is_not_overwritten_by_an_in_flight_paint_frame(monkeypatch):
    """The stop note must be the last Telegram edit, even when a painter frame is in flight."""
    import bot
    from lumen import streaming as lumen_streaming
    from tests.bot_test_helpers import _FakeIncomingMessage, _FakeSentMessage

    chat_id = 999432
    note = lumen_chat_state._t(chat_id, "stream_note_stopped").strip()
    blocked = {"done": False, "paint_started": None, "stop_note_seen": None}

    class _SlowPaintMessage(_FakeSentMessage):
        async def edit_text(self, text, **kwargs):
            if note not in text and self.edits and not blocked["done"]:
                blocked["done"] = True
                blocked["paint_started"].set()
                try:
                    await asyncio.wait_for(blocked["stop_note_seen"].wait(), 0.3)
                except asyncio.TimeoutError:
                    pass
                except asyncio.CancelledError:
                    # The request was already sent: a late cancellation does not
                    # stop Telegram from applying it after the stop note.
                    await super().edit_text(text, **kwargs)
                    raise
            result = await super().edit_text(text, **kwargs)
            if note in text and blocked["stop_note_seen"] is not None:
                blocked["stop_note_seen"].set()
            return result

    class _SlowIncoming(_FakeIncomingMessage):
        async def reply(self, text, **kwargs):
            msg = _SlowPaintMessage()
            msg.send_kwargs = kwargs
            self.sent.append(msg)
            return msg

    incoming = _SlowIncoming(chat_id)
    monkeypatch.setitem(vars(bot), "STREAM_PAINT_TICK_SEC", 0.05)
    monkeypatch.setitem(vars(bot), "STREAM_EDIT_MIN_INTERVAL_SEC", 0.0)
    monkeypatch.setattr(lumen_streaming, "_typing_display_speed", lambda arrival, key: 2000.0)

    async def pieces():
        yield "A" * 3000
        await asyncio.wait_for(blocked["paint_started"].wait(), 1.0)
        lumen_streaming._request_stream_stop(chat_id)
        yield "B"

    async def main():
        blocked["paint_started"] = asyncio.Event()
        blocked["stop_note_seen"] = asyncio.Event()
        return await lumen_streaming._run_streaming_reply(
            chat_id, "Привет!", incoming, provider="munito", model_id="probe-stop-paint-race",
            piece_agen=pieces(),
        )

    try:
        answer, placeholder = asyncio.run(main())
        assert answer is not None and placeholder is None
        assert blocked["done"], incoming.sent[0].edits
        assert note in incoming.sent[0].edits[-1][0], (
            "an in-flight paint frame was recorded after the stop note"
        )
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)
        lumen_streaming._STREAM_STOPS.pop(chat_id, None)
