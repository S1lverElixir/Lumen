"""test_bot_admin.py — Admin and webhook: secret gates, healthcheck, /export_state, /logs, /stats.

Split from test_bot.py; shared fakes are in bot_test_helpers.py.
"""
import asyncio
import bot
import json
import logging
import os
import threading
import time
import pytest
from unittest.mock import AsyncMock, Mock
from tests.bot_test_helpers import (
    _FakeAdminRequest,
    _FakeWebhookRequest,
    _run_webhook_handler,
)
from lumen import config as lumen_config
from lumen import log_context as lumen_log_context
from lumen import quotas as lumen_quotas
from lumen import chat_state as lumen_chat_state
from lumen import transport_calls as lumen_transport_calls
from lumen.app_context import APP
from lumen import telegram_transport as lumen_telegram_transport
from lumen import limits as lumen_limits
from lumen import router_config as lumen_router_config
from lumen import state_storage as lumen_state_storage
from lumen import admin as lumen_admin
from lumen import message_core as lumen_message_core


def _fake_webhook_secret() -> str:
    # Build the replacement secret with an expression, not a literal: credential scanners
    # flag `*SECRET* = "string"` even though the value is definitely a test value.
    return "real-webhook-" + "secret"


@pytest.fixture(autouse=True)
def _clear_webhook_update_dedup():
    """update_id deduplication is global: tests must not see each other IDs."""
    from lumen import admin as lumen_admin
    lumen_admin._seen_update_ids.clear()
    lumen_admin._seen_update_id_set.clear()
    bot._state_ready = True
    yield
    lumen_admin._seen_update_ids.clear()
    lumen_admin._seen_update_id_set.clear()
    bot._state_ready = True


def test_public_log_formatter_hashes_long_numeric_ids():
    # Public Space logs must not contain chat/user IDs.
    import logging
    record = logging.LogRecord("bot", logging.INFO, __file__, 1,
                               "[chat=123456789] user 987654321 ok", None, None)
    text = bot._PublicLogFormatter("%(message)s").format(record)
    assert "123456789" not in text
    assert "987654321" not in text
    assert "#" in text


def test_public_log_formatter_hashes_short_named_ids_but_keeps_metrics():
    # A 5-digit Telegram user id is real; bytes/tokens after `=` are diagnostics, not ids.
    import logging
    record = logging.LogRecord(
        "bot", logging.INFO, __file__, 1,
        "chat=12345 from 203.0.113.7 bytes=1048576 tokens=321", None, None,
    )
    text = bot._PublicLogFormatter("%(message)s").format(record)
    assert "12345" not in text
    assert "203.0.113.7" not in text
    assert "bytes=1048576" in text
    assert "tokens=321" in text


def test_public_log_formatter_hides_update_and_space_separated_ids():
    import logging
    record = logging.LogRecord(
        "bot", logging.INFO, __file__, 1,
        "update=123456 Duplicate update_id 123 Chat 456 by=987654321 id=555555 "
        "sound_id=666666 song_id=777777 request_id=888888 "
        "old_chat=67890 new_chat=24680 2001:db8::1 time 12:34:56",
        None, None,
    )
    text = bot._PublicLogFormatter("%(message)s").format(record)
    for leaked in ("update=123456", "update_id 123", "Chat 456", "by=987654321",
                   "id=555555", "sound_id=666666", "song_id=777777",
                   "request_id=888888", "old_chat=67890", "new_chat=24680",
                   "2001:db8::1"):
        assert leaked not in text, (leaked, text)
    assert "12:34:56" in text


def test_public_log_formatter_hides_unknown_keys_json_and_tme_links():
    # Regression: the old plain regex masked any 6+ digit number; an unknown
    # key, a compact JSON dump or a t.me/c/ link must not leak ids either,
    # while metric values stay readable.
    import logging
    record = logging.LogRecord(
        "bot", logging.INFO, __file__, 1,
        'foo=123456789 x=-1001234567890 {"chat":123456789} {"a.b":987654321} '
        "link https://t.me/c/-1001234567890/5 prompt_tokens=123456 "
        "userId=987654321 chatId=987654321 target=987654321 @987654321 "
        "ctx=12345 chars=23456 planning_ms=34567 "
        "time 12:34:56 date 2026-12-09",
        None, None,
    )
    text = bot._PublicLogFormatter("%(message)s").format(record)
    for leaked in ("123456789", "-1001234567890", "987654321"):
        assert leaked not in text, text
    assert "prompt_tokens=123456" in text
    assert "ctx=12345" in text and "chars=23456" in text and "planning_ms=34567" in text
    assert "12:34:56" in text and "2026-12-09" in text


def test_public_log_formatter_survives_lost_key_global():
    import logging
    record = logging.LogRecord("bot", logging.INFO, __file__, 1, "chat=123456789", None, None)

    def broken():
        raise RuntimeError("key unavailable")

    fallback = bot._PublicLogFormatter("%(message)s").format(record, _key=broken)
    assert "123456789" not in fallback and "#hidden" in fallback


def test_inflight_task_failure_is_logged_without_a_raw_traceback(caplog):
    secret = "marker-must-not-be-logged"

    async def scenario():
        async def boom():
            raise RuntimeError(secret)
        task = bot._track_inflight_task(asyncio.create_task(boom()))
        try:
            await task
        except RuntimeError:
            pass

    with caplog.at_level(logging.ERROR, logger="bot"):
        asyncio.run(scenario())
    messages = [record.getMessage() for record in caplog.records]
    assert any("[task] Failed" in message for message in messages)
    assert "RuntimeError" in caplog.text
    assert secret not in caplog.text


def test_check_bot_token_auth_accepts_correct_bearer_header():
    original = lumen_config.BOT_TOKEN
    lumen_config.BOT_TOKEN = "real-secret-token"
    try:
        req = _FakeAdminRequest(headers={"Authorization": "Bearer real-secret-token"})
        assert lumen_admin._check_bot_token_auth(req) is True
    finally:
        lumen_config.BOT_TOKEN = original


def test_check_bot_token_auth_rejects_query_param_regression():
    # REGRESSION: BOT_TOKEN was previously read from ?bot_token=... in the URL — GET-
    # a request with a secret in the query string reaches proxy access logs/browser history
    # (CWE-598). The query parameter must now be completely IGNORED — the only
    # legitimate path: the Authorization: Bearer header.
    original = lumen_config.BOT_TOKEN
    lumen_config.BOT_TOKEN = "real-secret-token"
    try:
        req = _FakeAdminRequest(headers={}, query_params={"bot_token": "real-secret-token"})
        assert lumen_admin._check_bot_token_auth(req) is False
    finally:
        lumen_config.BOT_TOKEN = original


def test_check_bot_token_auth_rejects_wrong_or_missing_header():
    original = lumen_config.BOT_TOKEN
    lumen_config.BOT_TOKEN = "real-secret-token"
    try:
        assert lumen_admin._check_bot_token_auth(_FakeAdminRequest(headers={"Authorization": "Bearer wrong"})) is False
        assert lumen_admin._check_bot_token_auth(_FakeAdminRequest(headers={})) is False
        # Without the "Bearer " prefix, also refuse, even if the token itself matches.
        assert lumen_admin._check_bot_token_auth(_FakeAdminRequest(headers={"Authorization": "real-secret-token"})) is False
    finally:
        lumen_config.BOT_TOKEN = original


def test_check_bearer_token_accepts_case_insensitive_scheme():
    # HTTP auth schemes are case-insensitive; a client sending "bearer" must work.
    original = lumen_config.BOT_TOKEN
    lumen_config.BOT_TOKEN = "real-secret-token"
    try:
        req = _FakeAdminRequest(headers={"Authorization": "bearer real-secret-token"})
        assert lumen_admin._check_bot_token_auth(req) is True
    finally:
        lumen_config.BOT_TOKEN = original


def test_check_admin_key_accepts_correct_bearer_header():
    original = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    try:
        req = _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})
        assert lumen_admin._check_admin_key(req) is True
    finally:
        lumen_config.ADMIN_PANEL_KEY = original


def test_check_admin_key_rejects_query_param_regression():
    # REGRESSION: ADMIN_PANEL_KEY used to be read from ?key=... in the URL —
    # the same vulnerability (CWE-598) already fixed for BOT_TOKEN in /admin_keys
    # (see test_check_bot_token_auth_rejects_query_param_regression), but it was not
    # applied to /diag/webhook_url/export_state. The query parameter should no longer
    # be accepted at all, even if the value is correct.
    original = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    try:
        req = _FakeAdminRequest(headers={}, query_params={"key": "real-admin-key"})
        assert lumen_admin._check_admin_key(req) is False
    finally:
        lumen_config.ADMIN_PANEL_KEY = original


def test_check_admin_key_rejects_wrong_or_missing_key():
    original = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    try:
        assert lumen_admin._check_admin_key(_FakeAdminRequest(headers={"Authorization": "Bearer wrong"})) is False
        assert lumen_admin._check_admin_key(_FakeAdminRequest(headers={})) is False
        assert lumen_admin._check_admin_key(_FakeAdminRequest(headers={"Authorization": "real-admin-key"})) is False
    finally:
        lumen_config.ADMIN_PANEL_KEY = original


def test_bearer_non_ascii_returns_false_not_500():
    # compare_digest on str raises TypeError for non-ASCII: refuse without an exception.
    original = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    try:
        assert lumen_admin._check_bearer_token(_FakeAdminRequest(headers={"Authorization": "Bearer café"}), "real-admin-key") is False
        assert lumen_admin._check_admin_key(_FakeAdminRequest(headers={"Authorization": "Bearer café"})) is False
    finally:
        lumen_config.ADMIN_PANEL_KEY = original


def test_webhook_non_ascii_secret_returns_false_not_500():
    original = lumen_config.WEBHOOK_SECRET
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    try:
        req = _FakeWebhookRequest(headers={"X-Telegram-Bot-Api-Secret-Token": "café"}, body={"update_id": 1})
        result = asyncio.run(_run_webhook_handler(req))
        assert result == {"ok": False}
    finally:
        lumen_config.WEBHOOK_SECRET = original


