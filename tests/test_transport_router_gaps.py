"""Router quarantine/Munito fallbacks and Telegram transport failure paths."""

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lumen import config as lumen_config
from lumen import log_context as log_context
from lumen import quotas as lq
from lumen import router_config as rc
from lumen import state_storage as storage
from lumen import telegram_transport as tt
from lumen import transport_calls as tc
from lumen.app_context import APP


def test_router_quota_unconfirmed_warning_and_threshold_fallback(monkeypatch, caplog):
    monkeypatch.setattr(rc, "GEMINI_MODELS", {"test-model": {"quota_unconfirmed": True}})
    with caplog.at_level(logging.WARNING, logger="bot"):
        rc._check_unconfirmed_model_quotas()
    assert "test-model" in caplog.text
    monkeypatch.setenv("MODEL_QUARANTINE_BAD_LIMIT", "not-a-number")
    assert rc._quarantine_threshold() == 3
    monkeypatch.setenv("MODEL_QUARANTINE_BAD_LIMIT", "0")
    assert rc._quarantine_threshold() == 1


def test_router_quarantine_resets_window_and_fails_open_on_corrupt_state(monkeypatch, caplog):
    today = storage._current_quota_day()
    monkeypatch.setattr(rc, "_QUARANTINE", {("p", "m"): {
        "bad": 2, "day": today, "since": time.monotonic() - rc.QUARANTINE_WINDOW_SEC - 10,
        "by_chat": {"actor": 1},
    }})
    token_user = log_context._LOG_USER.set("")
    token_chat = log_context._LOG_CHAT.set("")
    try:
        rc._record_model_outcome("p", "m", bad=True)
    finally:
        log_context._LOG_USER.reset(token_user)
        log_context._LOG_CHAT.reset(token_chat)
    entry = rc._QUARANTINE[("p", "m")]
    assert entry["bad"] == 1
    assert "by_chat" not in entry

    monkeypatch.setattr(storage, "_current_quota_day", lambda: (_ for _ in ()).throw(RuntimeError("day")))
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert rc._is_quarantined("p", "m") is False
    assert "Quarantine state unreadable" in caplog.text
    assert rc._quarantine_status() == []


def test_router_munito_route_falls_back_on_ceiling_state_errors(monkeypatch, caplog):
    monkeypatch.setattr(rc, "lumen_config", SimpleNamespace())
    assert rc._munito_active() is False
    monkeypatch.setattr(rc, "_munito_active", lambda: True)
    monkeypatch.setattr(rc, "_munito_requests_today", lambda: (_ for _ in ()).throw(RuntimeError("quota")))
    monkeypatch.setattr(rc, "_skip_exhausted", lambda provider, models: models)
    with caplog.at_level(logging.DEBUG, logger="bot"):
        route = rc._munito_route()
    assert route == [("munito", m) for m in rc._MUNITO_ORDER]
    assert "Munito daily ceiling unreadable" in caplog.text


def test_router_munito_requests_today_skips_garbage_entries(monkeypatch):
    today = storage._current_quota_day()
    monkeypatch.setattr(lq, "_reset_quota_if_new_day", lambda: None)
    monkeypatch.setattr(storage, "_current_quota_day", lambda: today)
    with patch.dict(lq.GLOBAL_QUOTA, {"quota_day": today, "munito": {
        "a": {"used": "bad"}, "b": {"used": 2}, "c": "not-a-dict",
    }}, clear=True):
        assert rc._munito_requests_today() == 2


def test_router_effort_helpers_and_planner_skips(monkeypatch):
    assert rc._looks_like_freshness_query("") is False
    assert rc.pick_reasoning_effort("briefly") == "low"
    assert rc.recent_corrections([
        {"role": "user", "content": "\u0442\u044b \u043d\u0435 \u043f\u0440\u0430\u0432"}, "bad",
        {"role": "assistant", "content": "\u0442\u044b \u043d\u0435 \u043f\u0440\u0430\u0432"},
        {"role": "user", "content": 123},
    ], limit=1) == 1
    assert rc.search_planner_skipped("") is True
    assert rc.search_planner_skipped("/start") is True
    assert rc.search_planner_skipped("!!!") is True
    assert rc.search_planner_skipped("привет") is True
    assert rc.search_planner_skipped("какая погода сегодня в Москве") is False


def test_router_munito_payload_extras_blank_effort(monkeypatch):
    monkeypatch.delenv("MUNITO_REASONING_EFFORT", raising=False)
    assert rc._munito_payload_extras(effort="   ") == {}


def test_proxy_breaker_log_still_down(monkeypatch, caplog):
    breaker = tt._TelegramProxyCircuitBreaker(cooldown_sec=10, trip_threshold=2)
    now = time.monotonic()
    breaker.down_until = now + 5
    breaker.down_logged_at = now - 20
    with caplog.at_level(logging.WARNING, logger="bot"):
        breaker.log_still_down_if_due(now)
    assert breaker.down_logged_at == now
    assert "Proxy still unavailable" in caplog.text


def test_proxy_middlewares_reject_invalid_base_urls():
    with pytest.raises(ValueError, match="Invalid proxy base URL"):
        tt.proxy_auth_middlewares(proxy_base_urls=("https://proxy.example:99999/fetch",))
    with pytest.raises(ValueError, match="must use HTTPS"):
        tt.proxy_auth_middlewares(proxy_base_urls=("http://proxy.example/fetch",))
    with pytest.raises(ValueError, match="must use HTTPS"):
        tt.proxy_auth_middlewares(proxy_base_urls=("https://proxy.example/fetch?x=1",))


