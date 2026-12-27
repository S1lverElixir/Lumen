"""Admin export/devtrace endpoints, cache headers and diagnostic failure paths."""

import asyncio
import logging
from unittest.mock import patch

from lumen import admin as lumen_admin
from lumen import config as lumen_config
from lumen import devtrace as lumen_devtrace
from lumen import images as lumen_images
from lumen import quotas as lumen_quotas
from lumen import transport_calls as lumen_transport_calls


class _Request:
    def __init__(self, headers=None):
        self.headers = headers or {}


def _admin_request():
    return _Request({"Authorization": f"Bearer {lumen_config.ADMIN_PANEL_KEY}"})


def test_devtrace_export_requires_admin_key_and_returns_cursor_page(monkeypatch, caplog):
    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "test-admin-key")
    monkeypatch.setattr(lumen_admin, "_admin_denied_last_log", -1e9)
    monkeypatch.setattr(lumen_admin, "_admin_denied_count", 0)
    with caplog.at_level(logging.WARNING, logger="bot"):
        denied = asyncio.run(lumen_admin.devtrace_export(_Request(), since="", limit="10"))
    assert denied.status_code == 401
    assert "GET /devtrace/export" in caplog.text

    calls = []

    def fake_read_since(since, limit):
        calls.append((since, limit))
        return [{"ts": "2026-12-14T10:00:00Z"}, {"ts": "2026-12-14T10:00:01Z"}]

    monkeypatch.setattr(lumen_devtrace, "read_since", fake_read_since)
    response = asyncio.run(lumen_admin.devtrace_export(
        _admin_request(), since="2026-12-14T09:00:00Z", limit="not-a-number",
    ))
    assert calls == [("2026-12-14T09:00:00Z", 5000)]
    assert response["count"] == 2
    assert response["since"] == "2026-12-14T09:00:00Z"
    assert response["last_ts"] == "2026-12-14T10:00:01Z"


def test_devtrace_export_uses_requested_limit_and_safe_audit_cursor(monkeypatch, caplog):
    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "test-admin-key")
    calls = []
    monkeypatch.setattr(
        lumen_devtrace, "read_since",
        lambda since, limit: calls.append((since, limit)) or [],
    )
    with caplog.at_level(logging.INFO, logger="bot"):
        response = asyncio.run(lumen_admin.devtrace_export(_admin_request(), since="x\nforged", limit="7"))
    assert calls == [("x\nforged", 7)]
    assert response["last_ts"] == "x\nforged"
    assert "<8 chars>" in caplog.text
    assert lumen_admin._safe_audit_since("") == "-"


def test_admin_responses_carry_no_store_header(monkeypatch):
    from starlette.testclient import TestClient
    monkeypatch.setattr(lumen_admin, "_admin_denied_count", 0)
    monkeypatch.setattr(lumen_admin, "_admin_denied_last_log", -1e9)

    with TestClient(lumen_admin.app) as client:
        health = client.get("/")
        denied = client.get("/export_state")
    assert health.headers.get("cache-control") == "no-store"
    assert denied.headers.get("cache-control") == "no-store"


def test_validate_export_snapshot_rejects_each_malformed_contract_shape(monkeypatch):
    monkeypatch.setattr(lumen_admin, "_validate_chat_snapshot", lambda *a, **kw: True)
    base = {
        "export_schema_version": 1,
        "complete": True,
        "exported_at": "2026-12-14T10:00:00Z",
        "chat_count": 1,
        "chats": {"123": {}},
        "global_quota": {},
    }
    with patch("lumen.quotas._validate_global_quota", lambda quota: True):
        assert lumen_admin._validate_export_snapshot(base) is True
        assert lumen_admin._validate_export_snapshot([]) is False
        for changed in [
            {"export_schema_version": 2},
            {"complete": False},
            {"exported_at": ""},
            {"chat_count": 2},
            {"chats": {"01": {}}},
            {"chats": {"abc": {}}, "chat_count": 1},
            {"chats": {1: {}}},
        ]:
            payload = dict(base)
            payload.update(changed)
            assert lumen_admin._validate_export_snapshot(payload) is False
    monkeypatch.setattr(lumen_admin, "_validate_chat_snapshot", lambda *a, **kw: False)
    monkeypatch.setattr(lumen_quotas, "_validate_global_quota", lambda quota: True)
    assert lumen_admin._validate_export_snapshot(base) is False