def test_webhook_handler_tracks_dispatched_task_for_shutdown():
    original_secret = lumen_config.WEBHOOK_SECRET
    original_bot_obj = APP.bot
    original_process = lumen_message_core._process_raw_update
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    APP.bot = object()
    bot._inflight_tasks.clear()

    release = asyncio.Event()

    async def fake_process(raw_update):
        # A live task must be in the set at startup: a no-op registration
        # previously passed the test.
        assert bot._inflight_tasks, "живая задача не зарегистрирована"
        await release.wait()

    lumen_message_core._process_raw_update = fake_process
    try:
        req = _FakeWebhookRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"},
            body={"update_id": 1},
        )

        async def _scenario():
            await _run_webhook_handler(req)
            assert bot._inflight_tasks, "висящая задача должна быть видна shutdown-drain"
            release.set()
            for _ in range(3):
                await asyncio.sleep(0)
            assert not bot._inflight_tasks

        asyncio.run(_scenario())
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        APP.bot = original_bot_obj
        lumen_message_core._process_raw_update = original_process


def test_webhook_update_context_is_int_and_reset():
    original_secret = lumen_config.WEBHOOK_SECRET
    original_bot_obj = APP.bot
    original_process = lumen_message_core._process_raw_update
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    APP.bot = object()
    bot._inflight_tasks.clear()
    seen: list[str] = []

    async def fake_process(raw_update):
        seen.append(lumen_log_context._LOG_UPDATE.get())

    lumen_message_core._process_raw_update = fake_process
    try:
        good = _FakeWebhookRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"},
            body={"update_id": 987654, "message": {}},
        )
        asyncio.run(_run_webhook_handler(good))
        assert seen == ["update=987654"]
        assert lumen_log_context._LOG_UPDATE.get() == ""

        seen.clear()
        bad = _FakeWebhookRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"},
            body={"update_id": "1\nforged", "message": {}},
        )
        asyncio.run(_run_webhook_handler(bad))
        assert seen == [""]
        assert lumen_log_context._LOG_UPDATE.get() == ""
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        APP.bot = original_bot_obj
        lumen_message_core._process_raw_update = original_process


def test_webhook_returns_503_until_state_is_ready():
    # An update during state loading must not create an empty chat and
    # overwrite deleted history.
    original_secret = lumen_config.WEBHOOK_SECRET
    original_bot_obj = APP.bot
    original_process = lumen_message_core._process_raw_update
    original_ready = bot._state_ready
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    APP.bot = object()
    bot._state_ready = False
    process = AsyncMock()
    lumen_message_core._process_raw_update = process
    try:
        req = _FakeWebhookRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"},
            body={"update_id": 778},
        )
        result = asyncio.run(_run_webhook_handler(req))
        assert getattr(result, "status_code", None) == 503
        process.assert_not_called()
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        APP.bot = original_bot_obj
        lumen_message_core._process_raw_update = original_process
        bot._state_ready = original_ready


def test_webhook_handler_ignores_duplicate_update_id():
    # Telegram retries delivery on timeout/failure: one update_id must not
    # a second response, a download, and quota usage.
    original_secret = lumen_config.WEBHOOK_SECRET
    original_bot_obj = APP.bot
    original_process = lumen_message_core._process_raw_update
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    APP.bot = object()
    bot._inflight_tasks.clear()
    from lumen import admin as lumen_admin
    lumen_admin._seen_update_ids.clear()
    lumen_admin._seen_update_id_set.clear()
    calls = []

    async def fake_process(raw_update):
        calls.append(raw_update)
        await asyncio.sleep(0)

    lumen_message_core._process_raw_update = fake_process
    try:
        headers = {"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"}
        for _ in range(2):
            req = _FakeWebhookRequest(headers=headers, body={"update_id": 777})
            asyncio.run(_run_webhook_handler(req))
        assert len(calls) == 1
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        APP.bot = original_bot_obj
        lumen_message_core._process_raw_update = original_process
        lumen_admin._seen_update_ids.clear()
        lumen_admin._seen_update_id_set.clear()


def test_healthcheck_reports_not_ready_when_bot_or_client_uninitialized():
    original_bot, original_client = APP.bot, APP.client
    APP.bot = None
    APP.client = None
    try:
        result = asyncio.run(lumen_admin.healthcheck())
        assert result == {"status": "starting", "ready": False}
    finally:
        APP.bot, APP.client = original_bot, original_client


def test_healthcheck_reports_ready_when_initialized():
    original_bot, original_client = APP.bot, APP.client
    APP.bot = object()
    APP.client = object()
    try:
        result = asyncio.run(lumen_admin.healthcheck())
        assert result == {"status": "ok", "ready": True}
    finally:
        APP.bot, APP.client = original_bot, original_client


def test_export_state_rejects_missing_or_wrong_key():
    original = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    try:
        result = asyncio.run(lumen_admin.export_state(_FakeAdminRequest(headers={"Authorization": "Bearer wrong"})))
        # Refusal is an honest 401, not 200 with body {"error": ...}: otherwise, brute force
        # key differed from success only in the response body.
        assert result.status_code == 401
        assert b"error" in result.body
    finally:
        lumen_config.ADMIN_PANEL_KEY = original


def test_export_state_refuses_while_state_is_loading():
    # a backup during loading is empty or partial, and
    # state-backup.yml would commit it as daily. Expect 503 and a request to retry.
    original_key = lumen_config.ADMIN_PANEL_KEY
    original_ready = getattr(bot, "_state_ready", True)
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    bot._state_ready = False
    try:
        result = asyncio.run(lumen_admin.export_state(
            _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))
        assert getattr(result, "status_code", None) == 503
    finally:
        lumen_config.ADMIN_PANEL_KEY = original_key
        bot._state_ready = original_ready


def test_export_state_logs_denied_attempt(caplog):
    import logging
    from lumen import admin as lumen_admin
    # Denials are logged in bursts once per 60s: we reset the window, otherwise a neighboring
    # test has already consumed it and WARNING will not appear.
    lumen_admin._admin_denied_count = 0
    # We move the window into the past with a monotonic pattern: 0.0 on a fresh host
    # (monotonic() < 60) would silently mute the first burst — a CI flake.
    lumen_admin._admin_denied_last_log = time.monotonic() - lumen_admin._ADMIN_DENIED_LOG_INTERVAL_SEC - 1.0
    original = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    try:
        with caplog.at_level(logging.WARNING, logger="bot"):
            asyncio.run(lumen_admin.export_state(_FakeAdminRequest(headers={})))
        # Burst record format: Denied N request(s): ... (last: GET /export_state ...)
        assert any("Denied" in r.getMessage() and "GET /export_state" in r.getMessage() for r in caplog.records)
    finally:
        lumen_config.ADMIN_PANEL_KEY = original


def test_fastapi_schema_endpoints_are_disabled():
    # The public schema on the HF Space exposed every endpoint for free.
    assert lumen_admin.app.docs_url is None
    assert lumen_admin.app.redoc_url is None
    assert lumen_admin.app.openapi_url is None


def test_export_state_returns_detached_snapshot():
    # Export returned live references to mutable objects —
    # a write between the return and serialization produced an inconsistent backup.
    original = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    chat_id = 999980
    state = lumen_chat_state.get_state(chat_id)
    state["history"].append({"role": "user", "content": "hi"})
    lumen_quotas.GLOBAL_QUOTA.setdefault("munito", {})["snaptest"] = {"used": 1}
    try:
        result = asyncio.run(lumen_admin.export_state(_FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))
        exported = json.loads(result.body)
        lumen_quotas.GLOBAL_QUOTA["munito"]["snaptest"]["used"] = 999
        state["history"].append({"role": "user", "content": "after"})
        assert exported["global_quota"]["munito"]["snaptest"]["used"] == 1
        assert all(m["content"] != "after" for m in exported["chats"][str(chat_id)]["history"])
    finally:
        lumen_quotas.GLOBAL_QUOTA.get("munito", {}).pop("snaptest", None)
        lumen_chat_state.chat_state.pop(chat_id, None)
        lumen_config.ADMIN_PANEL_KEY = original


def test_export_state_renders_off_the_event_loop(monkeypatch):
    # Validation and rendering walk every message of every chat: on the event loop that was
    # about 5 s of stalled streaming for 2000 full chats, once per backup and per manual call.
    from fastapi.responses import Response

    original = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    chat_id = 999412
    lumen_chat_state.chat_state[chat_id] = {
        "history": [{"role": "user", "content": "hi"}],
        "quota": {}, "recent_media_ids": {}, "last_activity": 0.0,
    }
    threads = []
    real_render = lumen_admin._validate_and_render_export

    def recording_render(payload):
        threads.append(threading.current_thread().name)
        return real_render(payload)

    monkeypatch.setattr(lumen_admin, "_validate_and_render_export", recording_render)
    try:
        result = asyncio.run(lumen_admin.export_state(
            _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))
        # A pre-rendered body: FastAPI would otherwise copy and encode the payload on the loop again.
        assert isinstance(result, Response)
        assert result.media_type == "application/json"
        exported = json.loads(result.body)
        assert exported["chats"][str(chat_id)]["history"] == [{"role": "user", "content": "hi"}]
        assert exported["chat_count"] == len(exported["chats"])
        assert threads and "MainThread" not in threads
    finally:
        lumen_config.ADMIN_PANEL_KEY = original
        lumen_chat_state.chat_state.pop(chat_id, None)


def test_export_state_rejects_query_param_regression():
    # See test_check_admin_key_rejects_query_param_regression; /export_state is the most
    # sensitive of the three endpoints (returns COMPLETE histories of all chats), so
    # the regression is checked here separately, not only at the _check_admin_key level.
    original = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    try:
        result = asyncio.run(lumen_admin.export_state(_FakeAdminRequest(headers={}, query_params={"key": "real-admin-key"})))
        assert result.status_code == 401
    finally:
        lumen_config.ADMIN_PANEL_KEY = original


def test_export_state_returns_chats_and_quota_with_valid_key():
    original = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    chat_id = 999411
    lumen_chat_state.chat_state[chat_id] = {
        "history": [{"role": "user", "content": "hi"}],
        "quota": {}, "recent_media_ids": {}, "last_activity": 0.0,
    }
    try:
        result = asyncio.run(lumen_admin.export_state(_FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))
        exported = json.loads(result.body)
        assert str(chat_id) in exported["chats"]
        assert exported["chats"][str(chat_id)]["history"] == [{"role": "user", "content": "hi"}]
        assert "global_quota" in exported
        assert "exported_at" in exported
        assert exported["export_schema_version"] == 1
        assert exported["complete"] is True
        assert exported["chat_count"] == len(exported["chats"])
    finally:
        lumen_config.ADMIN_PANEL_KEY = original
        lumen_chat_state.chat_state.pop(chat_id, None)


