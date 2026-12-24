"""tests/test_reliability_webhook.py — admission of incoming updates.

The webhook cap counts UPDATES. Album processors and typing indicators are
fire-and-forget tasks as well, but they live much longer than an update, so one
busy chat's albums used to fill the counter and made /webhook answer 503 to
every other chat - a retry storm on top of the original flood.
"""
import asyncio

import bot
from lumen import admin as lumen_admin
from lumen import config as lumen_config
from lumen import message_core as lumen_message_core
from lumen.app_context import APP
from tests.bot_test_helpers import _FakeWebhookRequest, _run_webhook_handler


def _fake_webhook_secret() -> str:
    return lumen_config.WEBHOOK_SECRET or "real-webhook-secret"


def test_auxiliary_tasks_do_not_push_the_webhook_over_the_update_cap(monkeypatch):
    """Album-sized auxiliary traffic must not starve the updates of other chats."""
    original_secret = lumen_config.WEBHOOK_SECRET
    original_bot_obj = APP.bot
    original_process = lumen_message_core._process_raw_update
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    APP.bot = object()
    calls = []

    async def fake_process(raw_update):
        calls.append(raw_update)

    lumen_message_core._process_raw_update = fake_process
    monkeypatch.setattr(lumen_admin, "WEBHOOK_MAX_INFLIGHT_TASKS", 2)
    bot._inflight_tasks.clear()
    lumen_admin._inflight_update_tasks.clear()
    try:
        req = _FakeWebhookRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": lumen_config.WEBHOOK_SECRET},
            body={"update_id": 4242},
        )

        async def _run():
            # Auxiliary tasks: album processors and typing indicators, not updates.
            async def _auxiliary():
                await asyncio.sleep(5)
            for _ in range(50):
                bot._track_inflight_task(asyncio.create_task(_auxiliary()))
            assert len(bot._inflight_tasks) >= 50
            assert len(lumen_admin._inflight_update_tasks) == 0
            return await _run_webhook_handler(req)

        result = asyncio.run(_run())
        # The success path answers with a plain dict; a refusal with a JSONResponse.
        assert not isinstance(result, dict) or result.get("ok") is True, (
            "the update was refused although only auxiliary tasks were in flight"
        )
        assert calls, "the update was not processed"
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        APP.bot = original_bot_obj
        lumen_message_core._process_raw_update = original_process
        bot._inflight_tasks.clear()
        lumen_admin._inflight_update_tasks.clear()


def test_update_tasks_still_count_against_the_cap(monkeypatch):
    """The cap keeps its meaning: real updates in flight are counted."""
    original_secret = lumen_config.WEBHOOK_SECRET
    original_bot_obj = APP.bot
    original_process = lumen_message_core._process_raw_update
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    APP.bot = object()
    calls = []

    async def fake_process(raw_update):
        calls.append(raw_update)

    lumen_message_core._process_raw_update = fake_process
    monkeypatch.setattr(lumen_admin, "WEBHOOK_MAX_INFLIGHT_TASKS", 0)
    bot._inflight_tasks.clear()
    lumen_admin._inflight_update_tasks.clear()
    try:
        req = _FakeWebhookRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": lumen_config.WEBHOOK_SECRET},
            body={"update_id": 4243},
        )
        result = asyncio.run(_run_webhook_handler(req))
        assert result.status_code == 503
        assert calls == []
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        APP.bot = original_bot_obj
        lumen_message_core._process_raw_update = original_process
        bot._inflight_tasks.clear()
        lumen_admin._inflight_update_tasks.clear()
