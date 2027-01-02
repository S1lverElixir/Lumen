"""Run a named headless scenario against the real bot code on loopback fakes.

Usage:
    python eval/headless/runner.py --list
    python eval/headless/runner.py --scenario plain_stream
    python eval/headless/runner.py --all
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parents[1]
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from fake_server import HEADLESS_PROXY_SECRET, FakeBackend, FakeServer, free_port  # noqa: E402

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
    "CLOUDFLARE_API_TOKEN", "DEV_TRACE_SALT", "UPSTASH_REDIS_REST_URL", "SENTRY_DSN",
    "TEST_BOT_TOKEN", "STATE_BACKUP_TOKEN", "DENO_DEPLOY_TOKEN", "OPENCODE_CLI",
}

_TRANSPORT_ENV_KEYS = {
    "TELEGRAM_API_BASE_URL", "TELEGRAM_API_BASE_URL_FALLBACKS", "TELEGRAM_API_SMALL_BODY_HOSTS",
    "TIKWM_API_BASE_URL", "TIKWM_API_BASE_URL_FALLBACKS", "CLOUDFLARE_AI_BASE_URL",
    "CLOUDFLARE_IMAGE_MODEL", "CLOUDFLARE_EDIT_MODEL", "POLLINATIONS_IMAGE_MODEL",
    "IMAGE_APP_REFERRER", "MUNITO_BASE_URL", "MUNITO_ENABLED",
}

_PROXY_ENV_KEYS = frozenset({
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
})

_ENV_PASSTHROUGH = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC",
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "USERNAME", "USER", "LOGNAME",
    "LANG", "LC_ALL", "LC_CTYPE", "SPACE_ID", "SPACE_HOST",
})

_SCENARIO_ENV_ALLOWED = frozenset({
    "WEB_SEARCH_ENABLED", "WEB_SEARCH_MAX_RESULTS", "WEB_SEARCH_TIMEOUT_SEC",
    "WEB_SEARCH_FACT_APIS", "WEB_SEARCH_AGENT_MAX_RESULTS",
    "READ_PAGE_ENABLED", "READ_PAGE_AUTO", "READ_PAGE_MAX_CHARS", "READ_PAGE_TIMEOUT_SEC",
    "AGENT_TURN_ENABLED", "GEMINI_AGENT_TURN_ENABLED", "AGENT_MAX_SEARCHES", "EFFORT_AUTO",
    "MUNITO_ENABLED", "RICH_MESSAGES_ENABLED", "STOP_COMMAND_ENABLED",
    "RATE_LIMIT_MAX_REQUESTS", "RATE_LIMIT_WINDOW_SEC",
    "DAILY_USER_MESSAGE_LIMIT", "DAILY_USER_GEMINI_LIMIT",
    "DAILY_USER_DRAW_LIMIT", "DAILY_USER_TTS_LIMIT", "DAILY_USER_STT_LIMIT",
    "DAILY_USER_SEARCH_LIMIT", "DAILY_USER_TIKTOK_LIMIT",
    "DAILY_USER_TIKTOK_BYTES_LIMIT", "TIKTOK_DAILY_BYTES_LIMIT",
    "MUNITO_DAILY_LIMIT", "IMAGE_DAILY_LIMIT",
    "STREAM_PAINT_TICK_SEC", "STREAM_PAINT_TICK_GROUP_SEC",
    "STREAM_EDIT_MIN_INTERVAL_SEC", "STREAM_EDIT_MIN_INTERVAL_GROUP_SEC",
    "STREAM_TYPING_TICK_SEC", "STREAM_TYPING_STEP_RTT_SEC",
    "STREAM_TYPING_MAX_CATCHUP_SEC", "STREAM_TYPING_MAX_CATCHUP_GROUP_SEC",
    "FIRST_CHUNK_TIMEOUT_SEC", "ROUTE_MODEL_TIMEOUT_SEC", "ROUTE_TOTAL_BUDGET_SEC",
    "MESSAGE_TOTAL_BUDGET_SEC", "TELEGRAM_REQUEST_TIMEOUT",
    "TELEGRAM_FLOOD_SLEEP_MAX_SEC", "CHAT_LOCK_TIMEOUT_SEC", "LOG_LEVEL",
})

_ARTIFACT_NAMES = (
    "transcript.json", "transcript.md", "trace.json", "state.json",
    "bot.log", "subprocess.log", "error.txt",
)


def _keep_run_dir() -> bool:
    return os.environ.get("HEADLESS_KEEP_RUN_DIR", "").strip().lower() in ("1", "true", "yes", "on")


def _clear_artifacts(out_dir: Path) -> None:
    for artifact in _ARTIFACT_NAMES:
        try:
            (out_dir / artifact).unlink()
        except FileNotFoundError:
            pass


def _scenario_env(overrides: object) -> dict[str, str]:
    if overrides is None:
        return {}
    if not isinstance(overrides, dict):
        raise ValueError("scenario env must be an object")
    result: dict[str, str] = {}
    for key, value in overrides.items():
        name = str(key)
        if name not in _SCENARIO_ENV_ALLOWED:
            raise ValueError(f"scenario env override {name!r} is not allowed")
        if name == "TELEGRAM_FLOOD_SLEEP_MAX_SEC":
            try:
                if float(value) < 1:
                    raise ValueError
            except (TypeError, ValueError):
                raise ValueError(
                    "scenario env override 'TELEGRAM_FLOOD_SLEEP_MAX_SEC' must be a number >= 1",
                ) from None
        result[name] = str(value)
    return result


def _load_scenario(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("scenario JSON must be an object")
    return data


def _print_safe(text: str) -> None:
    """Print without crashing on a legacy console encoding (cp1252, cp866)."""
    try:
        print(text)
    except UnicodeEncodeError:
        stream = sys.stdout
        encoding = getattr(stream, "encoding", None) or "utf-8"
        stream.write(text.encode(encoding, "replace").decode(encoding) + "\n")
        stream.flush()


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
    env = {
        key: value for key, value in os.environ.items()
        if key.upper() in _ENV_PASSTHROUGH and key.lower() not in _PROXY_ENV_KEYS
    }
    state_dir = run_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    env.update({
        "PYTHONPATH": str(_REPO_ROOT),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "LOG_LEVEL": "INFO",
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
        "LUMEN_PROXY_SECRET": HEADLESS_PROXY_SECRET,
        "UPSTASH_REDIS_REST_URL": "",
        "UPSTASH_REDIS_REST_TOKEN": "",
        "SENTRY_DSN": "",
        "CLOUDFLARE_API_TOKEN": "headless-cloudflare-token",
        "CLOUDFLARE_ACCOUNT_ID": "headless-account",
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
        "DAILY_USER_STT_LIMIT": "1000",
        "DAILY_USER_SEARCH_LIMIT": "1000",
        "DAILY_USER_TIKTOK_LIMIT": "1000",
        "DAILY_USER_TIKTOK_BYTES_LIMIT": "1000000000",
        "TIKTOK_DAILY_BYTES_LIMIT": "10000000000",
        "MUNITO_DAILY_LIMIT": "10000",
        "IMAGE_DAILY_LIMIT": "1000",
        "IMAGE_DAILY_NEURONS": "1000000000",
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
        "INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC": "1",
        "LUMEN_HEADLESS": "1",
        "HEADLESS_RUNNER": "1",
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


def _telegram_call_exists(item: dict, snapshot: dict) -> tuple[bool, str]:
    method = str(item.get("method") or "")
    if not method:
        return False, "telegram_call_exists: missing 'method'"
    count = _telegram_methods(snapshot).count(method)
    if "min_count" in item:
        low, high = item.get("min_count", 1), None
    else:
        bounds = _bound_spec(item)
        low, high = bounds if bounds is not None else (1, None)
    ok = count >= int(low or 0) and (high is None or count <= int(high))
    return ok, f"{method} calls={count} min={low} max={high}"


def _check_condition(condition: dict, snapshot: dict) -> bool:
    kind = str(condition.get("type") or "")
    chat_id = condition.get("chat_id")
    if kind == "telegram_call_exists":
        return _telegram_call_exists(condition, snapshot)[0]
    if kind == "telegram_call_count":
        count = _telegram_methods(snapshot).count(str(condition.get("method") or ""))
        return count >= int(condition.get("min", 1))
    if kind == "provider_call_count":
        return _provider_counts(snapshot, str(condition.get("provider") or "")) >= int(condition.get("min", 1))
    if kind in ("message_text_contains", "final_text_contains"):
        needle = str(condition.get("text") or "")
        if not needle:
            return False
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


def _bot_env_number(env: dict[str, str], name: str, default: float, minimum: float) -> float:
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if value != value or value in (float("inf"), float("-inf")) or value < minimum:
        return default
    return value


def _idle_quiet_sec(env: dict[str, str]) -> float:
    """Quiet window long enough to cover a Telegram flood-control retry sleep."""
    raw = env.get("TELEGRAM_FLOOD_SLEEP_MAX_SEC")
    if raw is None:
        flood_max = 1.0
    else:
        try:
            flood_max = float(raw)
        except (TypeError, ValueError):
            flood_max = 10.0
        if flood_max != flood_max or flood_max in (float("inf"), float("-inf")) or flood_max < 1:
            # The bot's _env_number falls back to its 10s default below the minimum.
            flood_max = 10.0
    return max(1.2, flood_max + 0.5)


def _idle_timeout(env: dict[str, str]) -> float:
    """Final wait ceiling: never shorter than the bot's own message budget."""
    message_budget = _bot_env_number(env, "MESSAGE_TOTAL_BUDGET_SEC", 90.0, 10.0)
    return max(30.0, message_budget + 5.0, _idle_quiet_sec(env) + 5.0)


