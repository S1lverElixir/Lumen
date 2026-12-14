"""test_log_privacy_extra.py — круг 22: логи не должны печатать текст провайдера/узла.

Каждый тест гоняет реальный путь с фиктивным исключением/телом, несущим маркер,
и проверяет, что в record попало только имя класса (или код статуса).
"""
import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import bot
from lumen import chat_state as lumen_chat_state
from lumen import sending as lumen_rich
from lumen import router_config as lumen_router_config
import pytest
from tests.bot_test_helpers import _FakeCandidate, _FakeGeminiResponse
from lumen import config as lumen_config
from lumen import route_execution as lumen_routes
from lumen import transport_calls as lumen_transport
from lumen import quotas as lumen_quotas
from lumen.app_context import APP
from lumen import limits as lumen_limits
from lumen import transport_calls as lumen_transport_calls


def _lines(caplog, needle):
    return [r.getMessage() for r in caplog.records if needle in r.getMessage()]


def _groq_session(body, status):
    class _FakeResp:
        def __init__(self):
            self.status = status

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def read(self):
            return body

        async def json(self, content_type=None):
            return {}

    class _FakeSession:
        def post(self, *args, **kwargs):
            return _FakeResp()

    async def fake_get_http_session():
        return _FakeSession()

    return fake_get_http_session


def test_whisper_http_error_log_drops_provider_body(monkeypatch, caplog):
    # Круг 22: тело ошибки Groq — текст узла; раньше в лог шёл его срез [:200].
    monkeypatch.setattr(lumen_transport, "_get_http_session", _groq_session(b'{"error":{"message":"USER-AUDIO-TEXT-44"}}', 503))
    monkeypatch.setattr(lumen_config, "GROQ_API_KEY", "fake-key")
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert asyncio.run(lumen_routes._transcribe_audio(b"ogg-bytes", "audio/ogg", 123)) is None
    lines = _lines(caplog, "Whisper HTTP")
    assert len(lines) == 1
    assert "503" in lines[0]
    assert "USER-AUDIO-TEXT-44" not in caplog.text
    assert "{" not in lines[0]


def test_whisper_request_failure_log_is_class_only(monkeypatch, caplog):
    # Круг 22: замена одного GROQ_API_KEY не спасала: str(exc) у aiohttp несёт
    # и заголовки, и тело узла.
    async def raising_session():
        raise RuntimeError("connect failed, headers: Bearer OTHERSECRET-55 USER-AUDIO-TEXT-44")

    monkeypatch.setattr(lumen_transport, "_get_http_session", raising_session)
    monkeypatch.setattr(lumen_config, "GROQ_API_KEY", "fake-groq-key-123")
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert asyncio.run(lumen_routes._transcribe_audio(b"ogg-bytes", "audio/ogg", 123)) is None
    lines = _lines(caplog, "Whisper request failed")
    assert len(lines) == 1
    assert "RuntimeError" in lines[0]
    assert "USER-AUDIO-TEXT-44" not in caplog.text
    assert "OTHERSECRET-55" not in caplog.text


def test_gemini_retry_after_malformed_log_drops_error_body(monkeypatch, caplog):
    # Круг 22: str(genai APIError) содержит тело ответа модели.
    # resp передаётся готовым: generate_content вызывается ровно один раз — это retry.
    async def fake_generate_content(*, model, contents, config=None):
        raise RuntimeError("genai APIError body: GENAI-BODY-9 leaked digest")

    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(side_effect=fake_generate_content)
    original_client = APP.client
    APP.client = fake_client
    try:
        resp = _FakeGeminiResponse(text="", candidates=[_FakeCandidate(finish_reason="MALFORMED_FUNCTION_CALL")])
        ans = asyncio.run(lumen_routes._extract_gemini_answer_text(
            resp, model_id="gemini-3.8-flash", call_contents=[], gconfig=None,
            deadline=time.monotonic() + 30.0,
        ))
        assert ans == ""
    finally:
        APP.client = original_client
    lines = _lines(caplog, "Retry without tools after MALFORMED_FUNCTION_CALL also failed")
    assert len(lines) == 1
    assert "RuntimeError" in lines[0]
    assert "GENAI-BODY-9" not in caplog.text


