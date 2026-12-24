"""tests/test_reliability_shutdown2.py — the last steps of the shutdown path.

* A background task that died with an exception must not abort the shutdown:
  the drain, the final state flush and the session close come after it, and the
  state they write is the last copy of the chats.
* The graceful HTTP shutdown needs a deadline: uvicorn waits forever for
  in-flight requests by default, and a hanging admin request pushed the
  container past the platform SIGKILL deadline.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import bot
from lumen import chat_state as lumen_chat_state
from lumen.app_context import APP
from lumen import telegram_transport as lumen_telegram_transport
from lumen import transport_calls as lumen_transport_calls


def _run_main_with_dead_watchdog(monkeypatch, emitted, config_capture=None):
    """Run main() with a watchdog that dies, and record what the shutdown wrote."""
    monkeypatch.setattr(bot, "_require_bot_token", lambda: "123:abc")
    monkeypatch.setattr(bot, "Bot", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(lumen_telegram_transport, "IPv4AiohttpSession", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(bot.genai, "Client", lambda *a, **k: SimpleNamespace())

    async def _never():
        await asyncio.sleep(3600)

    async def _dead_watchdog():
        raise RuntimeError("relay probe exploded")

    monkeypatch.setattr(bot, "_webhook_startup", _never)
    monkeypatch.setattr(lumen_chat_state, "_flush_dirty_state", _never)
    monkeypatch.setattr(bot, "_drain_inflight_tasks", AsyncMock())
    monkeypatch.setattr(lumen_transport_calls, "_close_sessions", AsyncMock())
    monkeypatch.setattr(lumen_transport_calls, "_telegram_media_relay_watchdog", _dead_watchdog)
    def _fake_config(*args, **kwargs):
        if config_capture is not None:
            config_capture.update(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(bot.uvicorn, "Config", _fake_config)

    class _StoppedServer:
        should_exit = True

        async def serve(self):
            return None

    monkeypatch.setattr(bot.uvicorn, "Server", lambda cfg: _StoppedServer())
    monkeypatch.setattr(lumen_chat_state, "_flush_state_now", lambda: emitted.append("chats"))
    monkeypatch.setattr(lumen_chat_state, "save_global_quota", lambda: emitted.append("quota"))
    return bot.main()


def test_dead_background_task_does_not_abort_the_shutdown(monkeypatch):
    """The final flush must run even when the watchdog died with an exception."""
    emitted: list = []
    orig_bot, orig_client = APP.bot, APP.client
    orig_ready = bot._state_ready
    orig_dirty = set(lumen_chat_state._dirty_chat_ids)
    orig_quota_dirty = lumen_chat_state._quota_dirty
    orig_index_dirty = lumen_chat_state._index_dirty
    orig_load_failed = lumen_chat_state._state_load_failed
    lumen_chat_state._dirty_chat_ids.clear()
    lumen_chat_state._dirty_chat_ids.add(999301)
    lumen_chat_state._quota_dirty = True
    lumen_chat_state._index_dirty = False
    lumen_chat_state._state_load_failed = False
    try:
        asyncio.run(_run_main_with_dead_watchdog(monkeypatch, emitted))
        assert "chats" in emitted, (
            "the dead watchdog aborted the shutdown: the chats were never written"
        )
        assert "quota" in emitted
    finally:
        APP.bot, APP.client = orig_bot, orig_client
        bot._state_ready = orig_ready
        lumen_chat_state._dirty_chat_ids.clear()
        lumen_chat_state._dirty_chat_ids.update(orig_dirty)
        lumen_chat_state._quota_dirty = orig_quota_dirty
        lumen_chat_state._index_dirty = orig_index_dirty
        lumen_chat_state._state_load_failed = orig_load_failed


def test_dead_background_task_leaves_a_log_line(monkeypatch, caplog):
    """A dead background loop must be visible in the log, not only in a traceback."""
    import logging

    async def _dead():
        raise RuntimeError("relay probe exploded")

    task = asyncio.run(_make_task(_dead))
    with caplog.at_level(logging.ERROR, logger="bot"):
        bot._log_background_task_death(task)
    assert "died" in caplog.text
    assert "RuntimeError" in caplog.text


async def _make_task(coro_factory):
    task = asyncio.create_task(coro_factory())
    try:
        await task
    except Exception:
        pass
    return task


def test_graceful_shutdown_has_a_deadline(monkeypatch):
    """uvicorn waits forever for in-flight requests without a deadline."""
    captured: dict = {}
    assert bot.SHUTDOWN_GRACEFUL_TIMEOUT_SEC > 0
    assert bot.SHUTDOWN_GRACEFUL_TIMEOUT_SEC <= 60, (
        "the graceful shutdown deadline must stay inside the platform kill window"
    )
    emitted: list = []
    orig_bot, orig_client = APP.bot, APP.client
    orig_ready = bot._state_ready
    orig_dirty = set(lumen_chat_state._dirty_chat_ids)
    orig_quota_dirty = lumen_chat_state._quota_dirty
    orig_index_dirty = lumen_chat_state._index_dirty
    orig_load_failed = lumen_chat_state._state_load_failed
    lumen_chat_state._dirty_chat_ids.clear()
    lumen_chat_state._index_dirty = False
    lumen_chat_state._state_load_failed = False
    try:
        asyncio.run(_run_main_with_dead_watchdog(monkeypatch, emitted, captured))
        assert captured.get("timeout_graceful_shutdown"), (
            "the HTTP server has no graceful-shutdown deadline: a hanging request "
            "pushes the container past the platform kill window"
        )
    finally:
        APP.bot, APP.client = orig_bot, orig_client
        bot._state_ready = orig_ready
        lumen_chat_state._dirty_chat_ids.clear()
        lumen_chat_state._dirty_chat_ids.update(orig_dirty)
        lumen_chat_state._quota_dirty = orig_quota_dirty
        lumen_chat_state._index_dirty = orig_index_dirty
        lumen_chat_state._state_load_failed = orig_load_failed


