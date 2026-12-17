"""Tests for the loopback headless harness under eval/headless."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from eval.headless.fake_server import FakeBackend, FakeServer  # noqa: E402
from eval.headless import runner  # noqa: E402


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

    monkeypatch.setenv("LUMEN_HEADLESS", "1")
    monkeypatch.delenv("SPACE_ID", raising=False)
    monkeypatch.delenv("SPACE_HOST", raising=False)
    monkeypatch.setenv("LUMEN_HEADLESS_HOST", "127.0.0.1")
    monkeypatch.setenv("LUMEN_HEADLESS_PORT", "12345")
    assert bot._headless_endpoint() == ("127.0.0.1", 12345)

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