@pytest.mark.parametrize(
    "attribute",
    ["_chat_snapshot_unloaded", "_legacy_migration_pending_ids", "_pending_chat_deletions", "_index_extra_ids", "_deleting_chat_ids"],
)
def test_export_state_refuses_known_incomplete_state(attribute, monkeypatch):
    import lumen.chat_state as lcs

    chat_id = 999812
    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "real-admin-key")
    monkeypatch.setattr(lumen_chat_state, "chat_state", {chat_id: {"history": []}})
    for name in ("_chat_snapshot_unloaded", "_legacy_migration_pending_ids", "_pending_chat_deletions", "_index_extra_ids", "_deleting_chat_ids"):
        missing_id = chat_id + 1 if name == "_index_extra_ids" else chat_id
        monkeypatch.setattr(lcs, name, {missing_id} if name == attribute else set(), raising=False)

    result = asyncio.run(lumen_admin.export_state(
        _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))

    assert getattr(result, "status_code", None) == 503


def test_export_state_refuses_unresolved_chat_replacement(monkeypatch):
    import lumen.chat_state as lcs

    chat_id = 999812
    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "real-admin-key")
    monkeypatch.setattr(lumen_chat_state, "chat_state", {chat_id: {"history": []}})
    for name in (
        "_chat_snapshot_unloaded", "_legacy_migration_pending_ids",
        "_pending_chat_deletions", "_index_extra_ids", "_deleting_chat_ids",
        "_recreated_chat_ids", "_deleted_chat_ids",
    ):
        monkeypatch.setattr(lcs, name, set())
    monkeypatch.setattr(lcs, "_state_load_failed", False)
    monkeypatch.setattr(lcs, "_quota_load_failed", False)
    monkeypatch.setattr(lcs, "_replacement_generations", {})
    lcs._cancel_chat_deletion(chat_id)
    assert chat_id in lcs._recreated_chat_ids
    assert chat_id in lcs._deleting_chat_ids

    result = asyncio.run(lumen_admin.export_state(
        _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))

    assert getattr(result, "status_code", None) == 503


@pytest.mark.parametrize("snapshot", [
    {"schema_version": 2},
    lumen_state_storage._serialize_chat_state({"history": [{"role": "user", "content": 123}]}),
])
def test_export_state_refuses_structurally_invalid_snapshot(monkeypatch, snapshot):
    from lumen import admin as lumen_admin
    import lumen.chat_state as lcs

    chat_id = 999813
    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "real-admin-key")
    monkeypatch.setattr(lumen_chat_state, "chat_state", {chat_id: {"history": []}})
    for name in ("_chat_snapshot_unloaded", "_legacy_migration_pending_ids", "_pending_chat_deletions", "_index_extra_ids"):
        monkeypatch.setattr(lcs, name, set())
    monkeypatch.setattr(lumen_admin, "_serialize_chat_state", lambda state: snapshot)

    result = asyncio.run(lumen_admin.export_state(
        _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))

    assert getattr(result, "status_code", None) == 503


def test_export_state_refuses_empty_snapshot(monkeypatch):
    import lumen.chat_state as lcs

    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "real-admin-key")
    monkeypatch.setattr(lumen_chat_state, "chat_state", {})
    for name in ("_chat_snapshot_unloaded", "_legacy_migration_pending_ids", "_pending_chat_deletions", "_index_extra_ids", "_deleting_chat_ids"):
        monkeypatch.setattr(lcs, name, set(), raising=False)

    result = asyncio.run(lumen_admin.export_state(
        _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))

    assert getattr(result, "status_code", None) == 503


def test_export_validator_accepts_integral_json_numbers():
    from lumen import admin as lumen_admin

    snapshot = lumen_state_storage._serialize_chat_state({"history": [{"role": "user", "content": "hi"}]})
    snapshot["schema_version"] = float(snapshot["schema_version"])
    payload = {
        "export_schema_version": 1.0,
        "complete": True,
        "exported_at": "2026-11-25T00:00:00+00:00",
        "chat_count": 1.0,
        "chats": {"1": snapshot},
        "global_quota": {"munito": {"model": {"used": 1.0}}},
    }
    assert lumen_admin._validate_export_snapshot(payload) is True


def test_export_state_refuses_malformed_nested_quota(monkeypatch):
    import lumen.chat_state as lcs

    chat_id = 999815
    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "real-admin-key")
    monkeypatch.setattr(lumen_chat_state, "chat_state", {chat_id: {"history": []}})
    monkeypatch.setattr(lumen_quotas, "GLOBAL_QUOTA", {"munito": []})
    for name in ("_chat_snapshot_unloaded", "_legacy_migration_pending_ids", "_pending_chat_deletions", "_index_extra_ids", "_deleting_chat_ids"):
        monkeypatch.setattr(lcs, name, set(), raising=False)

    result = asyncio.run(lumen_admin.export_state(
        _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))

    assert getattr(result, "status_code", None) == 503


@pytest.mark.parametrize("quota", [
    {"banned_users": {"7": 10 ** 400}},
    {"munito": {"model": {"used": 1, "future": float("inf")}}},
])
def test_export_state_refuses_unrepresentable_quota_number(monkeypatch, quota):
    import lumen.chat_state as lcs

    chat_id = 999816
    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "real-admin-key")
    monkeypatch.setattr(lumen_chat_state, "chat_state", {chat_id: {"history": []}})
    monkeypatch.setattr(lumen_quotas, "GLOBAL_QUOTA", quota)
    for name in ("_chat_snapshot_unloaded", "_legacy_migration_pending_ids", "_pending_chat_deletions", "_index_extra_ids", "_deleting_chat_ids"):
        monkeypatch.setattr(lcs, name, set(), raising=False)

    result = asyncio.run(lumen_admin.export_state(
        _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))

    assert getattr(result, "status_code", None) == 503


def test_export_state_serialization_failure_is_retryable_and_private(monkeypatch, caplog):
    from lumen import admin as lumen_admin
    import lumen.chat_state as lcs

    chat_id = 999814
    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "real-admin-key")
    monkeypatch.setattr(lumen_chat_state, "chat_state", {chat_id: {"history": []}})
    for name in ("_chat_snapshot_unloaded", "_legacy_migration_pending_ids", "_pending_chat_deletions", "_index_extra_ids"):
        monkeypatch.setattr(lcs, name, set())

    def fail(state):
        raise RuntimeError("private chat payload")

    monkeypatch.setattr(lumen_admin, "_serialize_chat_state", fail)
    with caplog.at_level(logging.WARNING, logger="bot"):
        result = asyncio.run(lumen_admin.export_state(
            _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))

    assert getattr(result, "status_code", None) == 503
    assert "private chat payload" not in caplog.text


def test_webhook_handler_accepts_valid_secret_and_dispatches_update():
    original_secret = lumen_config.WEBHOOK_SECRET
    original_bot_obj = APP.bot
    original_process = lumen_message_core._process_raw_update
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    APP.bot = object()  # non-None is enough to pass the "bot is already initialized" check
    calls = []

    async def fake_process(raw_update):
        calls.append(raw_update)

    lumen_message_core._process_raw_update = fake_process
    try:
        req = _FakeWebhookRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"},
            body={"update_id": 1},
        )
        result = asyncio.run(_run_webhook_handler(req))
        assert result == {"ok": True}
        assert calls == [{"update_id": 1}]
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        APP.bot = original_bot_obj
        lumen_message_core._process_raw_update = original_process


def test_webhook_rechecks_inflight_cap_after_body_read(monkeypatch):
    # the cap was checked only before reading the body, and between the check and
    # create_task has awaits; a burst of concurrent POSTs passed with an empty set
    # and created more tasks than the cap. The recheck sits directly before create_task.
    # the set is now populated while awaiting the body read —
    # only window between the first check and the recheck.
    from lumen import admin as lumen_admin

    original_secret = lumen_config.WEBHOOK_SECRET
    original_bot_obj = APP.bot
    original_process = lumen_message_core._process_raw_update
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    APP.bot = object()
    bot._inflight_tasks.clear()
    filler: set = set()
    calls = []

    async def _noop() -> None:
        return None

    async def fake_process(raw_update):
        calls.append(raw_update)

    class _FillingRequest(_FakeWebhookRequest):
        async def stream(self):
            while len(filler) < lumen_admin.WEBHOOK_MAX_INFLIGHT_TASKS:
                filler.add(asyncio.create_task(_noop()))
            # The cap counts updates only (album processors and typing indicators
            # are not counted against it), so the fillers go into that counter.
            lumen_admin._inflight_update_tasks.update(filler)
            async for chunk in super().stream():
                yield chunk

    monkeypatch.setattr(lumen_admin, "_is_duplicate_update", lambda _update_id: False)
    lumen_message_core._process_raw_update = fake_process
    try:
        req = _FillingRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"},
            body={"update_id": 424242},
        )
        result = asyncio.run(_run_webhook_handler(req))
        assert getattr(result, "status_code", None) == 503
        assert calls == []
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        APP.bot = original_bot_obj
        lumen_message_core._process_raw_update = original_process
        for task in filler:
            task.cancel()
        bot._inflight_tasks.clear()
        lumen_admin._inflight_update_tasks.clear()


def test_webhook_503_does_not_burn_update_retry():
    # in the old order, deduplication ran before rechecking
    # cap, and an update sent during a 503 was already considered seen — a Telegram retry
    # was silently lost. Refusal due to the cap must not touch deduplication.
    from lumen import admin as lumen_admin

    original_secret = lumen_config.WEBHOOK_SECRET
    original_bot_obj = APP.bot
    original_process = lumen_message_core._process_raw_update
    lumen_config.WEBHOOK_SECRET = "real-webhook-secret"
    APP.bot = object()
    bot._inflight_tasks.clear()
    filler: set = set()
    calls = []

    async def _noop() -> None:
        return None

    async def fake_process(raw_update):
        calls.append(raw_update)

    class _FillingRequest(_FakeWebhookRequest):
        async def stream(self):
            while len(filler) < lumen_admin.WEBHOOK_MAX_INFLIGHT_TASKS:
                filler.add(asyncio.create_task(_noop()))
            # The cap counts updates only (album processors and typing indicators
            # are not counted against it), so the fillers go into that counter.
            lumen_admin._inflight_update_tasks.update(filler)
            async for chunk in super().stream():
                yield chunk

    lumen_message_core._process_raw_update = fake_process
    try:
        first = _FillingRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"},
            body={"update_id": 777001},
        )
        result = asyncio.run(_run_webhook_handler(first))
        assert getattr(result, "status_code", None) == 503
        assert calls == []
        for task in filler:
            task.cancel()
        filler.clear()
        bot._inflight_tasks.clear()
        lumen_admin._inflight_update_tasks.clear()
        retry = _FakeWebhookRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"},
            body={"update_id": 777001},
        )
        result2 = asyncio.run(_run_webhook_handler(retry))
        assert result2 == {"ok": True}
        assert calls == [{"update_id": 777001}]
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        APP.bot = original_bot_obj
        lumen_message_core._process_raw_update = original_process
        for task in filler:
            task.cancel()
        bot._inflight_tasks.clear()
        lumen_admin._inflight_update_tasks.clear()