def test_router_provider_failure_log_keeps_status_only(monkeypatch, caplog):
    # Круг 22: exc целиком — текст провайдера; остаются имя класса и HTTP-код из атрибута.
    async def failing_munito_text(*args, **kwargs):
        raise lumen_routes.MunitoAPIError("PROVIDER-BODY-55 upstream echoed prompt", status_code=500)

    original = lumen_routes.ask_munito_text
    lumen_routes.ask_munito_text = failing_munito_text
    try:
        route = [("munito", "deepseek-ai/deepseek-v4.1-flash-1017")]
        with pytest.raises(lumen_routes.MunitoAPIError):
            asyncio.run(lumen_routes._run_route(999777, "привет", route, message=None, allow_stream=False))
    finally:
        lumen_routes.ask_munito_text = original
        lumen_chat_state.chat_state.pop(999777, None)
    lines = _lines(caplog, "failed completely")
    assert len(lines) == 1
    assert "MunitoAPIError" in lines[0]
    assert "HTTP 500" in lines[0]
    assert "PROVIDER-BODY-55" not in caplog.text


def test_trim_history_summary_failure_log_is_class_only(monkeypatch, caplog):
    # Круг 22: путь обрезки истории логировал str(exc) суммаризатора.
    async def failing_summarize(text):
        raise RuntimeError("TRIM-BODY-77 digest echo")

    monkeypatch.setattr(lumen_chat_state, "_summarize_text", failing_summarize)
    monkeypatch.setattr(bot, "HISTORY_SUMMARY_BUDGET_SEC", 5.0)
    history = [{"role": "user", "content": f"m{i}"} for i in range(205)]
    state = {}
    asyncio.run(lumen_chat_state._trim_history(history, state))
    lines = _lines(caplog, "Summarization over budget/failed")
    assert len(lines) == 1
    assert "RuntimeError" in lines[0]
    assert "TRIM-BODY-77" not in caplog.text


def test_summarize_text_provider_logs_are_class_only(monkeypatch, caplog):
    # Круг 22: обе ветки _summarize_text (genai и Munito) печатали тело ошибки.
    async def fake_generate_content(*, model, contents, config=None):
        raise RuntimeError("SUMMARY-GENAI-BODY-88")

    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(side_effect=fake_generate_content)
    original_client = APP.client
    APP.client = fake_client

    async def failing_munito_request(path, method="GET", *, json_body=None, deadline=None):
        raise lumen_routes.MunitoAPIError("MUNITO-BODY-99", status_code=502)

    monkeypatch.setattr(lumen_routes, "_munito_request", failing_munito_request)
    monkeypatch.setattr(lumen_router_config, "_munito_active", lambda: True)
    monkeypatch.setattr(bot, "HISTORY_SUMMARY_BUDGET_SEC", 5.0)
    try:
        assert asyncio.run(lumen_chat_state._summarize_text("дайджест")) == ""
    finally:
        APP.client = original_client
    first = _lines(caplog, "failed, trying Munito")
    second = _lines(caplog, "Summary via munito/")
    assert len(first) == 1 and len(second) == 1
    assert "RuntimeError" in first[0]
    assert "MunitoAPIError" in second[0]
    assert "SUMMARY-GENAI-BODY-88" not in caplog.text
    assert "MUNITO-BODY-99" not in caplog.text


def test_guest_answer_log_drops_node_description(monkeypatch, caplog):
    # Круг 22: RuntimeError от telegram_api_call содержит description узла.
    async def failing_call(method, payload, **kwargs):
        raise RuntimeError("Telegram API answerGuestQuery failed: 400 Bad Request: GUEST-NODE-DESC-33")

    monkeypatch.setattr(lumen_transport_calls, "telegram_api_call", failing_call)
    message = SimpleNamespace(guest_query_id=777, chat=SimpleNamespace(id=555))
    asyncio.run(lumen_rich._answer_guest_text(message, "ответ гостю"))
    lines = _lines(caplog, "Failed answering guest")
    assert len(lines) == 1
    assert "RuntimeError" in lines[0]
    assert "GUEST-NODE-DESC-33" not in caplog.text