def _wait_idle(backend: FakeBackend, *, quiet_sec: float = 1.2, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    started = time.monotonic()
    last_total = -1
    last_change = time.monotonic()
    active = 0
    while time.monotonic() < deadline:
        snapshot = _snapshot(backend)
        total = len(snapshot.get("telegram_calls", [])) + len(snapshot.get("provider_calls", []))
        active = int(snapshot.get("active_provider_requests", 0) or 0)
        now = time.monotonic()
        if total != last_total:
            last_total = total
            last_change = now
        if active > 0:
            last_change = now
        if active == 0 and now - last_change >= quiet_sec and (now - started >= quiet_sec):
            if total > 0 or now - started >= min(1.0, timeout):
                return
        time.sleep(0.05)
    raise RuntimeError(
        f"wait_idle timed out after {timeout:.1f}s (active_provider_requests={active})"
    )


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
    if step.get("media_group_id"):
        message["media_group_id"] = str(step.get("media_group_id"))
    if step.get("guest"):
        message["guest_query_id"] = str(step.get("guest_query_id") or f"guest-{message_id}")
        return {"update_id": update_id, "guest_message": message}
    return {"update_id": update_id, "message": message}


def _reply_button_callback_data(markup: object) -> str | None:
    if isinstance(markup, str):
        try:
            markup = json.loads(markup)
        except Exception:
            return None
    if not isinstance(markup, dict):
        return None
    rows = markup.get("inline_keyboard")
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, list):
            continue
        for button in row:
            if isinstance(button, dict) and button.get("callback_data") is not None:
                return str(button["callback_data"])
    return None


def _make_callback_update(step: dict, update_id: int, backend: FakeBackend) -> dict:
    user_id = int(step.get("user_id", USER_ID))
    chat_id = int(step.get("chat_id", user_id))
    username = str(step.get("username") or "tester")
    first_name = str(step.get("first_name") or "Tester")
    message = backend.latest_message_payload(chat_id)
    if message is None:
        raise RuntimeError(f"callback step needs an active outgoing message in chat {chat_id}")
    data = step.get("data")
    if data is None and step.get("data_from") == "reply_markup":
        data = _reply_button_callback_data(message.get("reply_markup"))
    if data is None:
        raise RuntimeError("callback step needs 'data' or data_from='reply_markup'")
    return {
        "update_id": update_id,
        "callback_query": {
            "id": str(step.get("callback_id") or f"cb-{update_id}"),
            "from": {
                "id": user_id, "is_bot": False,
                "first_name": first_name, "username": username,
            },
            "chat_instance": str(chat_id),
            "data": str(data),
            "message": message,
        },
    }