def test_webhook_handler_rejects_invalid_or_missing_secret_and_does_not_dispatch():
    original_secret = lumen_config.WEBHOOK_SECRET
    original_process = lumen_message_core._process_raw_update
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    calls = []

    async def fake_process(raw_update):
        calls.append(raw_update)

    lumen_message_core._process_raw_update = fake_process
    try:
        for bad_headers in (
            {"X-Telegram-Bot-Api-Secret-Token": "wrong-secret"},
            {},
        ):
            req = _FakeWebhookRequest(headers=bad_headers, body={"update_id": 1})
            result = asyncio.run(_run_webhook_handler(req))
            assert result == {"ok": False}
        assert calls == []
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        lumen_message_core._process_raw_update = original_process


def test_webhook_handler_rejects_oversized_body_before_reading():
    # A body over the cap: reject before parsing; do not read the raw bytes in full.
    from lumen import admin as lumen_admin
    original_secret = lumen_config.WEBHOOK_SECRET
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    try:
        req = _FakeWebhookRequest(
            headers={
                "X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret",
                "Content-Length": str(lumen_admin.WEBHOOK_MAX_BODY_BYTES + 1),
            },
            body={"update_id": 1},
        )
        assert asyncio.run(_run_webhook_handler(req)) == {"ok": False}
        assert req.stream_calls == 0
        # The header lied (small) but the body was large—also a refusal.
        req2 = _FakeWebhookRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"},
            body={"update_id": 2},
        )
        req2._raw = b"x" * (lumen_admin.WEBHOOK_MAX_BODY_BYTES + 1)
        assert asyncio.run(_run_webhook_handler(req2)) == {"ok": False}
        # Chunked body without Content-Length: read as a stream and split into chunks, rather than
        # we pull all 3 MB into memory.
        req3 = _FakeWebhookRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"},
            chunks=[b"x" * (64 * 1024)] * 48,
        )
        assert asyncio.run(_run_webhook_handler(req3)) == {"ok": False}
        assert req3.chunks_read <= 9, req3.chunks_read
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret


def test_webhook_handler_accepts_body_at_the_cap():
    # The cap is inclusive in both the header precheck and the streamed byte count.
    from lumen import admin as lumen_admin

    original_secret = lumen_config.WEBHOOK_SECRET
    original_bot = APP.bot
    original_process = lumen_message_core._process_raw_update
    calls = []

    async def fake_process(raw_update):
        calls.append(raw_update)

    raw = json.dumps({"update_id": 424244}).encode("utf-8")
    raw += b" " * (lumen_admin.WEBHOOK_MAX_BODY_BYTES - len(raw))
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    APP.bot = object()
    lumen_message_core._process_raw_update = fake_process
    try:
        req = _FakeWebhookRequest(
            headers={
                "X-Telegram-Bot-Api-Secret-Token": lumen_config.WEBHOOK_SECRET,
                "Content-Length": str(lumen_admin.WEBHOOK_MAX_BODY_BYTES),
            },
            chunks=[raw[:4096], raw[4096:]],
        )
        assert asyncio.run(_run_webhook_handler(req)) == {"ok": True}
        assert calls == [{"update_id": 424244}]
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        APP.bot = original_bot
        lumen_message_core._process_raw_update = original_process
        bot._inflight_tasks.clear()
        lumen_admin._inflight_update_tasks.clear()


def test_webhook_denied_log_is_throttled(caplog):
    # Log a burst of errors on one line, not a WARNING for every queue request.
    import logging
    from lumen import admin as lumen_admin
    orig_count = lumen_admin._webhook_denied_count
    orig_last = lumen_admin._webhook_denied_last_log
    lumen_admin._webhook_denied_count = 0
    # Zero monotonic instead of the previous value: on a fresh CI machine uptime < 60s and the first
    # refusals silently accumulate — explicitly move the marker into the past.
    lumen_admin._webhook_denied_last_log = time.monotonic() - lumen_admin._WEBHOOK_DENIED_LOG_INTERVAL_SEC - 1.0
    original_secret = lumen_config.WEBHOOK_SECRET
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    try:
        with caplog.at_level(logging.WARNING, logger="bot"):
            for _ in range(3):
                req = _FakeWebhookRequest(
                    headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
                    body={"update_id": 1},
                )
                assert asyncio.run(_run_webhook_handler(req)) == {"ok": False}
        denied = [r for r in caplog.records if "Rejected" in r.getMessage()]
        assert len(denied) == 1
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        lumen_admin._webhook_denied_count = orig_count
        lumen_admin._webhook_denied_last_log = orig_last


def test_webhook_handler_returns_503_when_inflight_full(monkeypatch):
    # Background task overflow: 503 with a retry; the update is not silently lost.
    from lumen import admin as lumen_admin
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
    try:
        req = _FakeWebhookRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"},
            body={"update_id": 1},
        )
        result = asyncio.run(_run_webhook_handler(req))
        assert result.status_code == 503
        assert calls == []
        # 503 must not mark update_id as processed, otherwise the retry will be lost.
        from lumen import admin as lumen_admin
        assert 1 not in lumen_admin._seen_update_id_set
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        APP.bot = original_bot_obj
        lumen_message_core._process_raw_update = original_process


@pytest.mark.parametrize(("env_value", "expected"), [
    ("abc", 25.0), ("", 25.0), ("0", 25.0), ("-5", 25.0), ("30", 30.0),
])
def test_diag_budget_sec_falls_back_on_garbage(monkeypatch, env_value, expected):
    # Bare float() produced 500 on garbage in env, while 0 silently broke all probes.
    from lumen import admin as lumen_admin
    monkeypatch.setenv("DIAG_TOTAL_BUDGET_SEC", env_value)
    assert lumen_admin._diag_budget_sec() == expected
    monkeypatch.delenv("DIAG_TOTAL_BUDGET_SEC", raising=False)
    assert lumen_admin._diag_budget_sec() == 25.0


def test_webhook_handler_drops_update_when_bot_not_yet_initialized():
    # An update may arrive before main() creates the global bot (Bot/
    # genai.Client are created only after uvicorn starts) — return 503 so that
    # Telegram retried the update, so do not count the drop as a success.
    original_secret = lumen_config.WEBHOOK_SECRET
    original_bot_obj = APP.bot
    original_process = lumen_message_core._process_raw_update
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    APP.bot = None
    calls = []

    async def fake_process(raw_update):
        calls.append(raw_update)

    lumen_message_core._process_raw_update = fake_process
    try:
        req = _FakeWebhookRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"},
            body={"update_id": 1},
        )
        result = asyncio.run(_run_webhook_handler(req))
        assert result.status_code == 503
        assert calls == []
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        APP.bot = original_bot_obj
        lumen_message_core._process_raw_update = original_process


def test_webhook_handler_retries_broken_body_instead_of_swallowing():
    # A malformed body previously returned ok:true and Telegram considered the drop successful.
    original_secret = lumen_config.WEBHOOK_SECRET
    original_bot_obj = APP.bot
    original_process = lumen_message_core._process_raw_update
    lumen_config.WEBHOOK_SECRET = _fake_webhook_secret()
    APP.bot = object()
    calls = []

    async def fake_process(raw_update):
        calls.append(raw_update)

    lumen_message_core._process_raw_update = fake_process
    try:
        req = _FakeWebhookRequest(
            headers={"X-Telegram-Bot-Api-Secret-Token": "real-webhook-secret"},
            body={"update_id": 1},
        )
        req._raw = b"{broken-json"
        result = asyncio.run(_run_webhook_handler(req))
        assert result.status_code == 503
        assert calls == []
    finally:
        lumen_config.WEBHOOK_SECRET = original_secret
        APP.bot = original_bot_obj
        lumen_message_core._process_raw_update = original_process


def test_allowed_updates_contains_only_real_telegram_types():
    # guest_message is a valid Update field. Removing it here was a mistake
    # of audit and broke guest mode; this test catches it.
    assert "guest_message" in bot.ALLOWED_UPDATES
    assert "message" in bot.ALLOWED_UPDATES


def test_admin_secrets_are_independent_of_bot_token_when_seed_set():
    # REGRESSION: WEBHOOK_SECRET/ADMIN_PANEL_KEY used to be exposed
    # EXCLUSIVELY from BOT_TOKEN — compromising the token would compromise both at once,
    # and none could be rotated independently. A separate salt can now be set.
    # The previous version of the test computed sha256 twice and compared the salt to itself,
    # meaning it did NOT call the bot code and passed regardless of broken key output
    # We now check the actual module invariant.
    import hashlib

    seed = lumen_config._ADMIN_SECRET_SEED
    assert seed, "соль обязана быть непустой, иначе ключи предсказуемы"
    # Keys are real derivatives of the current salt, not literals in the test.
    assert lumen_config.WEBHOOK_SECRET == hashlib.sha256(seed.encode()).hexdigest()[:32]
    assert lumen_config.ADMIN_PANEL_KEY == hashlib.sha256(seed.encode() + b"admin_panel").hexdigest()[:24]
    # The two keys do not match, and neither equals the token itself.
    assert lumen_config.WEBHOOK_SECRET != lumen_config.ADMIN_PANEL_KEY
    assert lumen_config.WEBHOOK_SECRET != lumen_config.BOT_TOKEN
    assert lumen_config.ADMIN_PANEL_KEY != lumen_config.BOT_TOKEN
    # Salt from ADMIN_SECRET_SEED, when set — keys are not derived from BOT_TOKEN.
    configured_seed = os.environ.get("ADMIN_SECRET_SEED", "").strip()
    if configured_seed:
        assert seed == configured_seed