def test_export_state_reports_snapshot_validation_exception(monkeypatch, caplog):
    import bot

    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "test-admin-key")
    original_ready = bot._state_ready
    bot._state_ready = True
    try:
        monkeypatch.setattr(lumen_admin, "_export_snapshot_incomplete_reason", lambda: None)
        monkeypatch.setattr(lumen_admin, "_validate_export_snapshot", lambda payload: (_ for _ in ()).throw(RuntimeError("bad")))
        monkeypatch.setattr(lumen_admin.lumen_chat_state, "_state_load_failed", False)
        monkeypatch.setattr(lumen_admin.lumen_chat_state, "_quota_load_failed", False)
        with patch.dict(lumen_admin.lumen_chat_state.chat_state, {}, clear=True), \
             patch.dict(lumen_quotas.GLOBAL_QUOTA, {"quota_day": "2026-12-14"}, clear=True), \
             caplog.at_level(logging.WARNING, logger="bot"):
            response = asyncio.run(lumen_admin.export_state(_admin_request()))
    finally:
        bot._state_ready = original_ready
    assert response.status_code == 503
    assert "validation failed (RuntimeError)" in caplog.text


def test_devtrace_handler_invalid_count_falls_back_to_default(monkeypatch):
    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "test-admin-key")
    calls = []
    monkeypatch.setattr(lumen_devtrace, "read_tail", lambda count: calls.append(count) or [])
    monkeypatch.setattr(lumen_devtrace, "enabled", lambda: False)
    response = asyncio.run(lumen_admin.devtrace(_admin_request(), n="not-a-number"))
    assert calls == [200]
    assert response["count"] == 0


def test_diag_handles_task_exception_and_budget_timeout(monkeypatch):
    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "test-admin-key")
    monkeypatch.setattr(lumen_admin, "_diag_budget_sec", lambda: 0.05)

    async def fake_session():
        return object()

    async def fake_probe(session, url, timeout_sec=6.0, redact="", headers=None):
        if url == "https://api.telegram.org":
            raise RuntimeError("probe exploded")
        await asyncio.sleep(1.0)
        return {"ok": True}

    monkeypatch.setattr(lumen_transport_calls, "_get_http_session", fake_session)
    monkeypatch.setattr(lumen_admin, "probe_url", fake_probe)
    payload = asyncio.run(lumen_admin.network_diagnostics(_admin_request()))
    assert payload["diagnostics"]["telegram_api"]["error"] == "probe exploded"
    pending = [name for name, item in payload["diagnostics"].items() if item.get("error") == "diag budget exceeded"]
    assert pending


def test_diag_sends_secret_only_to_configured_proxy_and_cloudflare_token_only_to_cloudflare(monkeypatch):
    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "test-admin-key")
    monkeypatch.setattr(lumen_config, "LUMEN_PROXY_SECRET", "proxy-secret")
    monkeypatch.setattr(lumen_images, "cloudflare_configured", lambda: True)
    monkeypatch.setattr(lumen_images, "CLOUDFLARE_API_TOKEN", "cf-token")
    monkeypatch.setattr(lumen_images, "CLOUDFLARE_ACCOUNT_ID", "acct")
    monkeypatch.setattr(lumen_images, "CLOUDFLARE_AI_BASE_URL", "https://api.cloudflare.com/client/v4")
    monkeypatch.setattr(lumen_transport_calls, "TELEGRAM_API_BASE_URL", "https://proxy.example/fetch/api.telegram.org")
    monkeypatch.setattr(lumen_admin, "_diag_budget_sec", lambda: 1.0)
    captured = {}

    async def fake_session():
        return object()

    async def fake_probe(session, url, timeout_sec=6.0, redact="", headers=None):
        captured[url] = headers
        return {"ok": True}

    monkeypatch.setattr(lumen_transport_calls, "_get_http_session", fake_session)
    monkeypatch.setattr(lumen_admin, "probe_url", fake_probe)
    asyncio.run(lumen_admin.network_diagnostics(_admin_request()))
    proxy_url = next(url for url in captured if "proxy.example" in url)
    cf_url = next(url for url in captured if "api.cloudflare.com" in url)
    assert captured[proxy_url] == {"X-Lumen-Proxy-Secret": "proxy-secret"}
    assert captured[cf_url] == {"Authorization": "Bearer cf-token"}
    direct_url = next(url for url in captured if url == "https://api.telegram.org")
    assert captured[direct_url] is None