def _patch_startup(monkeypatch, tg_impl):
    # Копия харнесса test_bot_admin: _webhook_startup не должен трогать диск/сеть.
    monkeypatch.setattr(lumen_chat_state, "load_state_from_disk", MagicMock())
    monkeypatch.setattr(lumen_router_config, "_check_unconfirmed_model_quotas", MagicMock())
    monkeypatch.setattr(lumen_transport_calls, "telegram_api_call", tg_impl)
    monkeypatch.setattr(lumen_limits, "_cleanup_rate_limit_dict", MagicMock())
    monkeypatch.setattr(lumen_chat_state, "_evict_orphan_chat_locks", MagicMock())
    monkeypatch.setattr(lumen_quotas, "_reset_quota_if_new_day", MagicMock())
    monkeypatch.setattr(bot, "BOT_USERNAME", bot.BOT_USERNAME)


def test_startup_webhook_failure_logs_drop_error_text(monkeypatch, caplog):
    # Круг 22: getMe/deleteWebhook/setWebhook логировали str(RuntimeError) с описанием узла.
    async def always_fail(method, *args, **kwargs):
        raise RuntimeError("NODE-DESC-14 leaked group title or message text")

    async def fast_sleep(delay):
        pass

    monkeypatch.setattr(bot.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(bot, "SETWEBHOOK_MAX_ATTEMPTS", 1)
    _patch_startup(monkeypatch, always_fail)
    with caplog.at_level(logging.WARNING, logger="bot"):
        with pytest.raises(RuntimeError, match="setWebhook failed after"):
            asyncio.run(bot._webhook_startup())
    for needle in ("Failed fetching BOT_USERNAME", "deleteWebhook failed", "setWebhook attempt 1/1 failed"):
        lines = _lines(caplog, needle)
        assert len(lines) == 1, needle
        assert "RuntimeError" in lines[0], needle
    assert "NODE-DESC-14" not in caplog.text


def test_startup_commands_failure_log_drops_error_text(monkeypatch, caplog):
    # Круг 22: setMyCommands log печатал str(exc) из telegram_api_call с описанием узла.
    async def commands_fail(method, *args, **kwargs):
        if method == "getMe":
            return {"username": "testbot"}
        if method == "setMyCommands":
            raise RuntimeError("COMMANDS-NODE-DESC-27")
        return {}

    sleeps = []

    async def _sleep_then_cancel(delay):
        sleeps.append(delay)
        if len(sleeps) > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(bot.asyncio, "sleep", _sleep_then_cancel)
    _patch_startup(monkeypatch, commands_fail)
    with caplog.at_level(logging.WARNING, logger="bot"):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(bot._webhook_startup())
    lines = _lines(caplog, "setMyCommands failed")
    assert lines
    assert all("RuntimeError" in line for line in lines)
    assert "COMMANDS-NODE-DESC-27" not in caplog.text

def test_queue_handler_formatter_redacts_registered_secret(monkeypatch):
    # Круг 22 (критик r22Q опроверг «мёртвый форматтер»): QueueHandler.emit вызывает
    # prepare() -> self.format(), поэтому именно форматтер на _LOG_QUEUE_HANDLER решает,
    # что уйдёт в bot.log. Строка 254 в bot.py — единственная защита файла.
    import logging

    import bot as _bot

    fake = "FAKE-SEKRIT-abcdef123456"
    monkeypatch.setenv("GROQ_API_KEY", fake)
    assert isinstance(_bot._LOG_QUEUE_HANDLER.formatter, _bot._SecretLogFormatter)
    record = logging.LogRecord("bot", logging.WARNING, __file__, 1,
                               "auth failed key=%s", (fake,), None)
    prepared = _bot._LOG_QUEUE_HANDLER.prepare(record)
    assert fake not in prepared.getMessage()
    assert "<REDACTED>" in prepared.getMessage()
