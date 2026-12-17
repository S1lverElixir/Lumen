"""Run a named headless scenario against the real bot code on loopback fakes.

Usage:
    python eval/headless/runner.py --list
    python eval/headless/runner.py --scenario plain_stream
    python eval/headless/runner.py --all
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parents[1]
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from fake_server import FakeBackend, FakeServer, free_port  # noqa: E402

SCENARIOS_DIR = _HERE / "scenarios"
OWNER_ID = 9001
USER_ID = 1001
ADMIN_SEED = "headless-seed-not-a-secret"
BOT_TOKEN = "123456:headless-token"
BOT_USERNAME = "lumen_headless_bot"
WEBHOOK_SECRET = hashlib.sha256(ADMIN_SEED.encode()).hexdigest()[:32]
ADMIN_KEY = hashlib.sha256(ADMIN_SEED.encode() + b"admin_panel").hexdigest()[:24]

_SCRUB_KEYS = {
    "BOT_TOKEN", "TELEGRAM_TOKEN", "TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY",
    "GROQ_API_KEY", "ADMIN_SECRET_SEED", "MUNITO_API_KEY", "WEBHOOK_SECRET",
    "ADMIN_PANEL_KEY", "UPSTASH_REDIS_REST_TOKEN", "LUMEN_PROXY_SECRET",
    "CLOUDFLARE_API_TOKEN", "TAVILY_API_KEY", "BRAVE_API_KEY", "EXA_API_KEY",
    "YOUTUBE_API_KEY", "DEV_TRACE_SALT", "UPSTASH_REDIS_REST_URL", "SENTRY_DSN",
    "TEST_BOT_TOKEN", "STATE_BACKUP_TOKEN", "DENO_DEPLOY_TOKEN", "OPENCODE_CLI",
}


def _dechunk(raw: bytes) -> bytes:
    result = bytearray()
    while raw:
        line_end = raw.find(b"\r\n")
        if line_end < 0:
            break
        size_text = raw[:line_end].split(b";", 1)[0].strip()
        try:
            size = int(size_text, 16)
        except ValueError:
            break
        raw = raw[line_end + 2:]
        if size == 0:
            break
        result.extend(raw[:size])
        raw = raw[size + 2:]
    return bytes(result)


def _http(url: str, *, method: str = "GET", payload: dict | None = None,
          headers: dict[str, str] | None = None, timeout: float = 10.0) -> tuple[int, bytes]:
    """Minimal loopback HTTP client: connects by IP literal without DNS."""
    parsed = urlsplit(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    body = b""
    req_headers = {"Host": f"{host}:{port}", "Connection": "close"}
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    for key, value in (headers or {}).items():
        req_headers[key] = value
    if body:
        req_headers["Content-Length"] = str(len(body))
    head = f"{method} {path} HTTP/1.1\r\n" + "".join(
        f"{key}: {value}\r\n" for key, value in req_headers.items()
    ) + "\r\n"
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        sock.sendall(head.encode("utf-8") + body)
        chunks = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    finally:
        sock.close()
    raw = b"".join(chunks)
    header_end = raw.find(b"\r\n\r\n")
    if header_end < 0:
        raise RuntimeError("malformed HTTP response")
    header_text = raw[:header_end].decode("latin-1")
    body_bytes = raw[header_end + 4:]
    status_line = header_text.split("\r\n", 1)[0]
    status = int(status_line.split(" ", 2)[1])
    response_headers = {}
    for line in header_text.split("\r\n")[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            response_headers[key.strip().lower()] = value.strip()
    if response_headers.get("transfer-encoding", "").lower() == "chunked":
        body_bytes = _dechunk(body_bytes)
    elif "content-length" in response_headers:
        body_bytes = body_bytes[:int(response_headers["content-length"])]
    return status, body_bytes


def _json_body(raw: bytes) -> object:
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return raw.decode("utf-8", "replace")


def _base_env(server: FakeServer, run_dir: Path, bot_port: int) -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if key in _SCRUB_KEYS or key.startswith("SPACE_") or key.endswith("_API_KEY") or key.endswith("_TOKEN"):
            env.pop(key, None)
    state_dir = run_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    env.update({
        "PYTHONPATH": str(_REPO_ROOT),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "BOT_TOKEN": BOT_TOKEN,
        "BOT_USERNAME": BOT_USERNAME,
        "OWNER_ID": str(OWNER_ID),
        "ADMIN_SECRET_SEED": ADMIN_SEED,
        "STATE_DIR": str(state_dir),
        "BOT_LOG_PATH": str(run_dir / "bot.log"),
        "DEV_TRACE_PATH": str(run_dir / "devtrace.jsonl"),
        "DEV_TRACE_SALT": "headless-trace-salt",
        "TELEGRAM_API_BASE_URL": server.base_url,
        "TELEGRAM_API_BASE_URL_FALLBACKS": "",
        "TELEGRAM_API_SMALL_BODY_HOSTS": "",
        "MUNITO_BASE_URL": server.base_url + "/munito/v1",
        "MUNITO_API_KEY": "headless-munito-key",
        "MUNITO_ENABLED": "1",
        "GEMINI_API_KEY": "headless-gemini-key",
        "GROQ_API_KEY": "headless-groq-key",
        "LUMEN_PROXY_SECRET": "",
        "UPSTASH_REDIS_REST_URL": "",
        "UPSTASH_REDIS_REST_TOKEN": "",
        "SENTRY_DSN": "",
        "CLOUDFLARE_API_TOKEN": "headless-cloudflare-token",
        "CLOUDFLARE_ACCOUNT_ID": "headless-account",
        "TAVILY_API_KEY": "",
        "BRAVE_API_KEY": "",
        "EXA_API_KEY": "",
        "YOUTUBE_API_KEY": "",
        "WEB_SEARCH_ENABLED": "0",
        "READ_PAGE_ENABLED": "0",
        "READ_PAGE_AUTO": "0",
        "AGENT_TURN_ENABLED": "0",
        "GEMINI_AGENT_TURN_ENABLED": "0",
        "EFFORT_AUTO": "0",
        "RICH_MESSAGES_ENABLED": "1",
        "STOP_BUTTON_ENABLED": "1",
        "STOP_COMMAND_ENABLED": "1",
        "RATE_LIMIT_MAX_REQUESTS": "1000",
        "DAILY_USER_MESSAGE_LIMIT": "1000",
        "DAILY_USER_GEMINI_LIMIT": "1000",
        "DAILY_USER_DRAW_LIMIT": "1000",
        "DAILY_USER_TTS_LIMIT": "1000",
        "MUNITO_DAILY_LIMIT": "10000",
        "IMAGE_DAILY_LIMIT": "1000",
        "STREAM_PAINT_TICK_SEC": "0.05",
        "STREAM_PAINT_TICK_GROUP_SEC": "0.05",
        "STREAM_EDIT_MIN_INTERVAL_SEC": "0",
        "STREAM_EDIT_MIN_INTERVAL_GROUP_SEC": "0",
        "STREAM_TYPING_TICK_SEC": "0.01",
        "STREAM_TYPING_STEP_RTT_SEC": "0",
        "STREAM_TYPING_MAX_CATCHUP_SEC": "1",
        "STREAM_TYPING_MAX_CATCHUP_GROUP_SEC": "1",
        "FIRST_CHUNK_TIMEOUT_SEC": "2",
        "ROUTE_MODEL_TIMEOUT_SEC": "5",
        "ROUTE_TOTAL_BUDGET_SEC": "15",
        "MESSAGE_TOTAL_BUDGET_SEC": "30",
        "TELEGRAM_REQUEST_TIMEOUT": "5",
        "TELEGRAM_FLOOD_SLEEP_MAX_SEC": "1",
        "CHAT_LOCK_TIMEOUT_SEC": "10",
        "LUMEN_HEADLESS": "1",
        "LUMEN_HEADLESS_HOST": "127.0.0.1",
        "LUMEN_HEADLESS_PORT": str(bot_port),
        "HEADLESS_SERVER_URL": server.base_url,
    })
    return env


def _snapshot(backend: FakeBackend) -> dict:
    return backend.snapshot()


def _active_messages(snapshot: dict, chat_id: int | None = None) -> list[dict]:
    result = []
    for message in snapshot.get("messages", []):
        if message.get("deleted"):
            continue
        if chat_id is not None and message.get("chat_id") != chat_id:
            continue
        result.append(message)
    return result


def _telegram_methods(snapshot: dict) -> list[str]:
    return [str(call.get("method") or "") for call in snapshot.get("telegram_calls", [])]


def _provider_counts(snapshot: dict, provider: str) -> int:
    return sum(1 for call in snapshot.get("provider_calls", []) if call.get("provider") == provider)


def _check_condition(condition: dict, snapshot: dict) -> bool:
    kind = str(condition.get("type") or "")
    chat_id = condition.get("chat_id")
    if kind == "telegram_call_exists":
        return condition.get("method") in _telegram_methods(snapshot)
    if kind == "telegram_call_count":
        count = _telegram_methods(snapshot).count(str(condition.get("method") or ""))
        return count >= int(condition.get("min", 1))
    if kind == "provider_call_count":
        return _provider_counts(snapshot, str(condition.get("provider") or "")) >= int(condition.get("min", 1))
    if kind in ("message_text_contains", "final_text_contains"):
        needle = str(condition.get("text") or "")
        return any(needle in str(m.get("plain") or "") or needle in str(m.get("text") or "")
                   for m in _active_messages(snapshot, chat_id))
    if kind == "active_message_count":
        count = len(_active_messages(snapshot, chat_id))
        return count >= int(condition.get("min", 1))
    return False


def _wait_for(condition: dict, backend: FakeBackend, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _check_condition(condition, _snapshot(backend)):
            return True
        time.sleep(0.05)
    return False


def _wait_idle(backend: FakeBackend, *, quiet_sec: float = 0.7, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    started = time.monotonic()
    last_total = -1
    last_change = time.monotonic()
    while time.monotonic() < deadline:
        snapshot = _snapshot(backend)
        total = len(snapshot.get("telegram_calls", [])) + len(snapshot.get("provider_calls", []))
        now = time.monotonic()
        if total != last_total:
            last_total = total
            last_change = now
        if now - last_change >= quiet_sec and (now - started >= quiet_sec):
            if total > 0 or now - started >= min(1.0, timeout):
                return
        time.sleep(0.05)


def _make_update(step: dict, update_id: int, message_id: int) -> dict:
    user_id = int(step.get("user_id", USER_ID))
    chat_type = str(step.get("chat_type") or "private")
    chat_id = int(step.get("chat_id", user_id))
    username = str(step.get("username") or "tester")
    first_name = str(step.get("first_name") or "Tester")
    if chat_type == "private":
        chat = {"id": chat_id, "type": "private", "first_name": first_name, "username": username}
    else:
        chat = {"id": chat_id, "type": chat_type, "title": str(step.get("title") or "Headless Group")}
    message: dict[str, object] = {
        "message_id": message_id,
        "date": int(time.time()),
        "chat": chat,
        "from": {"id": user_id, "is_bot": False, "first_name": first_name, "username": username},
    }
    if step.get("photo"):
        message["photo"] = [{
            "file_id": str(step.get("photo_file_id") or "photo1"),
            "file_unique_id": "photo_unique_1",
            "width": 1, "height": 1, "file_size": 68,
        }]
    if step.get("voice"):
        message["voice"] = {
            "file_id": str(step.get("voice_file_id") or "voice1"),
            "file_unique_id": "voice_unique_1",
            "duration": 1, "mime_type": "audio/ogg", "file_size": 120,
        }
    if step.get("document"):
        message["document"] = {
            "file_id": str(step.get("document_file_id") or "document1"),
            "file_unique_id": "document_unique_1",
            "file_name": "notes.txt", "mime_type": "text/plain", "file_size": 64,
        }
    if step.get("caption") is not None:
        message["caption"] = str(step.get("caption"))
    else:
        message["text"] = str(step.get("text") or "")
    return {"update_id": update_id, "message": message}


def _send_webhook(bot_url: str, update: dict) -> dict:
    last = None
    for _ in range(5):
        status, raw = _http(
            bot_url + "/webhook", method="POST", payload=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": WEBHOOK_SECRET}, timeout=10.0,
        )
        last = {"status": status, "body": _json_body(raw)}
        if status != 503:
            return last
        time.sleep(0.2)
    return last or {"status": 0, "body": None}


def _wait_ready(bot_url: str, process: subprocess.Popen, run_dir: Path, timeout: float = 40.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"bot exited early with code {process.returncode}")
        try:
            status, raw = _http(bot_url + "/", timeout=1.0)
            body = _json_body(raw)
            if status == 200 and isinstance(body, dict) and body.get("ready"):
                return
        except Exception:
            pass
        time.sleep(0.15)
    raise RuntimeError("bot did not become ready in time")


def _read_jsonl(path: Path, limit: int = 200) -> list[dict]:
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except Exception:
            continue
        if isinstance(value, dict):
            records.append(value)
        if len(records) >= limit:
            break
    return records


def _read_trace_log(path: Path, limit: int = 300) -> list[str]:
    if not path.exists():
        return []
    tags = ("[router]", "[stream]", "[stop]", "[gemini]", "[munito]", "[webhook]", "[setup]",
            "[telegram]", "[update]", "[chat]", "[search]", "[web-search]", "[draw]", "[media]",
            "[groq]", "[cloudflare]")
    lines = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if any(tag in line for tag in tags):
            lines.append(line)
        if len(lines) >= limit:
            break
    return lines


def _evaluate_assertions(assertions: list[dict], snapshot: dict, devtrace: list[dict],
                         logs: list[str]) -> list[dict]:
    results = []
    for item in assertions:
        kind = str(item.get("type") or "")
        chat_id = item.get("chat_id")
        ok = False
        detail = ""
        if kind in ("final_text_contains", "message_text_contains"):
            needle = str(item.get("text") or "")
            ok = any(needle in str(m.get("plain") or "") or needle in str(m.get("text") or "")
                     for m in _active_messages(snapshot, chat_id))
            detail = f"looking for {needle!r} in active messages"
        elif kind == "final_text_not_contains":
            needle = str(item.get("text") or "")
            ok = not any(needle in str(m.get("plain") or "") or needle in str(m.get("text") or "")
                         for m in _active_messages(snapshot, chat_id))
            detail = f"forbidding {needle!r} in active messages"
        elif kind in ("active_message_count", "message_count"):
            count = len(_active_messages(snapshot, chat_id))
            low = item.get("min", item.get("equals"))
            high = item.get("max", item.get("equals"))
            ok = True
            if low is not None:
                ok = ok and count >= int(low)
            if high is not None:
                ok = ok and count <= int(high)
            detail = f"active messages={count} min={low} max={high}"
        elif kind == "telegram_call_exists":
            method = str(item.get("method") or "")
            count = _telegram_methods(snapshot).count(method)
            ok = count >= int(item.get("min_count", 1))
            detail = f"{method} calls={count}"
        elif kind == "telegram_call_count":
            method = str(item.get("method") or "")
            count = _telegram_methods(snapshot).count(method)
            low = item.get("min", item.get("equals"))
            high = item.get("max", item.get("equals"))
            ok = True
            if low is not None:
                ok = ok and count >= int(low)
            if high is not None:
                ok = ok and count <= int(high)
            detail = f"{method} calls={count} min={low} max={high}"
        elif kind == "provider_call_count":
            provider = str(item.get("provider") or "")
            count = _provider_counts(snapshot, provider)
            low = item.get("min", item.get("equals"))
            high = item.get("max", item.get("equals"))
            ok = True
            if low is not None:
                ok = ok and count >= int(low)
            if high is not None:
                ok = ok and count <= int(high)
            detail = f"{provider} calls={count} min={low} max={high}"
        elif kind == "devtrace_latest_field":
            answers = [record for record in devtrace if record.get("kind") == "answer"]
            field = str(item.get("field") or "")
            value = answers[-1].get(field) if answers else None
            ok = value == item.get("equals")
            detail = f"latest answer {field}={value!r} expected={item.get('equals')!r}"
        elif kind == "devtrace_flag":
            answers = [record for record in devtrace if record.get("kind") == "answer"]
            flags = answers[-1].get("flags") if answers else {}
            flag = str(item.get("flag") or "")
            value = flags.get(flag) if isinstance(flags, dict) else None
            ok = value == item.get("equals")
            detail = f"latest answer flags[{flag}]={value!r} expected={item.get('equals')!r}"
        elif kind == "log_contains":
            needle = str(item.get("text") or "")
            ok = any(needle in line for line in logs)
            detail = f"log contains {needle!r}"
        elif kind == "log_not_contains":
            needle = str(item.get("text") or "")
            ok = not any(needle in line for line in logs)
            detail = f"log forbids {needle!r}"
        else:
            detail = f"unknown assertion type {kind!r}"
        results.append({"type": kind, "ok": bool(ok), "detail": detail, "spec": item})
    return results


def _render_markdown(result: dict) -> str:
    lines = [f"# Headless scenario: {result['scenario']}", ""]
    lines.append(f"Status: {'PASS' if result['ok'] else 'FAIL'}")
    lines.append("")
    if result.get("description"):
        lines.append(result["description"])
        lines.append("")
    lines.append("## Sent updates")
    lines.append("")
    for item in result.get("sent_updates", []):
        lines.append(f"- update {item['update_id']} (HTTP {item['response'].get('status')}): `{item.get('text', '')}`")
    lines.append("")
    lines.append("## Chat transcript")
    lines.append("")
    for message in result.get("messages", []):
        state = "deleted" if message.get("deleted") else "active"
        lines.append(f"- chat {message['chat_id']} message {message['message_id']} [{state}], edits={message['edit_count']}")
        lines.append("")
        lines.append("```text")
        lines.append(str(message.get("plain") or ""))
        lines.append("```")
        if message.get("edits"):
            lines.append(f"  edit timeline: {', '.join(str(e.get('plain', ''))[:40] for e in message['edits'][:8])}")
        lines.append("")
    lines.append("## Provider calls")
    lines.append("")
    for call in result.get("provider_calls", []):
        lines.append(f"- {call.get('at')}s {call.get('provider')} model={call.get('model')} kind={call.get('kind')} status={call.get('status')}")
    lines.append("")
    lines.append("## Assertions")
    lines.append("")
    for check in result.get("assertions", []):
        mark = "ok" if check.get("ok") else "FAIL"
        lines.append(f"- [{mark}] {check.get('detail')}")
    lines.append("")
    lines.append("## Trace highlights")
    lines.append("")
    for line in result.get("trace_logs", [])[-40:]:
        lines.append(f"- {line}")
    lines.append("")
    return "\n".join(lines)


def run_scenario(path: Path, out_root: Path) -> bool:
    scenario = json.loads(path.read_text(encoding="utf-8"))
    name = str(scenario.get("name") or path.stem)
    backend = FakeBackend()
    backend.configure(scenario.get("providers") or {})
    backend.telegram_faults = list(scenario.get("telegram_faults") or [])
    backend.limits = dict(scenario.get("telegram_limits") or {})
    backend.search_fixture = dict(scenario.get("search") or {})
    server = FakeServer(backend)
    server.start()
    bot_port = free_port()
    bot_url = f"http://127.0.0.1:{bot_port}"
    run_dir = Path(tempfile.mkdtemp(prefix=f"lumen-headless-{name}-"))
    process: subprocess.Popen | None = None
    subprocess_log = run_dir / "subprocess.log"
    try:
        env = _base_env(server, run_dir, bot_port)
        for key, value in (scenario.get("env") or {}).items():
            env[str(key)] = str(value)
        with open(subprocess_log, "wb") as log_handle:
            process = subprocess.Popen(
                [sys.executable, "-u", str(_HERE / "bot_entry.py")],
                cwd=str(run_dir), env=env, stdout=log_handle, stderr=subprocess.STDOUT,
            )
        _wait_ready(bot_url, process, run_dir)

        update_counter = int(scenario.get("first_update_id", 1))
        incoming_message_id = 100
        sent_updates: list[dict] = []
        for step in scenario.get("steps", []):
            action = str(step.get("action") or "")
            if action == "message":
                update_id = int(step.get("update_id", update_counter))
                update_counter = max(update_counter, update_id + 1)
                message_id = int(step.get("message_id", incoming_message_id))
                incoming_message_id = max(incoming_message_id, message_id + 1)
                update = _make_update(step, update_id, message_id)
                response = _send_webhook(bot_url, update)
                sent_updates.append({
                    "update_id": update_id,
                    "text": step.get("text", ""),
                    "chat_id": update["message"]["chat"]["id"],
                    "user_id": update["message"]["from"]["id"],
                    "response": response,
                })
            elif action == "sleep":
                time.sleep(float(step.get("seconds", 0.5)))
            elif action == "wait_for":
                condition = dict(step.get("condition") or {})
                timeout = float(step.get("timeout_sec", 15.0))
                if not _wait_for(condition, backend, timeout):
                    raise RuntimeError(f"wait_for timed out: {condition!r}")
            elif action == "wait_idle":
                _wait_idle(
                    backend,
                    quiet_sec=float(step.get("quiet_sec", 0.7)),
                    timeout=float(step.get("timeout_sec", 30.0)),
                )
            else:
                raise RuntimeError(f"unknown scenario action {action!r}")

        _wait_idle(backend, quiet_sec=0.8, timeout=30.0)
        time.sleep(0.2)
        snapshot = _snapshot(backend)
        devtrace = _read_jsonl(run_dir / "devtrace.jsonl")
        trace_logs = _read_trace_log(run_dir / "bot.log")
        state: object = None
        try:
            status, raw = _http(
                bot_url + "/export_state", headers={"Authorization": f"Bearer {ADMIN_KEY}"}, timeout=10.0,
            )
            if status == 200:
                state = _json_body(raw)
        except Exception as exc:
            state = {"error": type(exc).__name__}
        assertions = _evaluate_assertions(
            list(scenario.get("assertions") or []), snapshot, devtrace, trace_logs,
        )
        ok = all(item["ok"] for item in assertions)
        result = {
            "scenario": name,
            "description": scenario.get("description") or "",
            "ok": ok,
            "sent_updates": sent_updates,
            "messages": snapshot.get("messages", []),
            "telegram_calls": snapshot.get("telegram_calls", []),
            "provider_calls": snapshot.get("provider_calls", []),
            "devtrace": devtrace,
            "trace_logs": trace_logs,
            "assertions": assertions,
            "state": state,
            "run_dir": str(run_dir),
        }
        out_dir = out_root / name
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "transcript.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        (out_dir / "transcript.md").write_text(_render_markdown(result), encoding="utf-8")
        (out_dir / "trace.json").write_text(json.dumps({
            "scenario": name,
            "provider_calls": result["provider_calls"],
            "devtrace": devtrace,
            "logs": trace_logs,
            "telegram_calls": result["telegram_calls"],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        (out_dir / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        for log_name in ("bot.log", "subprocess.log"):
            source = run_dir / log_name
            if source.exists():
                shutil.copyfile(source, out_dir / log_name)
        print(f"[{'PASS' if ok else 'FAIL'}] {name} -> {out_dir}")
        for check in assertions:
            if not check["ok"]:
                print(f"  FAIL: {check['detail']}")
        return ok
    except Exception as exc:
        out_dir = out_root / name
        out_dir.mkdir(parents=True, exist_ok=True)
        tail = ""
        for candidate in (run_dir / "bot.log", subprocess_log):
            if candidate.exists():
                tail += f"\n--- {candidate.name} ---\n" + candidate.read_text(encoding="utf-8", errors="replace")[-4000:]
        (out_dir / "error.txt").write_text(f"{type(exc).__name__}: {exc}\n{tail}", encoding="utf-8")
        print(f"[FAIL] {name}: {type(exc).__name__}: {exc}")
        print(f"  see {out_dir / 'error.txt'}")
        return False
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        server.stop()
        if not os.environ.get("HEADLESS_KEEP_RUN_DIR"):
            shutil.rmtree(run_dir, ignore_errors=True)


def _scenario_paths(selected: list[str]) -> list[Path]:
    paths = []
    for item in selected:
        candidate = Path(item)
        if candidate.exists():
            paths.append(candidate)
        else:
            paths.append(SCENARIOS_DIR / f"{item}.json")
    return paths


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run headless Lumen scenarios on loopback fakes")
    parser.add_argument("--list", action="store_true", help="list bundled scenarios")
    parser.add_argument("--scenario", action="append", default=[], help="scenario name or path (repeatable)")
    parser.add_argument("--all", action="store_true", help="run every bundled scenario")
    parser.add_argument("--out", default="", help="output directory (default: temp/lumen-headless)")
    args = parser.parse_args(argv)

    if args.list:
        for path in sorted(SCENARIOS_DIR.glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            print(f"{path.stem}: {data.get('description', '')}")
        return 0

    selected = list(args.scenario)
    if args.all:
        selected.extend(sorted(p.stem for p in SCENARIOS_DIR.glob("*.json")))
    if not selected:
        parser.print_help()
        return 2
    out_root = Path(args.out) if args.out else Path(tempfile.gettempdir()) / "lumen-headless"
    paths = _scenario_paths(selected)
    results = []
    for path in paths:
        if not path.exists():
            print(f"[FAIL] scenario not found: {path}")
            results.append(False)
            continue
        results.append(run_scenario(path, out_root))
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