def test_telegram_session_recreates_on_auth_change_and_closes(monkeypatch):
    events = []

    class FakeSession:
        def __init__(self, *args, **kwargs):
            self.closed = False
            events.append("created")

        async def close(self):
            self.closed = True
            events.append("closed")

    old = FakeSession()
    old.closed = False
    monkeypatch.setattr(tt, "_telegram_session", old)
    monkeypatch.setattr(tt, "_telegram_session_auth", ("old-secret", ()))
    monkeypatch.setattr(tt, "_build_telegram_connector", lambda limit: None)
    monkeypatch.setattr(tt.aiohttp, "ClientSession", FakeSession)
    session = asyncio.run(tt.get_telegram_session(10, proxy_secret="", proxy_base_urls=()))
    assert old.closed is True
    assert session is tt._telegram_session
    assert tt._telegram_session_auth == ("", ())
    asyncio.run(tt.close_telegram_session())
    assert tt._telegram_session.closed is True

    monkeypatch.setattr(tt, "_telegram_session", FakeSession())
    asyncio.run(tt.close_telegram_session())
    assert tt._telegram_session.closed is True


def test_transport_close_session_later_and_all_sessions(monkeypatch):
    closed = []

    class FakeSession:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True
            closed.append(self)

    async def fake_sleep(_sec):
        return None

    monkeypatch.setattr(tc.asyncio, "sleep", fake_sleep)
    session = FakeSession()
    asyncio.run(tc._close_session_later(session))
    assert session in closed

    async def cancel_sleep(_sec):
        raise asyncio.CancelledError()

    monkeypatch.setattr(tc.asyncio, "sleep", cancel_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(tc._close_session_later(FakeSession()))

    http_session = FakeSession()
    bot_session = FakeSession()
    app_session_flag = []

    async def close_telegram():
        app_session_flag.append("closed")

    monkeypatch.setattr(tc, "_lumen_close_telegram_session", close_telegram)
    old_bot = APP.bot
    monkeypatch.setattr(APP, "http_session", http_session)
    monkeypatch.setattr(APP, "bot", SimpleNamespace(session=bot_session))
    try:
        asyncio.run(tc._close_sessions())
    finally:
        APP.bot = old_bot
    assert app_session_flag == ["closed"]
    assert http_session.closed is True
    assert bot_session.closed is True


def test_handle_proxy_failure_switches_to_fallback_without_pause(monkeypatch, caplog):
    breaker = tc._tg_proxy_breaker
    monkeypatch.setattr(breaker, "consecutive_failures", 0)
    monkeypatch.setattr(breaker, "trip_threshold", 1)
    monkeypatch.setattr(breaker, "down_until", 0.0)

    async def rotate():
        return True

    monkeypatch.setattr(tc, "_rotate_telegram_proxy", rotate)
    with caplog.at_level(logging.WARNING, logger="bot"):
        asyncio.run(tc._handle_proxy_failure("ctx"))
    assert breaker.consecutive_failures == 0
    assert breaker.down_until == 0.0
    assert "switching to fallback address" in caplog.text


def test_tg_retry_after_and_client_error_edge_paths(monkeypatch):
    class BadRetry(Exception):
        @property
        def retry_after(self):
            return "not-a-number"

    assert tc._tg_retry_after_sec(BadRetry("retry after 7")) == 7.0
    assert tc._tg_retry_after_sec(BadRetry("no hint")) is None
    monkeypatch.setattr(tc, "_error_status", lambda exc, text: (_ for _ in ()).throw(RuntimeError("bad")))
    assert tc._tg_is_client_error(RuntimeError("plain")) is False
    monkeypatch.setattr(tc, "urlsplit", lambda url: (_ for _ in ()).throw(ValueError("bad url")))
    assert tc._proxy_host("https://broken") == ""


def test_telegram_api_call_breaker_down_hostile_exception_and_hidden_node_text(monkeypatch):
    breaker = tc._tg_proxy_breaker
    monkeypatch.setattr(breaker, "down_until", time.monotonic() + 100)
    with pytest.raises(RuntimeError, match="marked unavailable"):
        asyncio.run(tc.telegram_api_call("getMe", {}))

    monkeypatch.setattr(breaker, "down_until", 0.0)

    class HostileError(Exception):
        def __str__(self):
            raise RuntimeError("no str")

        def __repr__(self):
            raise RuntimeError("no repr")

    class HostileSession:
        def post(self, *args, **kwargs):
            raise HostileError()

    async def get_hostile_session():
        return HostileSession()

    monkeypatch.setattr(tc, "_get_telegram_session", get_hostile_session)
    monkeypatch.setattr(lumen_config, "BOT_TOKEN", "token-value")
    with pytest.raises(RuntimeError, match="Network error in telegram_api_call for getMe: HostileError"):
        asyncio.run(tc.telegram_api_call("getMe", {}))

    class Resp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self, content_type=None):
            return {"ok": False, "error_code": True, "description": "sensitive node text"}

    class Session:
        def post(self, *args, **kwargs):
            return Resp()

    async def get_session():
        return Session()

    monkeypatch.setattr(tc, "_get_telegram_session", get_session)
    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(tc.telegram_api_call("sendMessage", {}))
    assert "error_code=?" in str(excinfo.value)
    assert "sensitive node text" not in str(excinfo.value)