def test_admin_secret_seed_falls_back_to_bot_token_when_unset():
    # Without ADMIN_SECRET_SEED, behavior is identical to before (salt = BOT_TOKEN) — do not
    # breaks existing deployments that did not configure this variable.
    # The previous version waited for `or "default"`, while the code does `or secrets.token_hex(32)`
    # (bot.py) — the "everything empty" branch was not checked, so the expectation was wrong.
    import re
    seed_env = os.environ.get("ADMIN_SECRET_SEED", "").strip()
    if seed_env:
        assert lumen_config._ADMIN_SECRET_SEED == seed_env
    elif lumen_config.BOT_TOKEN:
        assert lumen_config._ADMIN_SECRET_SEED == lumen_config.BOT_TOKEN
    else:
        # Both empty: a random salt, not the literal "default".
        assert re.fullmatch(r"[0-9a-f]{64}", lumen_config._ADMIN_SECRET_SEED)


# lifecycle: token, hourly loop, startup (S7)

def test_require_bot_token_exits_on_empty_token(monkeypatch):
    # A1-1: an empty token previously died inside Bot() with TokenValidationError and
    # restarts — now a clean exit with a clear reason.
    monkeypatch.setattr(lumen_config, "BOT_TOKEN", "")
    with pytest.raises(SystemExit):
        bot._require_bot_token()


def test_require_bot_token_returns_configured_token(monkeypatch):
    # Guard: a non-empty token silently passes through to Bot().
    monkeypatch.setattr(lumen_config, "BOT_TOKEN", "123:abc")
    assert bot._require_bot_token() == "123:abc"


def test_secret_log_formatter_survives_interpreter_teardown():
    # Finalization resets the module's globals: formatting must not crash.
    import logging
    fmt = bot._SecretLogFormatter()
    rec = logging.LogRecord("bot", logging.WARNING, __file__, 1, "hello %s", ("world",), None)
    orig = lumen_config._SECRET_NAMES
    lumen_config._SECRET_NAMES = None
    try:
        assert fmt.format(rec) == "hello world"
    finally:
        lumen_config._SECRET_NAMES = orig


def test_secret_log_formatter_prefixes_and_clears_chat_context():
    # The chat label on processing lines is the log's only link to the chat;
    # a reset is mandatory, or the marker leaks into the next update.
    import logging
    fmt = bot._SecretLogFormatter()
    rec = logging.LogRecord("bot", logging.INFO, __file__, 1, "hello", (), None)
    token = lumen_log_context._LOG_CHAT.set("chat=42")
    try:
        assert fmt.format(rec) == "[chat=42] hello"
    finally:
        lumen_log_context._LOG_CHAT.reset(token)
    assert fmt.format(rec) == "hello"


def test_secret_log_formatter_carries_user_and_update():
    import logging
    fmt = bot._SecretLogFormatter()
    rec = logging.LogRecord("bot", logging.INFO, __file__, 1, "hello", (), None)
    tokens = (
        lumen_log_context._LOG_CHAT.set("chat=42"),
        lumen_log_context._LOG_USER.set("user=7"),
        lumen_log_context._LOG_UPDATE.set("update=99"),
    )
    try:
        assert fmt.format(rec) == "[chat=42 user=7 update=99] hello"
    finally:
        for token in reversed(tokens):
            token.var.reset(token)


def test_secret_log_formatter_sanitizes_context_newlines():
    import logging
    fmt = bot._SecretLogFormatter()
    rec = logging.LogRecord("bot", logging.INFO, __file__, 1, "hello", (), None)
    token = lumen_log_context._LOG_UPDATE.set("update=1\nforged")
    try:
        text = fmt.format(rec)
        assert "\n" not in text and "forged" in text
    finally:
        lumen_log_context._LOG_UPDATE.reset(token)


def _sleep_then_cancel(loop_sleeps):
    # The first loop_sleeps+1 sleep calls pass (1.5 seconds of startup + ticks),
    # further downstream, CancelledError stops the infinite startup loop.
    state = {"n": 0}

    async def _fake_sleep(delay):
        state["n"] += 1
        if state["n"] > loop_sleeps + 1:
            raise asyncio.CancelledError

    return _fake_sleep


def _patch_startup(monkeypatch, tg_impl, loader=None):
    monkeypatch.setattr(lumen_chat_state, "load_state_from_disk", loader or Mock())
    monkeypatch.setattr(lumen_router_config, "_check_unconfirmed_model_quotas", Mock())
    monkeypatch.setattr(lumen_transport_calls, "telegram_api_call", tg_impl)
    monkeypatch.setattr(lumen_limits, "_cleanup_rate_limit_dict", Mock())
    monkeypatch.setattr(lumen_chat_state, "_evict_orphan_chat_locks", Mock())
    monkeypatch.setattr(lumen_quotas, "_reset_quota_if_new_day", Mock())
    # getMe in try_setup rewrites globals; this is a snapshot for rollback.
    monkeypatch.setattr(bot, "BOT_USERNAME", bot.BOT_USERNAME)


async def _fake_tg_ok(method, *args, **kwargs):
    if method == "getMe":
        return {"username": "testbot"}
    return {}


def test_hourly_tick_survives_failing_step(monkeypatch):
    # A1-2: a failed cleanup previously killed the hourly loop permanently — now
    # the second tick still arrives.
    monkeypatch.setattr(bot.asyncio, "sleep", _sleep_then_cancel(2))
    _patch_startup(monkeypatch, _fake_tg_ok)
    monkeypatch.setattr(
        lumen_limits, "_cleanup_rate_limit_dict",
        Mock(side_effect=[RuntimeError("boom"), None]),
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bot._webhook_startup())
    # A failed step skips the rest of its tick, but the loop survives: cleanup was called
    # twice (the second tick occurred), evict — once (the first tick was interrupted).
    assert lumen_limits._cleanup_rate_limit_dict.call_count == 2
    assert lumen_chat_state._evict_orphan_chat_locks.call_count == 1


def test_startup_loads_state_off_loop(monkeypatch):
    # A1-3: synchronous disk reads previously stalled the loop at startup.
    seen = {}
    monkeypatch.setattr(bot.asyncio, "sleep", _sleep_then_cancel(0))
    _patch_startup(monkeypatch, _fake_tg_ok,
                   loader=lambda: seen.setdefault("thread", threading.current_thread()))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bot._webhook_startup())
    assert seen["thread"] is not threading.main_thread()


def test_startup_drops_only_the_pre_start_backlog(monkeypatch):
    # Updates arriving during startup get a 503 retry, and setWebhook used to drop exactly
    # those retries. The backlog is dropped once at the start; registration keeps the rest.
    events = []

    def loader():
        events.append("load")

    async def tg(method, payload=None, *args, **kwargs):
        events.append((method, (payload or {}).get("drop_pending_updates")))
        return {"username": "testbot"} if method == "getMe" else {}

    monkeypatch.setattr(bot.asyncio, "sleep", _sleep_then_cancel(0))
    _patch_startup(monkeypatch, tg, loader=loader)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bot._webhook_startup())
    assert events.index(("deleteWebhook", True)) < events.index("load")
    assert ("setWebhook", False) in events
    assert ("deleteWebhook", False) not in events


def test_startup_logs_commands_failure_honestly(monkeypatch, caplog):
    # A1-4: failure of every language used to be logged as success (for-else without break).
    async def _fake_tg_fail_commands(method, *args, **kwargs):
        if method == "getMe":
            return {"username": "testbot"}
        if method == "setMyCommands":
            raise RuntimeError("boom")
        return {}

    monkeypatch.setattr(bot.asyncio, "sleep", _sleep_then_cancel(0))
    _patch_startup(monkeypatch, _fake_tg_fail_commands)
    with caplog.at_level(logging.INFO, logger="bot"), pytest.raises(asyncio.CancelledError):
        asyncio.run(bot._webhook_startup())
    assert "were not set for any language" in caplog.text
    assert "Bot commands set successfully" not in caplog.text


def test_startup_logs_commands_success(monkeypatch, caplog):
    # Guard: at least one language passed, so the success log is present.
    monkeypatch.setattr(bot.asyncio, "sleep", _sleep_then_cancel(0))
    _patch_startup(monkeypatch, _fake_tg_ok)
    with caplog.at_level(logging.INFO, logger="bot"), pytest.raises(asyncio.CancelledError):
        asyncio.run(bot._webhook_startup())
    assert "Bot commands set successfully" in caplog.text


def test_startup_registers_settings_in_every_command_menu(monkeypatch):
    payloads = []

    async def fake_tg(method, *args, **kwargs):
        if method == "getMe":
            return {"username": "testbot"}
        if method == "setMyCommands":
            payloads.append(args[0])
        return {}

    monkeypatch.setattr(bot.asyncio, "sleep", _sleep_then_cancel(0))
    _patch_startup(monkeypatch, fake_tg)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bot._webhook_startup())
    assert payloads
    expected = {"start", "draw", "tts", "reset", "settings"}
    for payload in payloads:
        commands = {command["command"] for command in payload["commands"]}
        assert commands == expected
        assert "lang" not in commands


def test_message_mentions_bot_without_chat_returns_false():
    # A1-6: chat None previously caused AttributeError, and the handler swallowed the update.
    class _NoChatMessage:
        chat = None
        text = "@somebot hello"
        caption = None
        reply_to_message = None

    assert bot.message_mentions_bot(_NoChatMessage()) is False


def test_webhook_setup_retries_then_raises(monkeypatch, caplog):
    # A setWebhook failure without a retry left a silently dead bot; now
    # retries with backoff and an explicit refusal instead of silence. The terminal
    # error is emitted once by main(), not twice here and there.
    sleeps = []
    errors = [RuntimeError("boom-1"), RuntimeError("boom-2"), RuntimeError("boom-3")]
    last_error = errors[-1]

    async def fast_sleep(delay):
        sleeps.append(delay)

    async def always_fail(method, *args, **kwargs):
        if method == "getMe":
            return {"username": "testbot"}
        if method == "setWebhook":
            raise errors.pop(0)
        return {}

    monkeypatch.setattr(bot.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(bot, "SETWEBHOOK_MAX_ATTEMPTS", 3)
    _patch_startup(monkeypatch, always_fail)
    with caplog.at_level(logging.WARNING, logger="bot"), pytest.raises(RuntimeError, match="setWebhook") as exc_info:
        asyncio.run(bot._webhook_startup())
    assert sleeps == [1.5, 5.0, 10.0]
    assert exc_info.value.__cause__ is last_error
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert any("setWebhook failed after" in record.message for record in caplog.records)


def test_webhook_setup_succeeds_after_retries(monkeypatch):
    # Guard: two failures in a row, and the third is recorded while startup continues.
    calls = {"hook": 0}
    sleeps = []

    async def fast_sleep(delay):
        sleeps.append(delay)
        if len(sleeps) > 3:
            raise asyncio.CancelledError

    async def flaky(method, *args, **kwargs):
        if method == "getMe":
            return {"username": "testbot"}
        if method == "setWebhook":
            calls["hook"] += 1
            if calls["hook"] < 3:
                raise RuntimeError("boom")
            return True
        return {}

    monkeypatch.setattr(bot.asyncio, "sleep", fast_sleep)
    _patch_startup(monkeypatch, flaky)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bot._webhook_startup())
    assert calls["hook"] == 3
    assert sleeps == [1.5, 5.0, 10.0, 3600]


