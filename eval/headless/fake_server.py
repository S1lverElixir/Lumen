"""Loopback fake Telegram Bot API and provider endpoints for headless scenarios."""
from __future__ import annotations

import html
import json
import re
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

BOT_USER = {
    "id": 999000,
    "is_bot": True,
    "first_name": "Lumen Headless",
    "username": "lumen_headless_bot",
    "can_join_groups": True,
    "can_read_all_group_messages": True,
    "supports_inline_queries": False,
}

_JSON_FIELDS = {
    "reply_markup", "link_preview_options", "rich_message", "reply_parameters",
    "allowed_updates", "commands", "permissions", "direct_messages_topic",
    "reaction", "reactions",
}


def _parse_multipart(content_type: str, body: bytes) -> dict[str, object]:
    match = re.search(r'boundary="?([^";]+)"?', content_type)
    if not match:
        return {}
    boundary = match.group(1).encode("ascii", "ignore")
    fields: dict[str, object] = {}
    for part in body.split(b"--" + boundary):
        if not part or part in (b"--\r\n", b"--", b"\r\n"):
            continue
        part = part.lstrip(b"\r\n")
        header_end = part.find(b"\r\n\r\n")
        if header_end < 0:
            continue
        headers = part[:header_end].decode("utf-8", "replace")
        value = part[header_end + 4:]
        if value.endswith(b"\r\n"):
            value = value[:-2]
        name_match = re.search(r'name="([^"]+)"', headers)
        if not name_match:
            continue
        name = name_match.group(1)
        try:
            text = value.decode("utf-8")
        except UnicodeDecodeError:
            text = value.decode("latin-1")
        if name in _JSON_FIELDS:
            try:
                text = json.loads(text)
            except Exception:
                pass
        fields[name] = text
    return fields


def _decode_form(raw: str) -> dict[str, object]:
    parsed = parse_qs(raw, keep_blank_values=True)
    fields: dict[str, object] = {}
    for key, values in parsed.items():
        text = values[-1] if values else ""
        if key in _JSON_FIELDS:
            try:
                text = json.loads(text)
            except Exception:
                pass
        fields[key] = text
    return fields


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _as_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes"):
            return True
        if low in ("0", "false", "no"):
            return False
    return default


def _strip_html(text: str) -> str:
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text)


def _rich_html(value: object) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return value
    if isinstance(value, dict):
        return str(value.get("html") or value.get("markdown") or value.get("text") or "")
    return str(value or "")


def _message_text(params: dict[str, object]) -> tuple[str, str]:
    """Return (raw text, plain text) from a Bot API payload."""
    if "rich_message" in params and params.get("rich_message") is not None:
        raw = _rich_html(params.get("rich_message"))
        return raw, _strip_html(raw)
    raw = params.get("text")
    if raw is None:
        raw = params.get("caption")
    raw = "" if raw is None else str(raw)
    return raw, _strip_html(raw)