def _send_webhook(bot_url: str, update: dict, *, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict | None = None
    while True:
        status, raw = _http(
            bot_url + "/webhook", method="POST", payload=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": WEBHOOK_SECRET}, timeout=10.0,
        )
        last = {"status": status, "body": _json_body(raw)}
        body = last["body"]
        if status == 200 and isinstance(body, dict) and body.get("ok") is True:
            return last
        if status != 503:
            raise RuntimeError(f"webhook rejected update: HTTP {status} {body!r}")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"webhook still returned 503 after {timeout:.1f}s: {body!r}")
        time.sleep(0.1)


def _ensure_bot_alive(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        code = None if process is None else process.returncode
        raise RuntimeError(f"bot process exited unexpectedly (code={code})")


class _WindowsJobGuard:
    """Kill the child bot when the runner process dies, even on TerminateProcess."""

    def __init__(self, process: subprocess.Popen) -> None:
        self._handle = None
        self._kernel32 = None
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            class _IoCounters(ctypes.Structure):
                _fields_ = [(name, ctypes.c_ulonglong) for name in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
                )]

            class _BasicLimitInformation(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _ExtendedLimitInformation(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BasicLimitInformation),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ]
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return
            info = _ExtendedLimitInformation()
            info.BasicLimitInformation.LimitFlags = 0x2000
            if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                kernel32.CloseHandle(job)
                return
            if not kernel32.AssignProcessToJobObject(job, wintypes.HANDLE(int(process._handle))):
                kernel32.CloseHandle(job)
                return
            self._handle = job
            self._kernel32 = kernel32
        except Exception:
            self._handle = None
            self._kernel32 = None

    def close(self) -> None:
        if self._handle is not None and self._kernel32 is not None:
            try:
                self._kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
            self._kernel32 = None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            open_process = kernel32.OpenProcess
            open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            open_process.restype = ctypes.c_void_p
            close_handle = kernel32.CloseHandle
            close_handle.argtypes = [ctypes.c_void_p]
            close_handle.restype = ctypes.c_int
            handle = open_process(0x1000, False, pid)
            if handle:
                close_handle(handle)
                return True
            return ctypes.get_last_error() == 5
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def _finalize_run_dir(run_dir: Path) -> None:
    if _keep_run_dir():
        try:
            (run_dir / ".keep").write_text("", encoding="utf-8")
        except OSError:
            pass
    else:
        shutil.rmtree(run_dir, ignore_errors=True)


_RUN_DIR_MARKER = ".headless-run"


def _cleanup_stale_run_dirs() -> None:
    """Remove run directories left by dead runner processes.

    Only directories carrying `_RUN_DIR_MARKER` are touched: a user-chosen
    `--out` directory may share the `lumen-headless-` prefix and must survive.
    A kept directory carries `.keep` and is never removed here."""
    root = Path(tempfile.gettempdir())
    for path in root.glob("lumen-headless-*"):
        try:
            if not path.is_dir() or (path / ".keep").exists() or not (path / _RUN_DIR_MARKER).exists():
                continue
            parts = path.name.split("-")
            if len(parts) < 3 or parts[0] != "lumen" or parts[1] != "headless" or not parts[2].isdigit():
                continue
            if not _pid_alive(int(parts[2])):
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue


def _stop_process(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    if os.name == "nt" and hasattr(signal, "CTRL_BREAK_EVENT"):
        try:
            process.send_signal(signal.CTRL_BREAK_EVENT)
        except Exception:
            process.terminate()
    else:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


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
    records: deque[dict] = deque(maxlen=limit)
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
    return list(records)


def _read_trace_log(path: Path, limit: int | None = None) -> list[str]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if limit is None:
        return lines
    return lines[-limit:] if limit > 0 else []


def _bound_spec(item: dict) -> tuple[object, object] | None:
    low = item.get("min", item.get("equals"))
    high = item.get("max", item.get("equals"))
    if low is None and high is None:
        return None
    return low, high


def _nested_get(source: object, path: str) -> tuple[object, bool]:
    current = source
    for part in [piece for piece in str(path).split(".") if piece]:
        if isinstance(current, dict):
            if part not in current:
                return None, False
            current = current[part]
        elif isinstance(current, list):
            try:
                index = int(part)
            except ValueError:
                return None, False
            if index < 0 or index >= len(current):
                return None, False
            current = current[index]
        else:
            return None, False
    return current, True


def _step_wait_idle_timeout(step: dict, idle_quiet: float, idle_timeout: float) -> float:
    """The ceiling of a wait_idle step.

    It is never shorter than the final wait: a scenario with a bigger message budget
    must not fail while the bot is still inside its own budget.
    """
    if "timeout_sec" in step:
        return float(step["timeout_sec"])
    quiet = float(step.get("quiet_sec", idle_quiet))
    return max(idle_timeout, quiet + 5.0)


def _assertions_ok(assertions: list[dict]) -> tuple[bool, str]:
    """(ok, failure text) for a scenario verdict.

    An empty assertion list is a failure, not a pass: all([]) is True, so a scenario
    that lost its "assertions" key was reported as PASS and the regression gate
    stayed green.
    """
    if not assertions:
        return False, "assertion failed: the scenario has no assertions, nothing was checked"
    failed = [check for check in assertions if not check.get("ok")]
    if not failed:
        return True, ""
    return False, "assertion failed: " + "; ".join(
        str(check.get("detail") or "") for check in failed
    )


def _evaluate_assertions(assertions: list[dict], snapshot: dict, devtrace: list[dict],
                         logs: list[str], state: object | None = None) -> list[dict]:
    results = []
    for item in assertions:
        kind = str(item.get("type") or "")
        chat_id = item.get("chat_id")
        ok = False
        detail = ""
        if kind in ("final_text_contains", "message_text_contains", "final_text_not_contains"):
            needle = str(item.get("text") or "")
            if not needle:
                detail = f"{kind}: missing required field 'text'"
                results.append({"type": kind, "ok": False, "detail": detail, "spec": item})
                continue
            if kind == "final_text_not_contains":
                haystacks = []
                for m in snapshot.get("messages", []):
                    if chat_id is not None and m.get("chat_id") != chat_id:
                        continue
                    haystacks.append(str(m.get("plain") or ""))
                    haystacks.append(str(m.get("text") or ""))
                    for edit in m.get("edits") or []:
                        if isinstance(edit, dict):
                            haystacks.append(str(edit.get("plain") or ""))
                            haystacks.append(str(edit.get("text") or ""))
                found = any(needle in text for text in haystacks)
            else:
                found = any(needle in str(m.get("plain") or "") or needle in str(m.get("text") or "")
                            for m in _active_messages(snapshot, chat_id))
            ok = not found if kind == "final_text_not_contains" else found
            detail = (f"forbidding {needle!r} in active messages" if kind == "final_text_not_contains"
                      else f"looking for {needle!r} in active messages")
        elif kind in ("active_message_count", "message_count"):
            count = len(_active_messages(snapshot, chat_id))
            bounds = _bound_spec(item)
            if bounds is None:
                detail = f"{kind}: needs min, max or equals"
            else:
                low, high = bounds
                ok = True
                if low is not None:
                    ok = ok and count >= int(low)
                if high is not None:
                    ok = ok and count <= int(high)
                detail = f"active messages={count} min={low} max={high}"
        elif kind == "telegram_call_exists":
            ok, detail = _telegram_call_exists(item, snapshot)
        elif kind == "telegram_call_count":
            method = str(item.get("method") or "")
            count = _telegram_methods(snapshot).count(method)
            bounds = _bound_spec(item)
            if not method or bounds is None:
                detail = f"telegram_call_count: {method or 'missing method'} needs min, max or equals"
            else:
                low, high = bounds
                ok = True
                if low is not None:
                    ok = ok and count >= int(low)
                if high is not None:
                    ok = ok and count <= int(high)
                detail = f"{method} calls={count} min={low} max={high}"
        elif kind == "provider_call_count":
            provider = str(item.get("provider") or "")
            count = _provider_counts(snapshot, provider)
            bounds = _bound_spec(item)
            if not provider or bounds is None:
                detail = f"provider_call_count: {provider or 'missing provider'} needs min, max or equals"
            else:
                low, high = bounds
                ok = True
                if low is not None:
                    ok = ok and count >= int(low)
                if high is not None:
                    ok = ok and count <= int(high)
                detail = f"{provider} calls={count} min={low} max={high}"
        elif kind == "devtrace_latest_field":
            answers = [record for record in devtrace if record.get("kind") == "answer"]
            field = str(item.get("field") or "")
            if not field or "equals" not in item:
                ok = False
                detail = f"{kind}: missing required field {'field' if not field else 'equals'}"
            else:
                value = answers[-1].get(field) if answers else None
                ok = bool(answers) and field in answers[-1] and value == item.get("equals")
                detail = f"latest answer {field}={value!r} expected={item.get('equals')!r}"
        elif kind == "devtrace_flag":
            answers = [record for record in devtrace if record.get("kind") == "answer"]
            flags = answers[-1].get("flags") if answers else {}
            flag = str(item.get("flag") or "")
            if not flag or "equals" not in item:
                ok = False
                detail = f"{kind}: missing required field {'flag' if not flag else 'equals'}"
            else:
                value = flags.get(flag) if isinstance(flags, dict) else None
                ok = (bool(answers) and isinstance(flags, dict) and flag in flags
                      and value == item.get("equals"))
                detail = f"latest answer flags[{flag}]={value!r} expected={item.get('equals')!r}"
        elif kind == "telegram_retry_observed":
            method = str(item.get("method") or "")
            failed_status = int(item.get("failed_status", 429))
            success_status = int(item.get("success_status", 200))
            calls = [call for call in snapshot.get("telegram_calls", []) if call.get("method") == method]
            ok = False
            for index, call in enumerate(calls):
                if call.get("status") != failed_status:
                    continue
                failed_params = call.get("params")
                if any(later.get("status") == success_status and later.get("params") == failed_params
                       for later in calls[index + 1:]):
                    ok = True
                    break
            detail = (f"{method} retry after {failed_status} with identical params" if method
                      else "telegram_retry_observed: missing 'method'")
        elif kind == "provider_call_has_image":
            provider = str(item.get("provider") or "")
            count = sum(1 for call in snapshot.get("provider_calls", [])
                        if call.get("provider") == provider and call.get("has_image"))
            bounds = _bound_spec(item)
            if not provider or bounds is None:
                detail = f"provider_call_has_image: {provider or 'missing provider'} needs min, max or equals"
            else:
                low, high = bounds
                ok = True
                if low is not None:
                    ok = ok and count >= int(low)
                if high is not None:
                    ok = ok and count <= int(high)
                detail = f"{provider} image calls={count} min={low} max={high}"
        elif kind == "state_history_contains":
            needle = str(item.get("text") or "")
            if not needle:
                detail = "state_history_contains: missing required field 'text'"
            else:
                chats = state.get("chats") if isinstance(state, dict) else None
                ok = False
                if isinstance(chats, dict):
                    for chat in chats.values():
                        history = chat.get("history") if isinstance(chat, dict) else None
                        if isinstance(history, list) and any(
                            isinstance(entry, dict) and needle in str(entry.get("content") or "")
                            for entry in history
                        ):
                            ok = True
                            break
                detail = f"state history contains {needle!r}"
        elif kind == "log_contains":
            needle = str(item.get("text") or "")
            if not needle:
                detail = "log_contains: missing required field 'text'"
            else:
                ok = any(needle in line for line in logs)
                detail = f"log contains {needle!r}"
        elif kind == "log_not_contains":
            needle = str(item.get("text") or "")
            if not needle:
                detail = "log_not_contains: missing required field 'text'"
            else:
                ok = not any(needle in line for line in logs)
                detail = f"log forbids {needle!r}"
        elif kind == "log_count":
            needle = str(item.get("text") or "")
            bounds = _bound_spec(item)
            if not needle or bounds is None:
                detail = f"log_count: {needle or 'missing text'} needs min, max or equals"
            else:
                count = sum(1 for line in logs if needle in line)
                low, high = bounds
                ok = (low is None or count >= int(low)) and (high is None or count <= int(high))
                detail = f"log lines containing {needle!r}={count} min={low} max={high}"
        elif kind == "provider_call_request_contains":
            provider = str(item.get("provider") or "")
            needle = str(item.get("text") or "")
            if not provider or not needle:
                detail = "provider_call_request_contains: missing provider or text"
            else:
                ok = any(
                    call.get("provider") == provider and needle in str(call.get("request_text") or "")
                    for call in snapshot.get("provider_calls", [])
                )
                detail = f"{provider} request contains {needle!r}"
        elif kind == "provider_call_request_not_contains":
            provider = str(item.get("provider") or "")
            needle = str(item.get("text") or "")
            if not provider or not needle:
                detail = "provider_call_request_not_contains: missing provider or text"
            else:
                ok = not any(
                    call.get("provider") == provider and needle in str(call.get("request_text") or "")
                    for call in snapshot.get("provider_calls", [])
                )
                detail = f"{provider} request forbids {needle!r}"
        elif kind == "provider_call_image_count":
            provider = str(item.get("provider") or "")
            bounds = _bound_spec(item)
            if not provider or bounds is None:
                detail = f"provider_call_image_count: {provider or 'missing provider'} needs min, max or equals"
            else:
                counts = [
                    int(call.get("image_count") or 0)
                    for call in snapshot.get("provider_calls", [])
                    if call.get("provider") == provider
                ]
                highest = max(counts) if counts else 0
                low, high = bounds
                ok = (low is None or highest >= int(low)) and (high is None or highest <= int(high))
                detail = f"{provider} max images in one call={highest} min={low} max={high}"
        elif kind == "provider_call_has_audio":
            provider = str(item.get("provider") or "")
            count = sum(
                1 for call in snapshot.get("provider_calls", [])
                if call.get("provider") == provider and call.get("has_audio")
            )
            bounds = _bound_spec(item)
            if not provider or bounds is None:
                detail = f"provider_call_has_audio: {provider or 'missing provider'} needs min, max or equals"
            else:
                low, high = bounds
                ok = (low is None or count >= int(low)) and (high is None or count <= int(high))
                detail = f"{provider} audio calls={count} min={low} max={high}"
        elif kind == "state_field_equals":
            path = str(item.get("path") or "")
            if not path or "equals" not in item:
                detail = f"state_field_equals: missing required field {'path' if not path else 'equals'}"
            else:
                value, found = _nested_get(state, path)
                ok = found and value == item.get("equals")
                detail = f"state field {path}={value!r} found={found} expected={item.get('equals')!r}"
        elif kind == "telegram_call_param_contains":
            method = str(item.get("method") or "")
            param_path = str(item.get("path") or "")
            needle = str(item.get("text") or "")
            if not method or not param_path or not needle:
                detail = "telegram_call_param_contains: missing method, path or text"
            else:
                ok = False
                for call in snapshot.get("telegram_calls", []):
                    if call.get("method") != method:
                        continue
                    value, found = _nested_get(call.get("params"), param_path)
                    if found and needle in str(value):
                        ok = True
                        break
                detail = f"{method} params[{param_path}] contains {needle!r}"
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
    if result.get("error"):
        lines.append("Failure:")
        lines.append("")
        lines.append("```text")
        lines.append(str(result["error"]))
        lines.append("```")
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


def _write_result(out_dir: Path, result: dict, run_dir: Path | None) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    _clear_artifacts(out_dir)
    (out_dir / "transcript.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "transcript.md").write_text(_render_markdown(result), encoding="utf-8")
    (out_dir / "trace.json").write_text(json.dumps({
        "scenario": result.get("scenario", ""),
        "provider_calls": result.get("provider_calls", []),
        "devtrace": result.get("devtrace", []),
        "logs": result.get("trace_logs", []),
        "telegram_calls": result.get("telegram_calls", []),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "state.json").write_text(
        json.dumps(result.get("state"), ensure_ascii=False, indent=2), encoding="utf-8",
    )
    if run_dir is not None:
        for log_name in ("bot.log", "subprocess.log"):
            source = run_dir / log_name
            if source.exists():
                shutil.copyfile(source, out_dir / log_name)


def _output_name(raw: str) -> str:
    try:
        return _safe_scenario_name(raw)
    except ValueError:
        return "scenario"


_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
})


def _safe_scenario_name(raw: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", raw):
        raise ValueError(f"invalid scenario name {raw!r}")
    if (raw in (".", "..") or raw.endswith(".") or len(raw) > 80
            or raw.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES):
        raise ValueError(f"invalid scenario name {raw!r}")
    return raw


def _validate_scenario(scenario: dict) -> None:
    if "description" in scenario and not isinstance(scenario["description"], str):
        raise ValueError("scenario 'description' must be a string")
    for key in ("providers", "telegram_limits", "search", "read_page"):
        if key in scenario and not isinstance(scenario[key], dict):
            raise ValueError(f"scenario {key!r} must be an object")
    read_page_cfg = scenario.get("read_page")
    if isinstance(read_page_cfg, dict):
        pages = read_page_cfg.get("pages")
        if pages is not None and not isinstance(pages, dict):
            raise ValueError("scenario read_page.pages must be an object")
        for url, fixture in (pages or {}).items():
            if not isinstance(fixture, dict):
                raise ValueError(f"scenario read_page.pages[{url!r}] must be an object")
            if fixture.get("status") is not None:
                try:
                    status = int(fixture["status"])
                except (TypeError, ValueError):
                    raise ValueError(
                        f"scenario read_page.pages[{url!r}].status must be an integer",
                    ) from None
                if not 100 <= status <= 599:
                    raise ValueError(
                        f"scenario read_page.pages[{url!r}].status must be a valid HTTP status",
                    )
    for key in ("telegram_faults", "steps", "assertions"):
        if key in scenario and not isinstance(scenario[key], list):
            raise ValueError(f"scenario {key!r} must be a list")
    for name, script in (scenario.get("providers") or {}).items():
        if not isinstance(script, dict):
            raise ValueError(f"scenario providers.{name} must be an object")
        if "responses" in script:
            if not isinstance(script["responses"], list):
                raise ValueError(f"scenario providers.{name}.responses must be a list")
            for index, item in enumerate(script["responses"]):
                if not isinstance(item, dict):
                    raise ValueError(f"scenario providers.{name}.responses[{index}] must be an object")
        if script.get("default") is not None and not isinstance(script["default"], dict):
            raise ValueError(f"scenario providers.{name}.default must be an object")
        for index, item in enumerate(script.get("responses") or []):
            if not isinstance(item, dict):
                continue
            for numeric in ("delay_sec", "hang_sec", "status"):
                if numeric in item and item[numeric] is not None:
                    try:
                        float(item[numeric])
                    except (TypeError, ValueError):
                        raise ValueError(
                            f"scenario providers.{name}.responses[{index}].{numeric} must be a number",
                        ) from None
        default = script.get("default")
        if isinstance(default, dict):
            for numeric in ("delay_sec", "status"):
                if numeric in default and default[numeric] is not None:
                    try:
                        float(default[numeric])
                    except (TypeError, ValueError):
                        raise ValueError(
                            f"scenario providers.{name}.default.{numeric} must be a number",
                        ) from None
        for index, item in enumerate([*script.get("responses", []), *( [default] if isinstance(default, dict) else [])]):
            if not isinstance(item, dict):
                continue
            label = f"providers.{name}.default" if item is default else f"providers.{name}.responses[{index}]"
            if "mode" in item and item["mode"] is not None:
                if not isinstance(item["mode"], str) or item["mode"] not in {
                    "text", "stream", "stream_error", "error", "image", "hang",
                }:
                    raise ValueError(f"scenario {label}.mode is unknown")
            if "chunks" in item and item["chunks"] is not None:
                chunks = item["chunks"]
                if not isinstance(chunks, list) or not all(isinstance(piece, str) for piece in chunks):
                    raise ValueError(f"scenario {label}.chunks must be a list of strings")
            for numeric in ("delay_sec", "status"):
                if numeric not in item or item[numeric] is None:
                    continue
                try:
                    number = float(item[numeric])
                except (TypeError, ValueError):
                    raise ValueError(f"scenario {label}.{numeric} must be a number") from None
                if not math.isfinite(number):
                    raise ValueError(f"scenario {label}.{numeric} must be finite")
                if numeric == "status":
                    if number != int(number) or not 100 <= int(number) <= 599:
                        raise ValueError(f"scenario {label}.{numeric} must be an integer HTTP status")
                elif number < 0:
                    raise ValueError(f"scenario {label}.{numeric} must be non-negative")
    for index, fault in enumerate(scenario.get("telegram_faults") or []):
        if not isinstance(fault, dict):
            raise ValueError(f"scenario telegram_faults[{index}] must be an object")
        for numeric in ("status", "retry_after"):
            if numeric in fault and fault[numeric] is not None:
                try:
                    int(fault[numeric])
                except (TypeError, ValueError):
                    raise ValueError(
                        f"scenario telegram_faults[{index}].{numeric} must be an integer",
                    ) from None


def _write_early_failure(out_dir: Path, name: str, description: str, error: str) -> bool:
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        _clear_artifacts(out_dir)
        result = {
            "scenario": name,
            "description": description,
            "ok": False,
            "error": error,
            "sent_updates": [],
            "messages": [],
            "telegram_calls": [],
            "provider_calls": [],
            "devtrace": [],
            "trace_logs": [],
            "assertions": [],
            "state": {"error": error},
            "run_dir": "",
        }
        _write_result(out_dir, result, None)
        (out_dir / "error.txt").write_text(error + "\n", encoding="utf-8")
        return True
    except Exception:
        return False


def _run_scenario(path: Path, out_root: Path) -> tuple[bool, Path]:
    initial_name = _output_name(path.stem)
    out_dir = out_root / initial_name
    report_name = initial_name
    scenario: dict = {}
    try:
        scenario = _load_scenario(path)
        raw_name = scenario.get("name")
        name = _safe_scenario_name(str(raw_name)) if raw_name else _output_name(path.stem)
        report_name = name
        out_dir = out_root / name
        _validate_scenario(scenario)
        env_overrides = _scenario_env(scenario.get("env"))
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {exc}"
        description = scenario.get("description") if isinstance(scenario, dict) else ""
        wrote = _write_early_failure(out_dir, report_name, str(description or ""), error_text)
        _print_safe(f"[FAIL] {report_name}: {error_text}")
        if wrote:
            _print_safe(f"  see {out_dir / 'error.txt'}")
        return False, out_dir
    name = str(scenario.get("name") or _output_name(path.stem))
    backend = FakeBackend()
    backend.configure(scenario.get("providers") or {})
    backend.telegram_faults = list(scenario.get("telegram_faults") or [])
    backend.limits = dict(scenario.get("telegram_limits") or {})
    backend.search_fixture = dict(scenario.get("search") or {})
    backend.read_pages = dict((scenario.get("read_page") or {}).get("pages") or {})
    run_dir: Path | None = None
    try:
        run_dir = Path(tempfile.mkdtemp(prefix=f"lumen-headless-{os.getpid()}-{name}-"))
        (run_dir / _RUN_DIR_MARKER).write_text("", encoding="utf-8")
    except Exception as exc:
        if run_dir is not None:
            with contextlib.suppress(Exception):
                _finalize_run_dir(run_dir)
        error_text = f"{type(exc).__name__}: {exc}"
        wrote = _write_early_failure(out_dir, name, str(scenario.get("description") or ""), error_text)
        _print_safe(f"[FAIL] {name}: {error_text}")
        if wrote:
            _print_safe(f"  see {out_dir / 'error.txt'}")
        return False, out_dir
    assert run_dir is not None
    try:
        bot_port = free_port()
        bot_url = f"http://127.0.0.1:{bot_port}"
        server = FakeServer(backend)
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {exc}"
        wrote = _write_early_failure(out_dir, name, str(scenario.get("description") or ""), error_text)
        _finalize_run_dir(run_dir)
        _print_safe(f"[FAIL] {name}: {error_text}")
        if wrote:
            _print_safe(f"  see {out_dir / 'error.txt'}")
        return False, out_dir
    process: subprocess.Popen | None = None
    job_guard: _WindowsJobGuard | None = None
    subprocess_log = run_dir / "subprocess.log"
    sent_updates: list[dict] = []
    server_started = False
    current_step_index = 0
    current_action = ""
    try:
        server.start()
        server_started = True
        env = _base_env(server, run_dir, bot_port)
        env.update(env_overrides)
        idle_quiet = _idle_quiet_sec(env)
        idle_timeout = _idle_timeout(env)
        popen_kwargs: dict[str, object] = {}
        if os.name == "nt" and hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

        def _spawn_bot() -> tuple[subprocess.Popen, _WindowsJobGuard]:
            with open(subprocess_log, "ab") as log_handle:
                proc = subprocess.Popen(
                    [sys.executable, "-u", str(_HERE / "bot_entry.py")],
                    cwd=str(run_dir), env=env, stdout=log_handle, stderr=subprocess.STDOUT,
                    **popen_kwargs,
                )
            return proc, _WindowsJobGuard(proc)

        process, job_guard = _spawn_bot()
        _wait_ready(bot_url, process, run_dir)

        update_counter = int(scenario.get("first_update_id", 1))
        incoming_message_id = 100
        for step_index, step in enumerate(scenario.get("steps", []), start=1):
            current_step_index = step_index
            action = str(step.get("action") or "")
            current_action = action
            if action == "message":
                update_id = int(step.get("update_id", update_counter))
                update_counter = max(update_counter, update_id + 1)
                message_id = int(step.get("message_id", incoming_message_id))
                incoming_message_id = max(incoming_message_id, message_id + 1)
                update = _make_update(step, update_id, message_id)
                response = _send_webhook(bot_url, update)
                payload = update.get("message") or update.get("guest_message") or {}
                sent_updates.append({
                    "update_id": update_id,
                    "text": step.get("text", ""),
                    "chat_id": (payload.get("chat") or {}).get("id"),
                    "user_id": (payload.get("from") or {}).get("id"),
                    "guest": "guest_message" in update,
                    "response": response,
                })
            elif action == "callback":
                update_id = int(step.get("update_id", update_counter))
                update_counter = max(update_counter, update_id + 1)
                update = _make_callback_update(step, update_id, backend)
                response = _send_webhook(bot_url, update)
                sent_updates.append({
                    "update_id": update_id,
                    "text": f"callback:{update['callback_query'].get('data')}",
                    "chat_id": step.get("chat_id", step.get("user_id", USER_ID)),
                    "user_id": step.get("user_id", USER_ID),
                    "callback": True,
                    "response": response,
                })
            elif action == "restart":
                _ensure_bot_alive(process)
                _stop_process(process)
                with contextlib.suppress(Exception):
                    if job_guard is not None:
                        job_guard.close()
                process = None
                job_guard = None
                process, job_guard = _spawn_bot()
                _wait_ready(bot_url, process, run_dir)
                settle = float(step.get("settle_sec", 0))
                if settle > 0:
                    time.sleep(settle)
            elif action == "sleep":
                time.sleep(float(step.get("seconds", 0.5)))
            elif action == "wait_for":
                condition = dict(step.get("condition") or {})
                timeout = float(step.get("timeout_sec", 15.0))
                if not _wait_for(condition, backend, timeout):
                    raise RuntimeError(f"wait_for timed out: {condition!r}")
            elif action == "wait_idle":
                step_quiet = float(step.get("quiet_sec", idle_quiet))
                _wait_idle(
                    backend,
                    quiet_sec=step_quiet,
                    timeout=_step_wait_idle_timeout(step, idle_quiet, idle_timeout),
                )
            else:
                raise RuntimeError(f"unknown scenario action {action!r}")

        current_step_index = 0
        current_action = ""
        _wait_idle(backend, quiet_sec=idle_quiet, timeout=idle_timeout)
        _ensure_bot_alive(process)
        time.sleep(0.2)
        snapshot = _snapshot(backend)
        devtrace = _read_jsonl(run_dir / "devtrace.jsonl")
        all_logs = _read_trace_log(run_dir / "bot.log")
        trace_logs = all_logs[-300:]
        state: object = None
        try:
            status, raw = _http(
                bot_url + "/export_state", headers={"Authorization": f"Bearer {ADMIN_KEY}"}, timeout=10.0,
            )
            body = _json_body(raw)
            if status == 200:
                state = body
            else:
                state = {"error": f"export_state HTTP {status}", "body": body}
        except Exception as exc:
            state = {"error": f"{type(exc).__name__}: {exc}"}
        _ensure_bot_alive(process)
        assertions = _evaluate_assertions(
            list(scenario.get("assertions") or []), snapshot, devtrace, all_logs, state=state,
        )
        ok, failure_text = _assertions_ok(assertions)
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
        if failure_text:
            result["error"] = failure_text
            result["failed_step"] = None
        _write_result(out_dir, result, run_dir)
        if failure_text:
            failed_checks = "\n".join(
                f"- {check.get('type')}: {check.get('detail')}"
                for check in assertions if not check.get("ok")
            )
            (out_dir / "error.txt").write_text(
                failure_text + "\n" + failed_checks
                + f"\nArtifacts: {out_dir}\n",
                encoding="utf-8",
            )
        _print_safe(f"[{'PASS' if ok else 'FAIL'}] {name} -> {out_dir}")
        for check in assertions:
            if not check["ok"]:
                _print_safe(f"  FAIL: {check['detail']}")
        return ok, out_dir
    except BaseException as exc:
        try:
            snapshot = _snapshot(backend)
        except Exception:
            snapshot = {"messages": [], "telegram_calls": [], "provider_calls": []}
        devtrace = _read_jsonl(run_dir / "devtrace.jsonl")
        trace_logs = _read_trace_log(run_dir / "bot.log", limit=300)
        step_prefix = (f"step {current_step_index} (action={current_action!r}): "
                       if current_step_index else "")
        error_text = f"{step_prefix}{type(exc).__name__}: {exc}"
        result = {
            "scenario": name,
            "description": scenario.get("description") or "",
            "ok": False,
            "error": error_text,
            "failed_step": (
                {"index": current_step_index, "action": current_action}
                if current_step_index else None
            ),
            "sent_updates": sent_updates,
            "messages": snapshot.get("messages", []),
            "telegram_calls": snapshot.get("telegram_calls", []),
            "provider_calls": snapshot.get("provider_calls", []),
            "devtrace": devtrace,
            "trace_logs": trace_logs,
            "assertions": [],
            "state": {"error": error_text},
            "run_dir": str(run_dir),
        }
        try:
            _write_result(out_dir, result, run_dir)
        except Exception:
            pass
        tail = ""
        for candidate in (run_dir / "bot.log", subprocess_log):
            if candidate.exists():
                tail += f"\n--- {candidate.name} ---\n" + candidate.read_text(encoding="utf-8", errors="replace")[-4000:]
        wrote_error = False
        try:
            (out_dir / "error.txt").write_text(error_text + "\n" + tail, encoding="utf-8")
            wrote_error = True
        except Exception:
            pass
        _print_safe(f"[FAIL] {name}: {error_text}")
        if wrote_error:
            _print_safe(f"  see {out_dir / 'error.txt'}")
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return False, out_dir
    finally:
        with contextlib.suppress(Exception):
            _stop_process(process)
        with contextlib.suppress(Exception):
            if job_guard is not None:
                job_guard.close()
        with contextlib.suppress(Exception):
            if server_started:
                server.stop()
        with contextlib.suppress(Exception):
            if out_dir.exists():
                for log_name in ("bot.log", "subprocess.log"):
                    source = run_dir / log_name
                    if source.exists():
                        with contextlib.suppress(OSError):
                            shutil.copyfile(source, out_dir / log_name)
        with contextlib.suppress(Exception):
            _finalize_run_dir(run_dir)


def run_scenario(path: Path, out_root: Path) -> bool:
    ok, _out_dir = _run_scenario(path, out_root)
    return ok


def _scenario_paths(selected: list[str]) -> list[Path]:
    paths = []
    for item in selected:
        candidate = Path(item)
        if candidate.exists():
            paths.append(candidate)
        elif candidate.suffix == ".json" and candidate.parent == Path(".") and (SCENARIOS_DIR / candidate.name).exists():
            paths.append(SCENARIOS_DIR / candidate.name)
        elif candidate.suffix == ".json":
            paths.append(candidate)
        else:
            paths.append(SCENARIOS_DIR / f"{item}.json")
    return paths


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run headless Lumen scenarios on loopback fakes")
    parser.add_argument("--list", action="store_true", help="list bundled scenarios")
    parser.add_argument("--scenario", action="append", default=[], help="scenario name or path (repeatable)")
    parser.add_argument("--all", action="store_true", help="run every bundled scenario")
    parser.add_argument("--out", default="", help="output directory (default: temp/lumen-headless/<pid>)")
    args = parser.parse_args(argv)
    _cleanup_stale_run_dirs()

    if args.list:
        for path in sorted(SCENARIOS_DIR.glob("*.json")):
            try:
                data = _load_scenario(path)
            except Exception as exc:
                _print_safe(f"{path.stem}: ERROR {type(exc).__name__}: {exc} ({path})")
                continue
            _print_safe(f"{path.stem}: {data.get('description', '')}")
        return 0

    selected = list(args.scenario)
    if args.all:
        selected.extend(sorted(p.stem for p in SCENARIOS_DIR.glob("*.json")))
    if not selected:
        parser.print_help()
        return 2
    out_root = (Path(args.out) if args.out
                else Path(tempfile.gettempdir()) / "lumen-headless" / str(os.getpid()))
    paths = _scenario_paths(selected)
    outcomes: list[tuple[str, bool, Path]] = []
    previous_term = None
    if hasattr(signal, "SIGTERM"):
        try:
            previous_term = signal.getsignal(signal.SIGTERM)

            def _handle_term(signum, frame):
                raise KeyboardInterrupt

            signal.signal(signal.SIGTERM, _handle_term)
        except Exception:
            previous_term = None
    try:
        for path in paths:
            if not path.exists():
                missing_name = _output_name(path.stem)
                error_text = f"scenario not found: {path}"
                wrote = _write_early_failure(out_root / missing_name, missing_name, "", error_text)
                _print_safe(f"[FAIL] {error_text}")
                if wrote:
                    _print_safe(f"  see {out_root / missing_name / 'error.txt'}")
                outcomes.append((missing_name, False, out_root / missing_name))
                continue
            ok, out_dir = _run_scenario(path, out_root)
            outcomes.append((out_dir.name, ok, out_dir))
    finally:
        if previous_term is not None:
            try:
                signal.signal(signal.SIGTERM, previous_term)
            except Exception:
                pass
    passed = sum(1 for _name, ok, _out_dir in outcomes if ok)
    _print_safe(f"Summary: {passed}/{len(outcomes)} scenarios passed")
    for name, ok, out_dir in outcomes:
        if not ok:
            _print_safe(f"  FAILED {name}: see {out_dir / 'error.txt'}")
    return 0 if outcomes and all(ok for _name, ok, _out_dir in outcomes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