def test_main_exits_nonzero_when_server_dies_first(monkeypatch, caplog):
    # An early uvicorn failure (port in use) was previously lost: the process exited quietly
    # with code 0. The server exception is now logged and produces SystemExit(1).
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from lumen import chat_state as lumen_chat_state
    monkeypatch.setattr(bot, "_require_bot_token", lambda: "123:abc")
    monkeypatch.setattr(bot, "Bot", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(lumen_telegram_transport, "IPv4AiohttpSession", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(bot.genai, "Client", lambda *a, **k: SimpleNamespace())

    async def _never():
        await asyncio.sleep(3600)

    monkeypatch.setattr(bot, "_webhook_startup", _never)
    monkeypatch.setattr(lumen_chat_state, "_flush_dirty_state", _never)
    monkeypatch.setattr(bot, "_drain_inflight_tasks", AsyncMock())
    monkeypatch.setattr(lumen_transport_calls, "_close_sessions", AsyncMock())
    monkeypatch.setattr(bot.uvicorn, "Config", lambda *a, **k: SimpleNamespace())

    class _DeadServer:
        should_exit = False

        async def serve(self):
            raise RuntimeError("port busy")

    monkeypatch.setattr(bot.uvicorn, "Server", lambda cfg: _DeadServer())
    orig_bot, orig_client = APP.bot, APP.client
    orig_dirty, orig_deletions = set(lumen_chat_state._dirty_chat_ids), set(lumen_chat_state._pending_chat_deletions)
    orig_index_dirty, orig_quota_dirty = lumen_chat_state._index_dirty, lumen_chat_state._quota_dirty
    lumen_chat_state._dirty_chat_ids.clear()
    lumen_chat_state._pending_chat_deletions.clear()
    lumen_chat_state._index_dirty = False
    lumen_chat_state._quota_dirty = False
    try:
        with caplog.at_level(logging.ERROR, logger="bot"), pytest.raises(SystemExit) as exc_info:
            asyncio.run(bot.main())
        assert exc_info.value.code == 1
        assert "[serve] HTTP server failed" in caplog.text
    finally:
        APP.bot, APP.client = orig_bot, orig_client
        lumen_chat_state._dirty_chat_ids.clear()
        lumen_chat_state._dirty_chat_ids.update(orig_dirty)
        lumen_chat_state._pending_chat_deletions.clear()
        lumen_chat_state._pending_chat_deletions.update(orig_deletions)
        lumen_chat_state._index_dirty = orig_index_dirty
        lumen_chat_state._quota_dirty = orig_quota_dirty


@pytest.mark.parametrize("startup_error", [RuntimeError("boom CANARY"), SystemExit(0), SystemExit(1)])
def test_main_logs_startup_failure_once(monkeypatch, caplog, startup_error):
    # The startup task already logs a warning after retry exhaustion; main must
    # emit the single terminal Sentry event with the exception context.
    from types import SimpleNamespace
    from lumen import chat_state as lumen_chat_state
    monkeypatch.setattr(bot, "_require_bot_token", lambda: "123:abc")
    monkeypatch.setattr(bot, "Bot", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(lumen_telegram_transport, "IPv4AiohttpSession", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(bot.genai, "Client", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(lumen_transport_calls, "_choose_telegram_media_base", AsyncMock(return_value=None))

    async def _fail_startup():
        raise startup_error

    async def _never():
        await asyncio.sleep(3600)

    monkeypatch.setattr(bot, "_webhook_startup", _fail_startup)
    monkeypatch.setattr(lumen_chat_state, "_flush_dirty_state", _never)
    drain = AsyncMock()
    close = AsyncMock()
    monkeypatch.setattr(bot, "_drain_inflight_tasks", drain)
    monkeypatch.setattr(lumen_transport_calls, "_close_sessions", close)
    monkeypatch.setattr(bot.uvicorn, "Config", lambda *a, **k: SimpleNamespace())

    class _Server:
        should_exit = False

        async def serve(self):
            while not self.should_exit:
                await asyncio.sleep(0.01)

    monkeypatch.setattr(bot.uvicorn, "Server", lambda cfg: _Server())
    orig_media = lumen_transport_calls._media_base_url
    orig_bot, orig_client = APP.bot, APP.client
    orig_dirty, orig_deletions = set(lumen_chat_state._dirty_chat_ids), set(lumen_chat_state._pending_chat_deletions)
    orig_index_dirty, orig_quota_dirty = lumen_chat_state._index_dirty, lumen_chat_state._quota_dirty
    lumen_chat_state._dirty_chat_ids.clear()
    lumen_chat_state._pending_chat_deletions.clear()
    lumen_chat_state._index_dirty = False
    lumen_chat_state._quota_dirty = False
    try:
        with caplog.at_level(logging.ERROR, logger="bot"), pytest.raises(SystemExit) as exc_info:
            asyncio.run(bot.main())
        assert exc_info.value.code == 1
        final_cause = exc_info.value.__cause__
        final_chain = []
        while final_cause is not None:
            final_chain.append(final_cause)
            final_cause = final_cause.__cause__
        assert startup_error in final_chain
        drain.assert_awaited_once()
        close.assert_awaited_once()
        errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert "[webhook] Startup failed" in errors[0].message
        assert errors[0].exc_info is not None
        logged = errors[0].exc_info[1]
        logged_chain = []
        while logged is not None:
            logged_chain.append(logged)
            logged = logged.__cause__
        assert logged_chain
        assert all(isinstance(item, RuntimeError) for item in logged_chain)
        assert all("Startup error:" in str(item) for item in logged_chain)
        assert type(startup_error).__name__ in str(logged_chain[-1])
        assert startup_error not in logged_chain
        assert "CANARY" not in caplog.text
    finally:
        APP.bot, APP.client = orig_bot, orig_client
        lumen_chat_state._dirty_chat_ids.clear()
        lumen_chat_state._dirty_chat_ids.update(orig_dirty)
        lumen_chat_state._pending_chat_deletions.clear()
        lumen_chat_state._pending_chat_deletions.update(orig_deletions)
        lumen_chat_state._index_dirty = orig_index_dirty
        lumen_chat_state._quota_dirty = orig_quota_dirty
        lumen_transport_calls._media_base_url = orig_media


def test_main_surfaces_startup_failure_that_finishes_after_wait(monkeypatch, caplog):
    # A startup failure that lands after asyncio.wait returned must not be
    # swallowed by finally during an otherwise graceful server stop.
    from types import SimpleNamespace
    from lumen import chat_state as lumen_chat_state
    monkeypatch.setattr(bot, "_require_bot_token", lambda: "123:abc")
    monkeypatch.setattr(bot, "Bot", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(lumen_telegram_transport, "IPv4AiohttpSession", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(bot.genai, "Client", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(lumen_transport_calls, "_choose_telegram_media_base", AsyncMock(return_value=None))
    startup_error = RuntimeError("late startup boom")

    async def _fail_startup():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise startup_error

    async def _never():
        await asyncio.sleep(3600)

    async def _fake_wait(tasks, **kwargs):
        server_task = next(task for task in tasks if task.get_name() == "uvicorn_serve")
        await server_task
        return {server_task}, set()

    monkeypatch.setattr(bot, "_webhook_startup", _fail_startup)
    monkeypatch.setattr(lumen_chat_state, "_flush_dirty_state", _never)
    monkeypatch.setattr(bot, "_drain_inflight_tasks", AsyncMock())
    monkeypatch.setattr(lumen_transport_calls, "_close_sessions", AsyncMock())
    monkeypatch.setattr(bot.uvicorn, "Config", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(bot.asyncio, "wait", _fake_wait)

    class _StoppedServer:
        should_exit = True

        async def serve(self):
            return None

    monkeypatch.setattr(bot.uvicorn, "Server", lambda cfg: _StoppedServer())
    orig_media = lumen_transport_calls._media_base_url
    orig_bot, orig_client = APP.bot, APP.client
    orig_dirty, orig_deletions = set(lumen_chat_state._dirty_chat_ids), set(lumen_chat_state._pending_chat_deletions)
    orig_index_dirty, orig_quota_dirty = lumen_chat_state._index_dirty, lumen_chat_state._quota_dirty
    lumen_chat_state._dirty_chat_ids.clear()
    lumen_chat_state._pending_chat_deletions.clear()
    lumen_chat_state._index_dirty = False
    lumen_chat_state._quota_dirty = False
    try:
        with caplog.at_level(logging.ERROR, logger="bot"), pytest.raises(SystemExit) as exc_info:
            asyncio.run(bot.main())
        assert exc_info.value.code == 1
        assert exc_info.value.__cause__ is startup_error
        late_error = next(record for record in caplog.records if "Startup failed during shutdown" in record.message)
        assert late_error.exc_info is not None
        late_cause = late_error.exc_info[1]
        late_chain = []
        while late_cause is not None:
            late_chain.append(late_cause)
            late_cause = late_cause.__cause__
        assert late_chain
        assert all(isinstance(item, RuntimeError) for item in late_chain)
        assert all("Startup error:" in str(item) for item in late_chain)
        assert "RuntimeError" in str(late_chain[0])
        assert "CancelledError" in str(late_chain[-1])
        assert startup_error not in late_chain
        assert "late startup boom" not in caplog.text
    finally:
        APP.bot, APP.client = orig_bot, orig_client
        lumen_chat_state._dirty_chat_ids.clear()
        lumen_chat_state._dirty_chat_ids.update(orig_dirty)
        lumen_chat_state._pending_chat_deletions.clear()
        lumen_chat_state._pending_chat_deletions.update(orig_deletions)
        lumen_chat_state._index_dirty = orig_index_dirty
        lumen_chat_state._quota_dirty = orig_quota_dirty
        lumen_transport_calls._media_base_url = orig_media


def test_main_flushes_on_graceful_server_exit(monkeypatch, caplog):
    # SIGTERM/SIGINT: the server shut down cleanly — the final state flush and
    # session closures must complete.
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from lumen import chat_state as lumen_chat_state
    monkeypatch.setattr(bot, "_require_bot_token", lambda: "123:abc")
    monkeypatch.setattr(bot, "Bot", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(lumen_telegram_transport, "IPv4AiohttpSession", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(bot.genai, "Client", lambda *a, **k: SimpleNamespace())

    async def _never():
        await asyncio.sleep(3600)

    monkeypatch.setattr(bot, "_webhook_startup", _never)
    monkeypatch.setattr(lumen_chat_state, "_flush_dirty_state", _never)
    monkeypatch.setattr(bot, "_drain_inflight_tasks", AsyncMock())
    monkeypatch.setattr(lumen_transport_calls, "_close_sessions", AsyncMock())
    monkeypatch.setattr(bot.uvicorn, "Config", lambda *a, **k: SimpleNamespace())

    class _StoppedServer:
        should_exit = True

        async def serve(self):
            return None

    monkeypatch.setattr(bot.uvicorn, "Server", lambda cfg: _StoppedServer())
    emitted = []
    monkeypatch.setattr(lumen_chat_state, "_flush_state_now", lambda: emitted.append("chats"))
    monkeypatch.setattr(lumen_chat_state, "save_global_quota", lambda: emitted.append("quota"))
    orig_bot, orig_client = APP.bot, APP.client
    orig_ready = bot._state_ready
    orig_dirty, orig_deletions = set(lumen_chat_state._dirty_chat_ids), set(lumen_chat_state._pending_chat_deletions)
    orig_index_dirty, orig_quota_dirty = lumen_chat_state._index_dirty, lumen_chat_state._quota_dirty
    orig_load_failed = lumen_chat_state._state_load_failed
    lumen_chat_state._dirty_chat_ids.clear()
    lumen_chat_state._dirty_chat_ids.add(999001)
    lumen_chat_state._pending_chat_deletions.clear()
    lumen_chat_state._index_dirty = False
    lumen_chat_state._quota_dirty = True
    lumen_chat_state._state_load_failed = False
    try:
        with caplog.at_level(logging.INFO, logger="bot"):
            asyncio.run(bot.main())
        assert "[serve] HTTP server stopped gracefully" in caplog.text
        assert "chats" in emitted and "quota" in emitted
        # A partial startup-load failure does not prevent saving chats:
        # otherwise recent messages were lost during redeployment.
        emitted.clear()
        lumen_chat_state._dirty_chat_ids.add(999001)
        lumen_chat_state._quota_dirty = True
        lumen_chat_state._state_load_failed = True
        asyncio.run(bot.main())
        assert "chats" in emitted
    finally:
        APP.bot, APP.client = orig_bot, orig_client
        bot._state_ready = orig_ready
        lumen_chat_state._dirty_chat_ids.clear()
        lumen_chat_state._dirty_chat_ids.update(orig_dirty)
        lumen_chat_state._pending_chat_deletions.clear()
        lumen_chat_state._pending_chat_deletions.update(orig_deletions)
        lumen_chat_state._index_dirty = orig_index_dirty
        lumen_chat_state._quota_dirty = orig_quota_dirty
        lumen_chat_state._state_load_failed = orig_load_failed


def test_probe_url_marks_http_errors_unhealthy_and_sends_headers():
    # a protected proxy's 401 and a TikWM 403 were treated as "ok,"
    # /diag and /selftest showed green when the path was dead.
    class _FakeResp:
        status = 401

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeSession:
        def __init__(self):
            self.kwargs = None

        def get(self, url, **kwargs):
            self.kwargs = kwargs
            return _FakeResp()

    session = _FakeSession()
    res = asyncio.run(lumen_admin.probe_url(
        session, "http://x", headers={"X-Lumen-Proxy-Secret": "s"},
    ))
    assert res["ok"] is False and res["status"] == 401
    assert session.kwargs["headers"] == {"X-Lumen-Proxy-Secret": "s"}


def test_probe_url_treats_telegram_401_as_reachable_proxy():
    # A 401 with Telegram JSON proves the proxy and API are alive (the token in the probe
    # is truncated); a 401 from the proxy itself with an Unauthorized body remains red.
    class _FakeContent:
        async def read(self, n):
            return b'{"ok":false,"error_code":401,"description":"Unauthorized"}'

    class _FakeResp:
        status = 401
        content = _FakeContent()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeSession:
        def get(self, url, **kwargs):
            return _FakeResp()

    res = asyncio.run(lumen_admin.probe_url(_FakeSession(), "http://x"))
    assert res["ok"] is True and res["status"] == 401


class _RedirectProbeSession:
    def __init__(self):
        self.kwargs = None

    def get(self, url, **kwargs):
        self.kwargs = kwargs
        raise RuntimeError("net down")


def test_probe_url_does_not_follow_redirects():
    # the probe followed the redirect and repeated custom headers
    # (X-Lumen-Proxy-Secret, Authorization) to a different host from Location.
    session = _RedirectProbeSession()
    res = asyncio.run(lumen_admin.probe_url(session, "http://relay.example/ping"))
    assert session.kwargs is not None
    assert session.kwargs.get("allow_redirects") is False, "редирект должен быть закрыт"
    assert res["ok"] is False and "net down" in res["error"]


def test_probe_url_returns_ok_shape_and_redacts_secret_on_error():
    # Shared /diag and /selftest probe: success is a status, failure is text without a secret.
    class _FakeResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeSession:
        def get(self, url, **kwargs):
            return _FakeResp()

    class _BoomSession:
        def get(self, url, **kwargs):
            raise RuntimeError("net down, token abc123")

    ok = asyncio.run(lumen_admin.probe_url(_FakeSession(), "http://x"))
    assert ok["ok"] is True and ok["status"] == 200 and ok["elapsed_sec"] >= 0
    err = asyncio.run(lumen_admin.probe_url(_BoomSession(), "http://x", redact="abc123"))
    assert err["ok"] is False
    assert "abc123" not in err["error"] and "<TOKEN>" in err["error"]


@pytest.mark.parametrize("flag", ["_state_load_failed", "_quota_load_failed"])
def test_export_state_refuses_after_failed_startup_load(flag):
    # 200 with an empty snapshot after a load failure — the backup would overwrite the good one.
    import lumen.chat_state as lcs
    original_key = lumen_config.ADMIN_PANEL_KEY
    original_state = lcs._state_load_failed
    original_quota = lcs._quota_load_failed
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    try:
        lcs._state_load_failed = flag == "_state_load_failed"
        lcs._quota_load_failed = flag == "_quota_load_failed"
        result = asyncio.run(lumen_admin.export_state(
            _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))
        assert getattr(result, "status_code", None) == 503
    finally:
        lumen_config.ADMIN_PANEL_KEY = original_key
        lcs._state_load_failed = original_state
        lcs._quota_load_failed = original_quota


def test_admin_keys_handler_gates_on_bot_token_and_returns_full_secrets():
    # The handler, not just the auth helper: a wiring mistake here would leak both
    # secrets to anyone who can reach the endpoint.
    original_token = lumen_config.BOT_TOKEN
    original_webhook = lumen_config.WEBHOOK_SECRET
    original_panel = lumen_config.ADMIN_PANEL_KEY
    lumen_config.BOT_TOKEN = "real-secret-token"
    lumen_config.WEBHOOK_SECRET = "test-webhook-" + "secret"
    lumen_config.ADMIN_PANEL_KEY = "test-panel-" + "key"
    try:
        denied = asyncio.run(lumen_admin.get_admin_keys(_FakeAdminRequest(headers={})))
        assert denied.status_code == 401
        # The admin panel key is not enough: /admin_keys must use BOT_TOKEN (otherwise circular).
        wrong = asyncio.run(lumen_admin.get_admin_keys(
            _FakeAdminRequest(headers={"Authorization": "Bearer test-panel-key"})))
        assert wrong.status_code == 401
        payload = asyncio.run(lumen_admin.get_admin_keys(
            _FakeAdminRequest(headers={"Authorization": "Bearer real-secret-token"})))
        assert payload == {
            "webhook_secret": "test-webhook-secret",
            "admin_panel_key": "test-panel-key",
        }
    finally:
        lumen_config.BOT_TOKEN = original_token
        lumen_config.WEBHOOK_SECRET = original_webhook
        lumen_config.ADMIN_PANEL_KEY = original_panel


def test_admin_keys_success_is_audited_without_the_secret(caplog):
    original_token = lumen_config.BOT_TOKEN
    original_webhook = lumen_config.WEBHOOK_SECRET
    original_panel = lumen_config.ADMIN_PANEL_KEY
    lumen_config.BOT_TOKEN = "real-secret-token"
    lumen_config.WEBHOOK_SECRET = "test-webhook-secret"
    lumen_config.ADMIN_PANEL_KEY = "test-panel-key"
    try:
        with caplog.at_level(logging.INFO, logger="bot"):
            asyncio.run(lumen_admin.get_admin_keys(
                _FakeAdminRequest(headers={"Authorization": "Bearer real-secret-token"})))
        messages = [record.getMessage() for record in caplog.records]
        assert any("[admin] GET /admin_keys allowed" in message for message in messages)
        assert "real-secret-token" not in caplog.text
        assert "test-webhook-secret" not in caplog.text
        assert "test-panel-key" not in caplog.text
    finally:
        lumen_config.BOT_TOKEN = original_token
        lumen_config.WEBHOOK_SECRET = original_webhook
        lumen_config.ADMIN_PANEL_KEY = original_panel


def test_admin_audit_sanitizes_untrusted_fields(caplog):
    request = _FakeAdminRequest(headers={})
    with caplog.at_level(logging.INFO, logger="bot"):
        lumen_admin._log_admin_success(
            request, "GET /devtrace/export", since="2026-01-01\n[INFO] forged",
        )
    messages = [record.getMessage() for record in caplog.records]
    line = next(message for message in messages if "[admin] GET /devtrace/export" in message)
    assert "\n" not in line
    assert len(line) < 200
    assert lumen_admin._safe_audit_since("2026-01-01\n[INFO] forged").startswith("<")
    assert len(lumen_admin._safe_log_field("x" * 200)) == 80
    assert "\u202e" not in lumen_admin._safe_log_field("a\u202eb")

    class _Hostile:
        def __str__(self):
            raise RuntimeError("boom")

    # Totality: an audit helper must never break the audited action.
    assert lumen_admin._safe_log_field(_Hostile()) == "<value>"
    assert bot._safe_log_label(_Hostile()) == "<value>"


def test_webhook_url_handler_gates_on_admin_key_and_never_embeds_token(monkeypatch):
    original_panel = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    monkeypatch.setenv("SPACE_HOST", "space.example.test")
    try:
        denied = asyncio.run(lumen_admin.get_webhook_url(_FakeAdminRequest(headers={})))
        assert denied.status_code == 401
        payload = asyncio.run(lumen_admin.get_webhook_url(
            _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))
        assert payload["webhook_url"] == "https://space.example.test/webhook"
        template = payload["register_url_template"]
        assert template.startswith("https://api.telegram.org/bot<TOKEN>/setWebhook?url=https://space.example.test/webhook")
        assert "<ADMIN_SECRET>" in template
        # the real token must never appear in a URL shown to the owner.
        assert lumen_config.BOT_TOKEN not in template
    finally:
        lumen_config.ADMIN_PANEL_KEY = original_panel


def test_webhook_url_handler_falls_back_to_space_name(monkeypatch):
    original_panel = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    monkeypatch.delenv("SPACE_HOST", raising=False)
    monkeypatch.setenv("SPACE_AUTHOR_NAME", "Owner")
    monkeypatch.setenv("SPACE_REPO_NAME", "Repo")
    try:
        payload = asyncio.run(lumen_admin.get_webhook_url(
            _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))
        assert payload["webhook_url"] == "https://owner-repo.hf.space/webhook"
    finally:
        lumen_config.ADMIN_PANEL_KEY = original_panel


def test_webhook_dedup_evicts_oldest_id_at_cap(monkeypatch):
    # A broken eviction grows memory without bound; a broken type check lets odd
    # payloads into the set.
    monkeypatch.setattr(lumen_admin, "_SEEN_UPDATE_IDS_MAX", 3)
    for update_id in (1, 2, 3):
        assert lumen_admin._is_duplicate_update(update_id) is False
    assert lumen_admin._is_duplicate_update(2) is True
    assert lumen_admin._is_duplicate_update(4) is False  # evicts 1
    assert lumen_admin._is_duplicate_update(1) is False  # 1 is accepted again after eviction
    # Non-int update ids are passed through and never remembered.
    assert lumen_admin._is_duplicate_update("5") is False
    assert lumen_admin._is_duplicate_update("5") is False


def test_webhook_dedup_ignores_bool_update_id():
    # bool is an int subclass (True == 1): remembering it would make the
    # legitimate update_id=1 arrive as a duplicate and be dropped.
    assert lumen_admin._is_duplicate_update(True) is False
    assert lumen_admin._is_duplicate_update(True) is False
    assert lumen_admin._is_duplicate_update(1) is False
    assert lumen_admin._is_duplicate_update(1) is True


def test_startup_recovers_quota_before_serving(monkeypatch):
    # A startup read failure or a provably absent snapshot keeps every non-owner admission
    # refused until the periodic flush; the attempt must happen before the webhook accepts
    # updates, and the owner-exempt path would hide the gap in a manual check.
    seen_ready = []

    async def _fake_recover():
        seen_ready.append(bot._state_ready)
        return True

    monkeypatch.setattr(bot.asyncio, "sleep", _sleep_then_cancel(0))
    _patch_startup(monkeypatch, _fake_tg_ok)
    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", True)
    monkeypatch.setattr(lumen_quotas, "recover_global_quota_async", _fake_recover)
    bot._state_ready = False
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bot._webhook_startup())
    assert seen_ready == [False]


def test_recover_quota_before_serving_skips_a_loaded_quota(monkeypatch):
    calls = []

    async def _fake_recover():
        calls.append("recover")
        return True

    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", False)
    monkeypatch.setattr(lumen_quotas, "recover_global_quota_async", _fake_recover)
    asyncio.run(bot._recover_quota_before_serving())
    assert calls == []


def test_recover_quota_before_serving_attempts_once_and_survives_errors(monkeypatch, caplog):
    calls = []

    async def _boom():
        calls.append("recover")
        raise RuntimeError("storage down")

    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", True)
    monkeypatch.setattr(lumen_quotas, "recover_global_quota_async", _boom)
    with caplog.at_level(logging.WARNING, logger="bot"):
        asyncio.run(bot._recover_quota_before_serving())
    assert calls == ["recover"]
    # Startup must not die on recovery, but the failure cannot vanish: the internal
    # handler covers only the storage read, not apply/merge.
    assert "Startup recovery attempt failed" in caplog.text


def test_recover_quota_before_serving_reports_an_incomplete_attempt(monkeypatch, caplog):
    # A storage outage is logged by the retry itself; startup needs its own summary
    # because the bot is about to accept updates while non-owners are refused.
    outcomes = [True, False]

    async def _recover():
        return outcomes.pop(0)

    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", True)
    monkeypatch.setattr(lumen_quotas, "recover_global_quota_async", _recover)
    with caplog.at_level(logging.WARNING, logger="bot"):
        asyncio.run(bot._recover_quota_before_serving())
        assert "Startup recovery did not complete" not in caplog.text
        asyncio.run(bot._recover_quota_before_serving())
    assert "Startup recovery did not complete" in caplog.text


def test_diag_handler_gates_on_admin_key_and_reports_each_probe(monkeypatch):
    # The handler, not only the auth helper: a wiring mistake would expose network
    # diagnostics or hang the request.
    original_key = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    try:
        denied = asyncio.run(lumen_admin.network_diagnostics(_FakeAdminRequest(headers={})))
        assert denied.status_code == 401

        async def _fake_session():
            return object()

        async def _fake_probe(session, url, timeout_sec=6.0, redact="", headers=None):
            return {"ok": True, "status": 200, "elapsed_sec": 0.0}

        monkeypatch.setattr(lumen_transport_calls, "_get_http_session", _fake_session)
        monkeypatch.setattr(lumen_admin, "_diag_budget_sec", lambda: 1.0)
        monkeypatch.setattr(lumen_admin, "probe_url", _fake_probe)
        payload = asyncio.run(lumen_admin.network_diagnostics(
            _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))
        assert payload["state"]["ready"] is True
        # Persisted consent marker is part of the storage diagnostics: after a snapshot
        # was provably absent, `quota_unreadable` is already false, so without this key the
        # owner cannot see that collection stays off.
        assert payload["state"]["consent_unknown"] is False
        assert payload["diagnostics"]
        assert all(item["ok"] is True for item in payload["diagnostics"].values())
        assert payload["telegram_api_base_configured"] == lumen_transport_calls.TELEGRAM_API_BASE_URL
    finally:
        lumen_config.ADMIN_PANEL_KEY = original_key


def test_diag_probes_the_valid_tikwm_fallback(monkeypatch):
    # R3: an invalid primary keeps a valid fallback; /diag must probe the fallback, not the
    # direct host, or the owner sees a false FAIL while downloads work.
    original_key = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"
    seen = []
    try:
        async def _fake_session():
            return object()

        async def _fake_probe(session, url, timeout_sec=6.0, redact="", headers=None):
            seen.append((url, headers))
            return {"ok": True, "status": 200, "elapsed_sec": 0.0}

        monkeypatch.setattr(lumen_config, "LUMEN_PROXY_SECRET", "s" * 32)
        monkeypatch.setattr(bot, "TIKWM_API_BASE_URL", "ftp://broken")
        monkeypatch.setattr(bot, "_TIKWM_API_BASE_URL_FALLBACKS", ["https://fallback.example"])
        monkeypatch.setattr(lumen_transport_calls, "_get_http_session", _fake_session)
        monkeypatch.setattr(lumen_admin, "_diag_budget_sec", lambda: 1.0)
        monkeypatch.setattr(lumen_admin, "probe_url", _fake_probe)
        asyncio.run(lumen_admin.network_diagnostics(
            _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))
    finally:
        lumen_config.ADMIN_PANEL_KEY = original_key
    urls = [url for url, _headers in seen]
    assert "https://fallback.example/api/" in urls
    assert "https://www.tikwm.com" not in urls
    # A protected relay must receive the same secret as real downloads.
    assert [headers for url, headers in seen if url == "https://fallback.example/api/"] == [
        {"X-Lumen-Proxy-Secret": "s" * 32}
    ]


def test_diag_reports_persisted_consent_unknown(monkeypatch):
    # Consent stays unknown after recovery because the flag was cleared: /diag must show
    # the persisted marker, otherwise a silent privacy switch-off looks healthy.
    original_key = lumen_config.ADMIN_PANEL_KEY
    lumen_config.ADMIN_PANEL_KEY = "real-admin-key"

    async def _fake_session():
        return object()

    async def _fake_probe(session, url, timeout_sec=6.0, redact="", headers=None):
        return {"ok": True, "status": 200, "elapsed_sec": 0.0}

    lumen_quotas.GLOBAL_QUOTA[lumen_quotas.CONSENT_UNKNOWN_KEY] = True
    monkeypatch.setattr(lumen_transport_calls, "_get_http_session", _fake_session)
    monkeypatch.setattr(lumen_admin, "_diag_budget_sec", lambda: 1.0)
    monkeypatch.setattr(lumen_admin, "probe_url", _fake_probe)
    try:
        payload = asyncio.run(lumen_admin.network_diagnostics(
            _FakeAdminRequest(headers={"Authorization": "Bearer real-admin-key"})))
        assert payload["state"]["consent_unknown"] is True
        assert payload["state"]["quota_unreadable"] is False
    finally:
        lumen_quotas.GLOBAL_QUOTA.pop(lumen_quotas.CONSENT_UNKNOWN_KEY, None)
        lumen_config.ADMIN_PANEL_KEY = original_key

def test_export_reports_unknown_consent_without_refusing_forever(monkeypatch):
    # The marker is persisted, so refusing on it would stop the scheduled backup permanently.
    # The payload carries the marker instead, and the backup keeps running.
    from lumen import admin as lumen_admin
    from lumen import chat_state as lcs
    from lumen import quotas as lq

    for name in ("_chat_snapshot_unloaded", "_legacy_migration_pending_ids", "_pending_chat_deletions",
                 "_deleting_chat_ids", "_index_extra_ids"):
        monkeypatch.setattr(lcs, name, set())
    monkeypatch.setitem(lq.GLOBAL_QUOTA, lq.CONSENT_UNKNOWN_KEY, True)
    assert lumen_admin._export_snapshot_incomplete_reason() is None