class FakeBackend:
    """Shared state of one headless run, served on a loopback port."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.started_at = time.monotonic()
        self.telegram_calls: list[dict[str, object]] = []
        self.provider_calls: list[dict[str, object]] = []
        self.messages: dict[tuple[int, int], dict[str, object]] = {}
        self.next_message_id = 1000
        self.scripts: dict[str, dict[str, object]] = {}
        self.telegram_faults: list[dict[str, object]] = []
        self.seq = 0

    def elapsed(self) -> float:
        return round(time.monotonic() - self.started_at, 3)

    def configure(self, providers: dict[str, object] | None) -> None:
        self.scripts = {}
        for name, script in (providers or {}).items():
            if not isinstance(script, dict):
                script = {"default": script}
            self.scripts[str(name)] = {
                "responses": list(script.get("responses") or []),
                "default": script.get("default"),
                "index": 0,
            }

    def next_provider_response(self, provider: str, payload: dict[str, object]) -> dict[str, object]:
        with self.lock:
            script = self.scripts.get(provider)
            if script is None:
                response: dict[str, object] = {
                    "mode": "error", "status": 500,
                    "message": f"no scripted response for provider {provider}",
                }
            else:
                responses = script["responses"]
                index = int(script["index"])
                if index < len(responses):
                    response = dict(responses[index])
                    script["index"] = index + 1
                elif script.get("default") is not None:
                    response = dict(script["default"])
                elif responses:
                    response = dict(responses[-1])
                else:
                    response = {"mode": "error", "status": 500, "message": "empty provider script"}
            self.provider_calls.append({
                "at": self.elapsed(),
                "provider": provider,
                "model": payload.get("model") or payload.get("model_id") or "",
                "stream": bool(payload.get("stream")),
                "kind": response.get("mode") or "text",
                "status": response.get("status"),
                "chunks": len(response.get("chunks") or []) if isinstance(response.get("chunks"), list) else 0,
            })
            return response

    def pop_fault(self, method: str) -> dict[str, object] | None:
        with self.lock:
            for index, fault in enumerate(self.telegram_faults):
                if fault.get("method") == method:
                    return dict(self.telegram_faults.pop(index))
        return None

    def record_telegram_call(self, method: str, params: dict[str, object]) -> int:
        with self.lock:
            self.seq += 1
            self.telegram_calls.append({
                "seq": self.seq,
                "at": self.elapsed(),
                "method": method,
                "params": params,
            })
            return self.seq

    def _new_message(self, chat_id: int, chat_type: str, text: str, plain: str, params: dict[str, object]) -> dict[str, object]:
        with self.lock:
            message_id = self.next_message_id
            self.next_message_id += 1
            record = {
                "chat_id": chat_id,
                "chat_type": chat_type,
                "message_id": message_id,
                "created_at": self.elapsed(),
                "text": text,
                "plain": plain,
                "parse_mode": params.get("parse_mode"),
                "reply_markup": params.get("reply_markup"),
                "deleted": False,
                "edits": [],
            }
            self.messages[(chat_id, message_id)] = record
            return record

    def _message_json(self, record: dict[str, object]) -> dict[str, object]:
        chat_id = int(record["chat_id"])
        chat_type = str(record.get("chat_type") or "private")
        if chat_type == "private":
            chat = {"id": chat_id, "type": "private", "first_name": "Tester", "username": "tester"}
        else:
            chat = {"id": chat_id, "type": chat_type, "title": "Headless Group"}
        return {
            "message_id": int(record["message_id"]),
            "date": int(time.time()),
            "chat": chat,
            "from": BOT_USER,
            "text": str(record.get("plain") or ""),
        }

    def handle_telegram(self, method: str, params: dict[str, object]) -> tuple[int, dict[str, object]]:
        self.record_telegram_call(method, params)
        fault = self.pop_fault(method)
        if fault is not None:
            status = int(fault.get("status") or 500)
            payload: dict[str, object] = {
                "ok": False,
                "error_code": status,
                "description": str(fault.get("description") or "injected fault"),
            }
            if fault.get("retry_after") is not None:
                payload["parameters"] = {"retry_after": int(fault["retry_after"])}
            return status, payload

        if method == "getMe":
            return 200, {"ok": True, "result": BOT_USER}
        if method == "getFile":
            file_id = str(params.get("file_id") or "file")
            return 200, {"ok": True, "result": {
                "file_id": file_id, "file_unique_id": "u" + file_id[:8],
                "file_size": 1, "file_path": "fake/file",
            }}
        if method in ("sendMessage", "sendRichMessage"):
            chat_id = _as_int(params.get("chat_id"))
            if chat_id is None:
                return 400, {"ok": False, "error_code": 400, "description": "chat_id is required"}
            text, plain = _message_text(params)
            record = self._new_message(chat_id, str(params.get("chat_type") or "private"), text, plain, params)
            return 200, {"ok": True, "result": self._message_json(record)}
        if method == "sendMediaGroup":
            chat_id = _as_int(params.get("chat_id")) or 0
            media = params.get("media")
            count = len(media) if isinstance(media, list) and media else 1
            results = []
            for _ in range(count):
                record = self._new_message(chat_id, "private", "[media group]", "[media group]", params)
                results.append(self._message_json(record))
            return 200, {"ok": True, "result": results}
        if method.startswith("send") and method not in ("sendChatAction",):
            chat_id = _as_int(params.get("chat_id"))
            if chat_id is None:
                return 200, {"ok": True, "result": True}
            text, plain = _message_text(params)
            if not text:
                text = plain = f"[{method}]"
            record = self._new_message(chat_id, str(params.get("chat_type") or "private"), text, plain, params)
            return 200, {"ok": True, "result": self._message_json(record)}
        if method == "editMessageText":
            chat_id = _as_int(params.get("chat_id")) or 0
            message_id = _as_int(params.get("message_id")) or 0
            with self.lock:
                record = self.messages.get((chat_id, message_id))
            if record is None:
                return 400, {"ok": False, "error_code": 400, "description": "message to edit not found"}
            text, plain = _message_text(params)
            if text == record.get("text"):
                return 400, {"ok": False, "error_code": 400, "description": "message is not modified"}
            with self.lock:
                record["text"] = text
                record["plain"] = plain
                record["parse_mode"] = params.get("parse_mode")
                if "reply_markup" in params:
                    record["reply_markup"] = params.get("reply_markup")
                edits = record["edits"]
                if isinstance(edits, list):
                    edits.append({"at": self.elapsed(), "text": text, "plain": plain})
            return 200, {"ok": True, "result": self._message_json(record)}
        if method == "editMessageReplyMarkup":
            chat_id = _as_int(params.get("chat_id")) or 0
            message_id = _as_int(params.get("message_id")) or 0
            with self.lock:
                record = self.messages.get((chat_id, message_id))
                if record is not None:
                    record["reply_markup"] = params.get("reply_markup")
            if record is None:
                return 400, {"ok": False, "error_code": 400, "description": "message to edit not found"}
            return 200, {"ok": True, "result": self._message_json(record)}
        if method == "deleteMessage":
            chat_id = _as_int(params.get("chat_id")) or 0
            message_id = _as_int(params.get("message_id")) or 0
            with self.lock:
                record = self.messages.get((chat_id, message_id))
                if record is not None:
                    record["deleted"] = True
            return 200, {"ok": True, "result": True}
        if method in (
            "answerCallbackQuery", "answerGuestQuery", "sendChatAction", "deleteWebhook",
            "setWebhook", "setMyCommands", "setMyName", "setMyShortDescription",
            "setMyDescription", "close",
        ):
            return 200, {"ok": True, "result": True}
        if method in ("getMyName", "getMyShortDescription", "getMyDescription", "getMyCommands"):
            return 200, {"ok": True, "result": {} if method != "getMyCommands" else []}
        return 200, {"ok": True, "result": True}

    def snapshot(self) -> dict[str, object]:
        with self.lock:
            messages = []
            for record in self.messages.values():
                messages.append({
                    "chat_id": record["chat_id"],
                    "message_id": record["message_id"],
                    "created_at": record["created_at"],
                    "text": record["text"],
                    "plain": record["plain"],
                    "deleted": record["deleted"],
                    "reply_markup": record["reply_markup"],
                    "edit_count": len(record["edits"]) if isinstance(record["edits"], list) else 0,
                    "edits": list(record["edits"]) if isinstance(record["edits"], list) else [],
                })
            return {
                "telegram_calls": list(self.telegram_calls),
                "provider_calls": list(self.provider_calls),
                "messages": messages,
            }


class _Handler(BaseHTTPRequestHandler):
    backend: FakeBackend
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, object]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        return self.rfile.read(length) if length > 0 else b""

    def _params(self) -> dict[str, object]:
        parsed = urlsplit(self.path)
        content_type = (self.headers.get("Content-Type") or "").lower()
        if self.command == "GET":
            return _decode_form(parsed.query)
        body = self._read_body()
        if "application/json" in content_type:
            try:
                data = json.loads(body.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}
        if "multipart/form-data" in content_type:
            return _parse_multipart(self.headers.get("Content-Type") or "", body)
        if "application/x-www-form-urlencoded" in content_type:
            return _decode_form(body.decode("utf-8", "replace"))
        if body:
            try:
                data = json.loads(body.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return _decode_form(body.decode("utf-8", "replace"))
        return {}

    def _write(self, data: bytes) -> bool:
        try:
            self.wfile.write(data)
            self.wfile.flush()
            return True
        except (ConnectionError, OSError):
            return False

    def _serve_munito(self, params: dict[str, object]) -> None:
        response = self.backend.next_provider_response("munito", params)
        mode = str(response.get("mode") or "text")
        if mode == "error":
            status = int(response.get("status") or 500)
            payload = {"error": {"message": str(response.get("message") or "provider error"), "type": "fake_error"}}
            self._send_json(status, payload)
            return
        if mode == "text":
            payload = {
                "choices": [{
                    "message": {"role": "assistant", "content": str(response.get("text") or "")},
                    "finish_reason": str(response.get("finish_reason") or "stop"),
                }],
                "usage": response.get("usage") or {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
            self._send_json(200, payload)
            return
        chunks = response.get("chunks") or []
        delay = float(response.get("delay_sec") or 0.02)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for piece in chunks:
            frame = {"choices": [{"delta": {"content": str(piece)}, "finish_reason": None}]}
            if not self._write(("data: " + json.dumps(frame, ensure_ascii=False) + "\n\n").encode("utf-8")):
                return
            if delay > 0:
                time.sleep(delay)
        if mode == "stream_error":
            error = response.get("error") or {"message": "stream interrupted", "code": 500}
            if not isinstance(error, dict):
                error = {"message": str(error), "code": 500}
            self._write(("data: " + json.dumps({"error": error}, ensure_ascii=False) + "\n\n").encode("utf-8"))
            return
        final = {
            "choices": [{"delta": {}, "finish_reason": str(response.get("finish_reason") or "stop")}],
            "usage": response.get("usage") or {"prompt_tokens": 1, "completion_tokens": len(chunks), "total_tokens": 1 + len(chunks)},
        }
        if self._write(("data: " + json.dumps(final, ensure_ascii=False) + "\n\n").encode("utf-8")):
            self._write(b"data: [DONE]\n\n")

    def _serve_gemini(self, params: dict[str, object]) -> None:
        response = self.backend.next_provider_response("gemini", params)
        self._send_json(200, response)

    def _serve_telegram(self, path: str, params: dict[str, object]) -> None:
        parts = path.strip("/").split("/")
        if len(parts) < 2 or not parts[0].startswith("bot"):
            self._send_json(404, {"ok": False, "error_code": 404, "description": "unknown bot path"})
            return
        method = parts[1]
        status, payload = self.backend.handle_telegram(method, params)
        self._send_json(status, payload)

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path == "/__health":
            self._send_json(200, {"ok": True})
            return
        if parsed.path.startswith("/file/"):
            data = b"fake-file"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if parsed.path.startswith("/bot"):
            self._serve_telegram(parsed.path, self._params())
            return
        if parsed.path.startswith("/munito/"):
            self._serve_munito(self._params())
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        params = self._params()
        if parsed.path.startswith("/bot"):
            self._serve_telegram(parsed.path, params)
            return
        if parsed.path.startswith("/munito/"):
            self._serve_munito(params)
            return
        if parsed.path == "/gemini/request":
            self._serve_gemini(params)
            return
        self._send_json(404, {"ok": False, "error": "not found"})


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, OSError)):
            return
        super().handle_error(request, client_address)


class FakeServer:
    """Runs FakeBackend on 127.0.0.1 in a background thread."""

    def __init__(self, backend: FakeBackend | None = None) -> None:
        self.backend = backend or FakeBackend()
        handler = type("HeadlessHandler", (_Handler,), {"backend": self.backend})
        self._server = _Server(("127.0.0.1", 0), handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, name="headless-fake-server", daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
