"""Tests for the loopback headless harness under eval/headless."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from eval.headless.fake_server import FakeBackend, FakeServer  # noqa: E402
from eval.headless import bot_entry, runner  # noqa: E402


def _multipart(fields: dict[str, str]) -> tuple[bytes, str]:
    boundary = "headlessboundary"
    parts = []
    for key, value in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{value}\r\n"
        )
    parts.append(f"--{boundary}--\r\n")
    return "".join(parts).encode("utf-8"), f"multipart/form-data; boundary={boundary}"


def test_fake_telegram_records_message_lifecycle():
    server = FakeServer()
    server.start()
    try:
        body, content_type = _multipart({
            "chat_id": "1001",
            "text": "Hello",
            "parse_mode": "HTML",
            "reply_markup": json.dumps({"keyboard": [[{"text": "ok"}]]}),
        })
        # Multipart body cannot go through the JSON helper; send it over a raw loopback socket.
        import socket

        def _post(path: str, data: bytes, content_type: str) -> tuple[int, bytes]:
            head = (
                f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n"
                f"Content-Type: {content_type}\r\nContent-Length: {len(data)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("utf-8")
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(5.0)
            try:
                sock.connect(("127.0.0.1", server.port))
                sock.sendall(head + data)
                chunks = []
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            finally:
                sock.close()
            raw = b"".join(chunks)
            header_end = raw.find(b"\r\n\r\n")
            status_line = raw[:header_end].decode("latin-1").split("\r\n", 1)[0]
            return int(status_line.split(" ", 2)[1]), raw[header_end + 4:]

        status, raw = _post("/botfake-token/sendMessage", body, content_type)
        assert status == 200
        sent = json.loads(raw.decode("utf-8"))
        assert sent["ok"] is True
        message_id = sent["result"]["message_id"]
        assert sent["result"]["text"] == "Hello"

        body, content_type = _multipart({"chat_id": "1001", "message_id": str(message_id), "text": "Edited"})
        status, raw = _post("/botfake-token/editMessageText", body, content_type)
        assert status == 200
        edited = json.loads(raw.decode("utf-8"))
        assert edited["ok"] is True

        snapshot = server.backend.snapshot()
        assert [call["method"] for call in snapshot["telegram_calls"]] == ["sendMessage", "editMessageText"]
        assert snapshot["messages"][0]["plain"] == "Edited"
        assert snapshot["messages"][0]["edit_count"] == 1
        assert snapshot["messages"][0]["reply_markup"] == {"keyboard": [[{"text": "ok"}]]}
    finally:
        server.stop()


def test_fake_telegram_edit_rate_limit_returns_429():
    backend = FakeBackend()
    backend.limits = {"edit_min_interval_sec": 10}
    status, sent = backend.handle_telegram("sendMessage", {"chat_id": 1001, "text": "Hello"})
    assert status == 200
    message_id = sent["result"]["message_id"]
    status, edited = backend.handle_telegram(
        "editMessageText", {"chat_id": 1001, "message_id": message_id, "text": "One"},
    )
    assert status == 200 and edited["ok"] is True
    status, limited = backend.handle_telegram(
        "editMessageText", {"chat_id": 1001, "message_id": message_id, "text": "Two"},
    )
    assert status == 429
    assert limited["error_code"] == 429
    assert limited["parameters"]["retry_after"] >= 1


def test_fake_provider_streams_scripted_chunks():
    backend = FakeBackend()
    backend.configure({
        "munito": {"responses": [{"mode": "stream", "chunks": ["one", "two"], "delay_sec": 0.0}]},
    })
    server = FakeServer(backend)
    server.start()
    try:
        status, raw = runner._http(
            server.base_url + "/munito/v1/chat/completions", method="POST",
            payload={"model": "fake-model", "stream": True}, timeout=5.0,
        )
        assert status == 200
        body = raw.decode("utf-8")
        assert '"content": "one"' in body
        assert '"content": "two"' in body
        assert "data: [DONE]" in body
        assert backend.snapshot()["provider_calls"][0]["provider"] == "munito"
        assert backend.snapshot()["provider_calls"][0]["chunks"] == 2
    finally:
        server.stop()


def test_headless_runner_runs_plain_stream_scenario(tmp_path):
    scenario = _REPO_ROOT / "eval" / "headless" / "scenarios" / "plain_stream.json"
    assert runner.run_scenario(scenario, tmp_path) is True
    transcript = json.loads((tmp_path / "plain_stream" / "transcript.json").read_text(encoding="utf-8"))
    assert transcript["ok"] is True
    active = [message for message in transcript["messages"] if not message["deleted"]]
    assert len(active) == 1
    assert active[0]["plain"] == "Hello from headless Lumen."
    assert transcript["provider_calls"][0]["provider"] == "munito"
    assert transcript["assertions"] and all(item["ok"] for item in transcript["assertions"])


def test_headless_runner_runs_gemini_failover_through_real_sdk(tmp_path):
    scenario = _REPO_ROOT / "eval" / "headless" / "scenarios" / "failover_gemini.json"
    assert runner.run_scenario(scenario, tmp_path) is True
    transcript = json.loads((tmp_path / "failover_gemini" / "transcript.json").read_text(encoding="utf-8"))
    providers = [call["provider"] for call in transcript["provider_calls"]]
    assert "gemini" in providers
    assert transcript["devtrace"][-1]["provider"] == "gemini"


def test_headless_endpoint_refuses_production_and_non_loopback(monkeypatch):
    import bot
    from lumen import config, transport_calls

    old_patched = bot._HEADLESS_ENDPOINTS_PATCHED
    try:
        monkeypatch.setenv("LUMEN_HEADLESS", "1")
        monkeypatch.delenv("SPACE_ID", raising=False)
        monkeypatch.delenv("SPACE_HOST", raising=False)
        monkeypatch.setenv("LUMEN_HEADLESS_HOST", "127.0.0.1")
        monkeypatch.setenv("LUMEN_HEADLESS_PORT", "12345")
        monkeypatch.setenv("HEADLESS_SERVER_URL", "http://127.0.0.1:9999")
        monkeypatch.setattr(transport_calls, "TELEGRAM_API_BASE_URL", "http://127.0.0.1:9999")
        monkeypatch.setattr(config, "MUNITO_BASE_URL", "http://127.0.0.1:9999/munito/v1")
        bot._HEADLESS_ENDPOINTS_PATCHED = False
        with pytest.raises(RuntimeError):
            bot._headless_endpoint()
        bot._HEADLESS_ENDPOINTS_PATCHED = True
        assert bot._headless_endpoint() == ("127.0.0.1", 12345)

        monkeypatch.delenv("HEADLESS_SERVER_URL")
        with pytest.raises(RuntimeError):
            bot._headless_endpoint()
        monkeypatch.setenv("HEADLESS_SERVER_URL", "http://example.com")
        with pytest.raises(RuntimeError):
            bot._headless_endpoint()
        monkeypatch.setenv("HEADLESS_SERVER_URL", "ftp://127.0.0.1:9999")
        with pytest.raises(RuntimeError):
            bot._headless_endpoint()
        monkeypatch.setenv("HEADLESS_SERVER_URL", "http://127.0.0.1:abc")
        with pytest.raises(RuntimeError):
            bot._headless_endpoint()
        monkeypatch.setenv("HEADLESS_SERVER_URL", "http://127.0.0.1:9999")

        monkeypatch.setattr(transport_calls, "TELEGRAM_API_BASE_URL", "https://api.telegram.org")
        with pytest.raises(RuntimeError):
            bot._headless_endpoint()
        monkeypatch.setattr(transport_calls, "TELEGRAM_API_BASE_URL", "http://127.0.0.1:9999")

        monkeypatch.setattr(config, "MUNITO_BASE_URL", "https://api.munito.ai/inference/v1")
        with pytest.raises(RuntimeError):
            bot._headless_endpoint()
        monkeypatch.setattr(config, "MUNITO_BASE_URL", "http://127.0.0.1:9999/munito/v1")

        monkeypatch.setenv("SPACE_HOST", "example.hf.space")
        with pytest.raises(RuntimeError):
            bot._headless_endpoint()
        monkeypatch.delenv("SPACE_HOST", raising=False)

        monkeypatch.setenv("LUMEN_HEADLESS_HOST", "0.0.0.0")
        with pytest.raises(RuntimeError):
            bot._headless_endpoint()

        monkeypatch.setenv("LUMEN_HEADLESS", "0")
        monkeypatch.setenv("LUMEN_HEADLESS_HOST", "127.0.0.1")
        assert bot._headless_endpoint() is None
    finally:
        bot._HEADLESS_ENDPOINTS_PATCHED = old_patched


def test_base_env_scrubs_transport_and_proxy_variables(tmp_path, monkeypatch):
    for key, value in {
        "TIKWM_API_BASE_URL": "https://proxy.example/fetch/www.tikwm.com",
        "TIKWM_API_BASE_URL_FALLBACKS": "https://proxy.example/fetch/www.tikwm.com",
        "CLOUDFLARE_AI_BASE_URL": "https://proxy.example/fetch/api.cloudflare.com/client/v4/accounts",
        "HTTP_PROXY": "http://proxy.example:8080",
        "https_proxy": "http://proxy.example:8080",
        "ALL_PROXY": "socks5://proxy.example:1080",
        "IMAGE_DAILY_NEURONS": "1",
        "AWS_SECRET_ACCESS_KEY": "REAL-SECRET-VALUE-123456",
        "DATABASE_URL": "postgres://user:pass@example/db",
        "PGPASSWORD": "secret",
        "GOOGLE_APPLICATION_CREDENTIALS": "C:\\secret\\creds.json",
    }.items():
        monkeypatch.setenv(key, value)
    server = SimpleNamespace(base_url="http://127.0.0.1:1234")
    env = runner._base_env(server, tmp_path, 5678)
    for key in ("TIKWM_API_BASE_URL", "TIKWM_API_BASE_URL_FALLBACKS", "CLOUDFLARE_AI_BASE_URL",
                "HTTP_PROXY", "https_proxy", "ALL_PROXY", "AWS_SECRET_ACCESS_KEY",
                "DATABASE_URL", "PGPASSWORD", "GOOGLE_APPLICATION_CREDENTIALS"):
        assert key not in env
    assert env["TELEGRAM_API_BASE_URL"] == "http://127.0.0.1:1234"
    assert env["MUNITO_BASE_URL"] == "http://127.0.0.1:1234/munito/v1"
    assert env["HEADLESS_SERVER_URL"] == "http://127.0.0.1:1234"
    assert env["HEADLESS_RUNNER"] == "1"
    assert env["IMAGE_DAILY_NEURONS"] != "1"
    assert env["INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC"] == "1"


def test_scenario_env_allowlist():
    assert runner._scenario_env({"WEB_SEARCH_ENABLED": "1"}) == {"WEB_SEARCH_ENABLED": "1"}
    for key in ("STATE_DIR", "LUMEN_HEADLESS", "HEADLESS_SERVER_URL", "TELEGRAM_API_BASE_URL",
                "BOT_TOKEN", "HTTP_PROXY", "STOP_BUTTON_ENABLED", "WEB_SEARCH_DAILY_LIMIT",
                "WEB_SEARCH_USER_DAILY_LIMIT", "WEB_SEARCH_MONTHLY_LIMIT"):
        with pytest.raises(ValueError):
            runner._scenario_env({key: "x"})


def test_send_webhook_retries_503_and_raises(monkeypatch):
    responses = [(503, b'{"ok": false, "retry": true}'), (200, b'{"ok": true}')]
    calls = []

    def fake_http(url, **kwargs):
        calls.append(url)
        return responses.pop(0)

    monkeypatch.setattr(runner, "_http", fake_http)
    result = runner._send_webhook("http://127.0.0.1:1", {"update_id": 1}, timeout=1.0)
    assert result["status"] == 200 and result["body"] == {"ok": True}
    assert len(calls) == 2

    monkeypatch.setattr(runner, "_http", lambda url, **kwargs: (503, b'{"ok": false}'))
    with pytest.raises(RuntimeError):
        runner._send_webhook("http://127.0.0.1:1", {"update_id": 1}, timeout=0.05)


def test_wait_idle_waits_for_active_provider_request():
    backend = FakeBackend()
    backend.record_provider_call("munito", {"model": "m", "stream": True}, {"mode": "stream", "chunks": ["x"]})
    backend.begin_provider_request()
    done = threading.Event()

    def worker():
        runner._wait_idle(backend, quiet_sec=0.05, timeout=2.0)
        done.set()

    thread = threading.Thread(target=worker)
    thread.start()
    time.sleep(0.2)
    assert not done.is_set()
    backend.end_provider_request()
    thread.join(timeout=2.0)
    assert done.is_set()


def test_wait_idle_raises_on_timeout_with_active_request():
    backend = FakeBackend()
    backend.record_provider_call("munito", {"model": "m", "stream": True}, {"mode": "stream", "chunks": ["x"]})
    backend.begin_provider_request()
    with pytest.raises(RuntimeError, match="wait_idle timed out"):
        runner._wait_idle(backend, quiet_sec=0.05, timeout=0.1)


def test_write_early_failure_handles_unusable_output(tmp_path):
    bad = tmp_path / "invalid.json"
    bad.write_text("{not json", encoding="utf-8")
    out_root = tmp_path / "not_a_dir"
    out_root.write_text("file", encoding="utf-8")
    assert runner.run_scenario(bad, out_root) is False


def test_fake_search_full_html_endpoint():
    backend = FakeBackend()
    backend.search_fixture = {
        "ddg_full_html": (
            '<a class="result__a" href="https://example.com/x">Title</a>'
            '<a class="result__snippet">Snippet</a>'
        ),
    }
    server = FakeServer(backend)
    server.start()
    try:
        status, raw = runner._http(server.base_url + "/search/ddg_html?q=x", timeout=5.0)
        assert status == 200
        body = raw.decode("utf-8")
        assert "result__a" in body and "Title" in body
    finally:
        server.stop()


def test_scenario_json_accepts_utf8_bom(tmp_path):
    path = tmp_path / "bom.json"
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"name": "bom"}).encode("utf-8"))
    assert runner._load_scenario(path)["name"] == "bom"


def test_invalid_scenario_json_reports_failure(tmp_path):
    bad = tmp_path / "invalid.json"
    bad.write_text("{not json", encoding="utf-8")
    out_root = tmp_path / "out"
    assert runner.run_scenario(bad, out_root) is False
    out_dir = out_root / "invalid"
    assert (out_dir / "error.txt").exists()
    transcript = json.loads((out_dir / "transcript.json").read_text(encoding="utf-8"))
    assert transcript["ok"] is False
    assert (out_dir / "transcript.md").exists()


def test_invalid_scenario_schema_reports_failure(tmp_path):
    scenario = tmp_path / "bad_schema.json"
    scenario.write_text(json.dumps({"name": "bad_schema", "providers": ["x"]}), encoding="utf-8")
    out_root = tmp_path / "out"
    assert runner.run_scenario(scenario, out_root) is False
    out_dir = out_root / "bad_schema"
    transcript = json.loads((out_dir / "transcript.json").read_text(encoding="utf-8"))
    assert transcript["ok"] is False and "providers" in transcript["error"]
    assert (out_dir / "error.txt").exists()


def test_scenario_name_rejects_path_traversal(tmp_path):
    out_root = tmp_path / "out"
    out_root.mkdir()
    sentinel = tmp_path / "transcript.json"
    sentinel.write_text("keep me", encoding="utf-8")
    scenario = tmp_path / "traversal.json"
    scenario.write_text(json.dumps({"name": "..", "steps": []}), encoding="utf-8")
    assert runner.run_scenario(scenario, out_root) is False
    assert sentinel.read_text(encoding="utf-8") == "keep me"
    transcript = json.loads((out_root / "traversal" / "transcript.json").read_text(encoding="utf-8"))
    assert transcript["ok"] is False

    for bad_name in ("foo.", "a" * 300):
        bad = tmp_path / "bad_name.json"
        bad.write_text(json.dumps({"name": bad_name, "steps": []}), encoding="utf-8")
        assert runner.run_scenario(bad, out_root) is False


def test_ensure_bot_alive_rejects_exited_process():
    class FakeProcess:
        returncode = 1

        def poll(self):
            return 1

    with pytest.raises(RuntimeError, match="bot process exited"):
        runner._ensure_bot_alive(FakeProcess())
    with pytest.raises(RuntimeError, match="bot process exited"):
        runner._ensure_bot_alive(None)


def test_bot_entry_requires_headless_enabled(monkeypatch):
    monkeypatch.delenv("LUMEN_HEADLESS", raising=False)
    monkeypatch.delenv("HEADLESS_RUNNER", raising=False)
    with pytest.raises(SystemExit):
        bot_entry._require_headless_enabled()
    monkeypatch.setenv("LUMEN_HEADLESS", "1")
    with pytest.raises(SystemExit):
        bot_entry._require_headless_enabled()
    monkeypatch.setenv("HEADLESS_RUNNER", "1")
    bot_entry._require_headless_enabled()


def test_aiohttp_guard_disables_redirects(monkeypatch):
    import aiohttp

    seen = {}

    async def fake_request(self, method, str_or_url, *args, **kwargs):
        seen.update(kwargs)
        return "ok"

    monkeypatch.setattr(aiohttp.ClientSession, "_request", fake_request)
    monkeypatch.setattr(bot_entry, "_AIOHTTP_GUARD_INSTALLED", False)
    bot_entry._install_aiohttp_loopback_guard()
    result = asyncio.run(aiohttp.ClientSession._request(
        None, "GET", "http://127.0.0.1:1/", allow_redirects=True,
    ))
    assert result == "ok"
    assert seen.get("allow_redirects") is False
    monkeypatch.setattr(bot_entry, "_AIOHTTP_GUARD_INSTALLED", False)


def test_base_env_preserves_space_identity_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("SPACE_HOST", "example.hf.space")
    monkeypatch.setenv("SPACE_ID", "demo-space")
    server = SimpleNamespace(base_url="http://127.0.0.1:1234")
    env = runner._base_env(server, tmp_path, 5678)
    assert env["SPACE_HOST"] == "example.hf.space"
    assert env["SPACE_ID"] == "demo-space"


def test_base_env_forces_log_level_info(tmp_path, monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    server = SimpleNamespace(base_url="http://127.0.0.1:1234")
    env = runner._base_env(server, tmp_path, 5678)
    assert env["LOG_LEVEL"] == "INFO"


def test_read_jsonl_and_trace_log_use_tail(tmp_path):
    jsonl = tmp_path / "trace.jsonl"
    jsonl.write_text(
        "\n".join(json.dumps({"n": index}) for index in range(250)) + "\n", encoding="utf-8",
    )
    records = runner._read_jsonl(jsonl)
    assert len(records) == 200 and records[-1]["n"] == 249

    log = tmp_path / "bot.log"
    log.write_text("\n".join(f"line {index}" for index in range(350)) + "\n", encoding="utf-8")
    assert len(runner._read_trace_log(log)) == 350
    lines = runner._read_trace_log(log, limit=300)
    assert len(lines) == 300 and lines[-1] == "line 349"


def test_wait_idle_zero_timeout_reports_timeout():
    with pytest.raises(RuntimeError, match="wait_idle timed out"):
        runner._wait_idle(FakeBackend(), quiet_sec=0.05, timeout=0)


def test_missing_scenario_path_not_doubled_and_clears_stale(tmp_path):
    out_root = tmp_path / "out"
    stale = out_root / "missing"
    stale.mkdir(parents=True)
    (stale / "transcript.json").write_text('{"ok": true}', encoding="utf-8")
    assert runner.main(["--scenario", "missing.json", "--out", str(out_root)]) == 1
    transcript = json.loads((stale / "transcript.json").read_text(encoding="utf-8"))
    assert transcript["ok"] is False
    assert "missing.json" in transcript["error"]
    assert "missing.json.json" not in transcript["error"]


def test_render_markdown_includes_error():
    result = {
        "scenario": "x", "ok": False, "description": "d", "error": "RuntimeError: boom",
        "sent_updates": [], "messages": [], "provider_calls": [], "assertions": [], "trace_logs": [],
    }
    assert "RuntimeError: boom" in runner._render_markdown(result)


def test_keep_run_dir_switch(monkeypatch):
    for value, expected in (("1", True), ("true", True), ("0", False), ("false", False), ("", False)):
        monkeypatch.setenv("HEADLESS_KEEP_RUN_DIR", value)
        assert runner._keep_run_dir() is expected


def test_fake_telegram_status_not_lost_concurrently():
    backend = FakeBackend()
    original = backend._handle_telegram

    def slow(method, params):
        if method == "sendMessage":
            time.sleep(0.1)
        return original(method, params)

    backend._handle_telegram = slow
    threads = [
        threading.Thread(target=lambda: backend.handle_telegram("sendMessage", {"chat_id": 1, "text": "x"})),
        threading.Thread(target=lambda: backend.handle_telegram("getMe", {})),
    ]
    threads[0].start()
    time.sleep(0.02)
    threads[1].start()
    for thread in threads:
        thread.join(timeout=2.0)
    calls = backend.snapshot()["telegram_calls"]
    assert len(calls) == 2
    assert all("status" in call and "ok" in call for call in calls)


def test_payload_has_image_recognizes_munito_and_gemini():
    from eval.headless.fake_server import _payload_has_image

    munito = {"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]}]}
    gemini = {"contents": [{"parts": [
        {"text": "what is this"},
        {"inlineData": {"data": "AAAA", "mime_type": "image/jpeg"}},
    ]}]}
    audio = {"contents": [{"parts": [
        {"inlineData": {"data": "AAAA", "mime_type": "audio/ogg"}},
    ]}]}
    assert _payload_has_image(munito) is True
    assert _payload_has_image(gemini) is True
    assert _payload_has_image(audio) is False


def test_scenario_schema_rejects_bad_provider_responses(tmp_path):
    scenario = tmp_path / "bad_provider.json"
    scenario.write_text(json.dumps({
        "name": "bad_provider",
        "providers": {"munito": {"responses": 7}},
    }), encoding="utf-8")
    out_root = tmp_path / "out"
    assert runner.run_scenario(scenario, out_root) is False
    out_dir = out_root / "bad_provider"
    transcript = json.loads((out_dir / "transcript.json").read_text(encoding="utf-8"))
    assert transcript["ok"] is False and "responses" in transcript["error"]
    assert (out_dir / "error.txt").exists()

    bad_desc = tmp_path / "bad_desc.json"
    bad_desc.write_text(json.dumps({"name": "bad_desc", "description": ["x"], "steps": []}), encoding="utf-8")
    assert runner.run_scenario(bad_desc, out_root) is False
    assert (out_root / "bad_desc" / "transcript.md").exists()

    bad_item = tmp_path / "bad_item.json"
    bad_item.write_text(json.dumps({
        "name": "bad_item",
        "providers": {"munito": {"responses": [None]}},
    }), encoding="utf-8")
    assert runner.run_scenario(bad_item, out_root) is False
    assert "responses[0]" in json.loads(
        (out_root / "bad_item" / "transcript.json").read_text(encoding="utf-8"),
    )["error"]


def test_headless_disables_aiohttp_system_proxies():
    import aiohttp.helpers as helpers

    try:
        httpx2_utils = importlib.import_module("httpx2._utils")
    except Exception:
        httpx2_utils = None
    old_getproxies = helpers.getproxies
    old_bypass = helpers.proxy_bypass
    old_urllib_getproxies = urllib.request.getproxies
    old_httpx2 = getattr(httpx2_utils, "getproxies", None) if httpx2_utils is not None else None
    try:
        bot_entry._disable_aiohttp_system_proxies()
        assert helpers.getproxies() == {}
        assert helpers.proxies_from_env() == {}
        assert urllib.request.getproxies() == {}
        if httpx2_utils is not None:
            assert httpx2_utils.getproxies() == {}
    finally:
        helpers.getproxies = old_getproxies
        helpers.proxy_bypass = old_bypass
        urllib.request.getproxies = old_urllib_getproxies
        if httpx2_utils is not None and old_httpx2 is not None:
            httpx2_utils.getproxies = old_httpx2


def test_fake_send_media_group_parses_media_json():
    from eval.headless.fake_server import _parse_multipart

    media_json = json.dumps([{"type": "photo", "media": "f1"}, {"type": "photo", "media": "f2"}])
    boundary = "bnd"
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n1001\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"media\"\r\n\r\n{media_json}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    fields = _parse_multipart(f"multipart/form-data; boundary={boundary}", body)
    assert isinstance(fields["media"], list) and len(fields["media"]) == 2
    backend = FakeBackend()
    status, payload = backend.handle_telegram("sendMediaGroup", fields)
    assert status == 200 and len(payload["result"]) == 2


def test_fake_server_setup_failure_writes_artifacts(tmp_path, monkeypatch):
    scenario = tmp_path / "setup_fail.json"
    scenario.write_text(json.dumps({"name": "setup_fail", "steps": []}), encoding="utf-8")

    def broken_server(backend):
        raise OSError("bind failed")

    monkeypatch.setattr(runner, "FakeServer", broken_server)
    out_root = tmp_path / "out"
    assert runner.run_scenario(scenario, out_root) is False
    out_dir = out_root / "setup_fail"
    transcript = json.loads((out_dir / "transcript.json").read_text(encoding="utf-8"))
    assert transcript["ok"] is False and "bind failed" in transcript["error"]
    assert (out_dir / "error.txt").exists()


def test_idle_quiet_sec_covers_flood_sleep():
    assert runner._idle_quiet_sec({}) == 1.5
    assert runner._idle_quiet_sec({"TELEGRAM_FLOOD_SLEEP_MAX_SEC": "1"}) == 1.5
    assert runner._idle_quiet_sec({"TELEGRAM_FLOOD_SLEEP_MAX_SEC": "5"}) == 5.5
    assert runner._idle_quiet_sec({"TELEGRAM_FLOOD_SLEEP_MAX_SEC": "bad"}) == 10.5
    assert runner._idle_quiet_sec({"TELEGRAM_FLOOD_SLEEP_MAX_SEC": "0"}) == 10.5
    with pytest.raises(ValueError):
        runner._scenario_env({"TELEGRAM_FLOOD_SLEEP_MAX_SEC": "bad"})
    with pytest.raises(ValueError):
        runner._scenario_env({"TELEGRAM_FLOOD_SLEEP_MAX_SEC": "0"})


def test_cleanup_stale_run_dirs_removes_dead_pid(tmp_path, monkeypatch):
    dead_pid = 999999999
    stale = tmp_path / f"lumen-headless-{dead_pid}-old"
    stale.mkdir()
    (stale / runner._RUN_DIR_MARKER).write_text("", encoding="utf-8")
    (stale / "x").write_text("x", encoding="utf-8")
    kept = tmp_path / f"lumen-headless-{dead_pid}-kept"
    kept.mkdir()
    (kept / runner._RUN_DIR_MARKER).write_text("", encoding="utf-8")
    (kept / ".keep").write_text("", encoding="utf-8")
    live = tmp_path / f"lumen-headless-{os.getpid()}-live"
    live.mkdir()
    (live / runner._RUN_DIR_MARKER).write_text("", encoding="utf-8")
    user_dir = tmp_path / f"lumen-headless-{dead_pid}-reports"
    user_dir.mkdir()
    (user_dir / "keep.txt").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(runner.tempfile, "gettempdir", lambda: str(tmp_path))
    runner._cleanup_stale_run_dirs()
    assert not stale.exists()
    assert kept.exists()
    assert live.exists()
    assert (user_dir / "keep.txt").exists()


def test_scenario_without_name_uses_safe_filename(tmp_path):
    scenario = tmp_path / "my scenario.json"
    # A scenario without assertions is a failure now (nothing was checked), so the
    # filename test needs one trivially true assertion.
    scenario.write_text(
        json.dumps({"steps": [], "assertions": [{"type": "active_message_count", "equals": 0}]}),
        encoding="utf-8",
    )
    assert runner.run_scenario(scenario, tmp_path / "out") is True
    assert (tmp_path / "out" / "scenario" / "transcript.json").exists()


def test_print_safe_survives_legacy_encoding(monkeypatch):
    import io

    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", stream)
    runner._print_safe("[FAIL] 测试")
    stream.flush()
    assert "测试".encode("cp1252", "replace") in buffer.getvalue()


def test_idle_timeout_never_shorter_than_message_budget():
    assert runner._idle_timeout({}) == 95.0
    assert runner._idle_timeout({"MESSAGE_TOTAL_BUDGET_SEC": "30"}) == 35.0
    assert runner._idle_timeout({"MESSAGE_TOTAL_BUDGET_SEC": "60"}) == 65.0
    assert runner._idle_timeout({"MESSAGE_TOTAL_BUDGET_SEC": "bad"}) == 95.0


def test_assertions_with_empty_needles_fail():
    snapshot = {"messages": [{"chat_id": 1, "plain": "x", "text": "x", "deleted": False}],
                "telegram_calls": [], "provider_calls": []}
    state = {"chats": {"1": {"history": [{"content": "anything at all"}]}}}
    checks = [
        {"type": "state_history_contains"},
        {"type": "state_history_contains", "txt": "anything"},
        {"type": "log_contains"},
        {"type": "log_not_contains"},
    ]
    results = runner._evaluate_assertions(checks, snapshot, [], [], state=state)
    assert [item["ok"] for item in results] == [False] * len(checks)
    assert runner._check_condition({"type": "message_text_contains"}, snapshot) is False


def test_scenario_rejects_non_numeric_delay(tmp_path):
    scenario = tmp_path / "bad_delay.json"
    scenario.write_text(json.dumps({
        "name": "bad_delay",
        "providers": {"munito": {"responses": [{"mode": "stream", "chunks": ["x"], "delay_sec": "abc"}]}},
    }), encoding="utf-8")
    assert runner.run_scenario(scenario, tmp_path / "out") is False
    transcript = json.loads((tmp_path / "out" / "bad_delay" / "transcript.json").read_text(encoding="utf-8"))
    assert "delay_sec" in transcript["error"]


def test_list_survives_malformed_scenario(tmp_path, monkeypatch, capsys):
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "not_object.json").write_text("[]", encoding="utf-8")
    (tmp_path / "good.json").write_text(json.dumps({"description": "fine"}), encoding="utf-8")
    monkeypatch.setattr(runner, "SCENARIOS_DIR", tmp_path)
    assert runner.main(["--list"]) == 0
    output = capsys.readouterr().out
    assert "good: fine" in output
    assert "broken: ERROR" in output and "broken.json" in output
    assert "not_object: ERROR" in output


def test_assertions_with_missing_fields_fail():
    snapshot = {"messages": [{"chat_id": 1, "plain": "x", "text": "x", "deleted": False}],
                "telegram_calls": [], "provider_calls": []}
    checks = [
        {"type": "final_text_contains"},
        {"type": "active_message_count"},
        {"type": "provider_call_count", "provider": "munito"},
        {"type": "provider_call_has_image", "provider": "munito"},
        {"type": "telegram_call_count", "method": "sendMessage", "equal": 1},
        {"type": "telegram_retry_observed"},
    ]
    results = runner._evaluate_assertions(checks, snapshot, [], [])
    assert [item["ok"] for item in results] == [False] * len(checks)


def test_fake_pollinations_honors_provider_script():
    backend = FakeBackend()
    backend.configure({"pollinations": {"responses": [
        {"mode": "error", "status": 500, "message": "scripted failure"},
    ]}})
    server = FakeServer(backend)
    server.start()
    try:
        status, _raw = runner._http(server.base_url + "/pollinations/prompt/test", timeout=5.0)
        assert status == 500
        call = backend.snapshot()["provider_calls"][0]
        assert call["provider"] == "pollinations" and call["kind"] == "error" and call["status"] == 500
    finally:
        server.stop()


def test_headless_harness_passes_ruff_lint():
    files = [
        _REPO_ROOT / "eval" / "headless" / name
        for name in ("bot_entry.py", "fake_server.py", "runner.py")
    ]
    result = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--config", str(_REPO_ROOT / "ruff.toml"),
         *[str(path) for path in files]],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_assertion_failure_writes_error_txt(tmp_path):
    scenario = tmp_path / "assert_fail.json"
    scenario.write_text(json.dumps({
        "name": "assert_fail",
        "providers": {"munito": {"responses": [
            {"mode": "stream", "chunks": ["Hi"], "delay_sec": 0.01, "finish_reason": "stop"},
        ]}},
        "steps": [
            {"action": "message", "text": "Say hello in a few words."},
            {"action": "wait_idle"},
        ],
        "assertions": [{"type": "final_text_contains", "text": "never produced"}],
    }), encoding="utf-8")
    out_root = tmp_path / "out"
    assert runner.run_scenario(scenario, out_root) is False
    out_dir = out_root / "assert_fail"
    transcript = json.loads((out_dir / "transcript.json").read_text(encoding="utf-8"))
    assert transcript["ok"] is False
    assert "assertion failed" in transcript["error"]
    assert "assertion failed" in (out_dir / "error.txt").read_text(encoding="utf-8")
    assert "assertion failed" in (out_dir / "transcript.md").read_text(encoding="utf-8")


def test_failed_scenario_overwrites_stale_artifacts(tmp_path):
    out_root = tmp_path / "out"
    out_dir = out_root / "bad"
    out_dir.mkdir(parents=True)
    (out_dir / "transcript.json").write_text('{"ok": true}', encoding="utf-8")
    scenario = tmp_path / "bad.json"
    scenario.write_text(json.dumps({"name": "bad", "steps": [{"action": "bogus"}]}), encoding="utf-8")
    assert runner.run_scenario(scenario, out_root) is False
    transcript = json.loads((out_dir / "transcript.json").read_text(encoding="utf-8"))
    assert transcript["ok"] is False
    assert "unknown scenario action" in transcript["error"]
    assert (out_dir / "transcript.md").exists()
    assert (out_dir / "trace.json").exists()
    assert (out_dir / "error.txt").exists()


def test_loopback_url_validation():
    assert bot_entry._validate_server_url("http://127.0.0.1:1234/") == "http://127.0.0.1:1234"
    assert bot_entry._is_loopback_url("http://localhost:1234") is True
    for bad in ("http://127.0.0.2:1234", "http://example.com", "https://10.0.0.1",
                "http://[::1]:1234", "http://127.0.0.1", "http://127.0.0.1:",
                "http://127.0.0.1:abc", "http://127.0.0.1:99999", ""):
        assert bot_entry._is_loopback_url(bad) is False
        with pytest.raises(SystemExit):
            bot_entry._validate_server_url(bad)


def test_assertions_retry_and_image_payload():
    snapshot = {
        "messages": [],
        "telegram_calls": [
            {"method": "editMessageText", "status": 429, "params": {"text": "a"}},
            {"method": "editMessageText", "status": 200, "params": {"text": "b"}},
        ],
        "provider_calls": [{"provider": "munito", "has_image": False}],
    }
    checks = [
        {"type": "telegram_retry_observed", "method": "editMessageText",
         "failed_status": 429, "success_status": 200},
        {"type": "provider_call_has_image", "provider": "munito", "min": 1},
    ]
    results = runner._evaluate_assertions(checks, snapshot, [], [])
    assert [item["ok"] for item in results] == [False, False]

    snapshot["telegram_calls"].append(
        {"method": "editMessageText", "status": 200, "params": {"text": "a"}},
    )
    snapshot["provider_calls"].append({"provider": "munito", "has_image": True})
    results = runner._evaluate_assertions(checks, snapshot, [], [])
    assert [item["ok"] for item in results] == [True, True]


def test_headless_runner_search_scenario_has_no_blocked_html_request(tmp_path):
    scenario = _REPO_ROOT / "eval" / "headless" / "scenarios" / "search_fresh_answer.json"
    assert runner.run_scenario(scenario, tmp_path) is True
    transcript = json.loads((tmp_path / "search_fresh_answer" / "transcript.json").read_text(encoding="utf-8"))
    assert transcript["ok"] is True
    assert not any("DuckDuckGo html failed" in line for line in transcript["trace_logs"])
