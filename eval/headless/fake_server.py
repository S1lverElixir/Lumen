"""Loopback fake Telegram Bot API and provider endpoints for headless scenarios.

The wire shapes follow the official schemas where the bot can observe them:
- Telegram Bot API (sendMessage/sendRichMessage/editMessageText, callback_query,
  guest_message with answerGuestQuery, getFile, 429 parameters.retry_after).
- OpenAI-compatible Chat Completions (chat.completion / chat.completion.chunk
  metadata, tool_calls, include_usage chunk, [DONE]).
- Gemini REST generateContent / streamGenerateContent (alt=sse, error statuses,
  usageMetadata, finishReason).
- Groq OpenAI-compatible audio transcription ({"text": ...}).
- Cloudflare Workers AI text-to-image ({"success", "result": {"image"}, "errors"}).
- The Deno relay /read contract used by lumen/read_page.py.
"""
from __future__ import annotations

import base64
import html
import json
import re
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
OGG_FAKE = b"OggS\x00\x02" + b"\x00" * 64
HEADLESS_PROXY_SECRET = "headless-proxy-secret-not-a-secret"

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
    "reaction", "reactions", "media",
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


def _payload_image_count(value: object, depth: int = 0) -> int:
    """Count image parts in a provider payload (inline data or image_url)."""
    if depth > 20:
        return 0
    if isinstance(value, dict):
        count = 0
        for key, child in value.items():
            if key in ("image_url", "input_image", "image"):
                count += 1
                continue
            if key in ("inlineData", "inline_data"):
                if isinstance(child, dict):
                    mime = child.get("mime_type") or child.get("mimeType") or ""
                    if isinstance(mime, str) and mime.lower().startswith("image/"):
                        count += 1
                continue
            count += _payload_image_count(child, depth + 1)
        return count
    if isinstance(value, list):
        return sum(_payload_image_count(child, depth + 1) for child in value)
    if isinstance(value, str):
        return 1 if value.startswith("data:image/") else 0
    return 0


def _payload_has_image(value: object, depth: int = 0) -> bool:
    """True when a provider payload carries an inline image part."""
    return _payload_image_count(value, depth) > 0


def _payload_has_audio(value: object, depth: int = 0) -> bool:
    """True when a provider payload carries an inline audio part."""
    if depth > 20:
        return False
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "input_audio":
                return True
            if key in ("inlineData", "inline_data"):
                if isinstance(child, dict):
                    mime = child.get("mime_type") or child.get("mimeType") or ""
                    if isinstance(mime, str) and mime.lower().startswith("audio/"):
                        return True
                continue
            if _payload_has_audio(child, depth + 1):
                return True
        return False
    if isinstance(value, list):
        return any(_payload_has_audio(child, depth + 1) for child in value)
    if isinstance(value, str):
        return value.startswith("data:audio/")
    return False


def _payload_text(value: object, depth: int = 0, budget: int = 24000) -> str:
    """Concatenate textual prompt parts for assertions without dumping image base64 or system prompts."""
    if budget <= 0 or depth > 20:
        return ""
    if isinstance(value, dict):
        messages = value.get("messages")
        if isinstance(messages, list):
            filtered = [
                item for item in messages
                if not (isinstance(item, dict) and item.get("role") == "system")
            ]
            if filtered:
                return _payload_text(filtered, depth + 1, budget)
        contents = value.get("contents")
        if isinstance(contents, list):
            return _payload_text(contents, depth + 1, budget)
        parts: list[str] = []
        for key, child in value.items():
            if key in ("data", "b64_json", "image", "image_url", "url"):
                continue
            text = _payload_text(child, depth + 1, budget - sum(len(p) for p in parts))
            if text:
                parts.append(text)
            if sum(len(p) for p in parts) >= budget:
                break
        return "\n".join(parts)
    if isinstance(value, list):
        parts = []
        used = 0
        for child in value:
            text = _payload_text(child, depth + 1, budget - used)
            if text:
                parts.append(text)
                used += len(text) + 1
            if used >= budget:
                break
        return "\n".join(parts)
    if isinstance(value, str):
        return value[:budget]
    return ""


def _outgoing_chat_type(chat_id: int, params: dict[str, object]) -> str:
    explicit = str(params.get("chat_type") or "").strip()
    if explicit:
        return explicit
    return "private" if chat_id >= 0 else "supergroup"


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
        self.limits: dict[str, object] = {}
        self.search_fixture: dict[str, object] = {}
        self.read_pages: dict[str, object] = {}
        self.expected_proxy_secret = HEADLESS_PROXY_SECRET
        self.base_url = ""
        self.active_provider_requests = 0
        self.seq = 0

    def begin_provider_request(self) -> None:
        with self.lock:
            self.active_provider_requests += 1

    def end_provider_request(self) -> None:
        with self.lock:
            self.active_provider_requests = max(0, self.active_provider_requests - 1)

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

    def _provider_call_entry(self, provider: str, payload: dict[str, object],
                              response: dict[str, object]) -> dict[str, object]:
        images = _payload_image_count(payload)
        return {
            "at": self.elapsed(),
            "provider": provider,
            "model": payload.get("model") or payload.get("model_id") or "",
            "stream": bool(payload.get("stream")),
            "kind": response.get("mode") or "text",
            "status": response.get("status"),
            "chunks": len(response.get("chunks") or []) if isinstance(response.get("chunks"), list) else 0,
            "has_image": images > 0,
            "image_count": images,
            "has_audio": _payload_has_audio(payload),
            "request_text": _payload_text(payload),
        }

    def record_provider_call(self, provider: str, payload: dict[str, object],
                             response: dict[str, object]) -> None:
        with self.lock:
            self.provider_calls.append(self._provider_call_entry(provider, payload, response))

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
            self.provider_calls.append(self._provider_call_entry(provider, payload, response))
            return response

    def pop_fault(self, method: str) -> dict[str, object] | None:
        with self.lock:
            for index, fault in enumerate(self.telegram_faults):
                if fault.get("method") == method:
                    return dict(self.telegram_faults.pop(index))
        return None

    def record_telegram_call(self, method: str, params: dict[str, object]) -> dict[str, object]:
        with self.lock:
            self.seq += 1
            call = {
                "seq": self.seq,
                "at": self.elapsed(),
                "method": method,
                "params": params,
            }
            self.telegram_calls.append(call)
            return call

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
                "last_edit_at": None,
            }
            self.messages[(chat_id, message_id)] = record
            return record

    def _message_json(self, record: dict[str, object], extra: dict[str, object] | None = None) -> dict[str, object]:
        chat_id = int(record["chat_id"])
        chat_type = str(record.get("chat_type") or "private")
        if chat_type == "private":
            chat = {"id": chat_id, "type": "private", "first_name": "Tester", "username": "tester"}
        else:
            chat = {"id": chat_id, "type": chat_type, "title": "Headless Group"}
        payload = {
            "message_id": int(record["message_id"]),
            "date": int(time.time()),
            "chat": chat,
            "from": BOT_USER,
            "text": str(record.get("plain") or ""),
        }
        if extra:
            payload.update(extra)
        return payload

    def _media_extra(self, method: str, message_id: int) -> dict[str, object]:
        if method == "sendPhoto":
            return {"photo": [{"file_id": f"sent_photo_{message_id}", "file_unique_id": f"sp{message_id}",
                               "width": 1, "height": 1, "file_size": len(PNG_1X1)}]}
        if method == "sendDocument":
            return {"document": {"file_id": f"sent_doc_{message_id}", "file_unique_id": f"sd{message_id}",
                                 "file_name": "file.bin", "mime_type": "application/octet-stream"}}
        if method == "sendVoice":
            return {"voice": {"file_id": f"sent_voice_{message_id}", "file_unique_id": f"sv{message_id}",
                              "duration": 1, "mime_type": "audio/ogg"}}
        if method == "sendVideo":
            return {"video": {"file_id": f"sent_video_{message_id}", "file_unique_id": f"svid{message_id}",
                              "width": 1, "height": 1, "duration": 1}}
        return {}

    def handle_telegram(self, method: str, params: dict[str, object]) -> tuple[int, dict[str, object]]:
        call = self.record_telegram_call(method, params)
        status, payload = self._handle_telegram(method, params)
        with self.lock:
            call["status"] = status
            call["ok"] = bool(payload.get("ok"))
        return status, payload

    def _handle_telegram(self, method: str, params: dict[str, object]) -> tuple[int, dict[str, object]]:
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
            safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", file_id) or "file"
            size = len(PNG_1X1) if "photo" in safe_id.lower() or "image" in safe_id.lower() else len(OGG_FAKE)
            return 200, {"ok": True, "result": {
                "file_id": file_id, "file_unique_id": "u" + safe_id[:8],
                "file_size": size, "file_path": "fake/" + safe_id,
            }}
        if method in ("sendMessage", "sendRichMessage"):
            chat_id = _as_int(params.get("chat_id"))
            if chat_id is None:
                return 400, {"ok": False, "error_code": 400, "description": "chat_id is required"}
            text, plain = _message_text(params)
            record = self._new_message(chat_id, _outgoing_chat_type(chat_id, params), text, plain, params)
            return 200, {"ok": True, "result": self._message_json(record)}
        if method == "sendMediaGroup":
            chat_id = _as_int(params.get("chat_id")) or 0
            media = params.get("media")
            count = len(media) if isinstance(media, list) and media else 1
            results = []
            for _ in range(count):
                record = self._new_message(chat_id, _outgoing_chat_type(chat_id, params), "[media group]", "[media group]", params)
                results.append(self._message_json(record))
            return 200, {"ok": True, "result": results}
        if method.startswith("send") and method not in ("sendChatAction",):
            chat_id = _as_int(params.get("chat_id"))
            if chat_id is None:
                return 200, {"ok": True, "result": True}
            text, plain = _message_text(params)
            if not text:
                text = plain = f"[{method}]"
            record = self._new_message(chat_id, _outgoing_chat_type(chat_id, params), text, plain, params)
            extra = self._media_extra(method, int(record["message_id"]))
            return 200, {"ok": True, "result": self._message_json(record, extra)}
        if method in ("editMessageText", "editMessageReplyMarkup"):
            chat_id = _as_int(params.get("chat_id")) or 0
            message_id = _as_int(params.get("message_id")) or 0
            with self.lock:
                record = self.messages.get((chat_id, message_id))
            if record is None:
                return 400, {"ok": False, "error_code": 400, "description": "message to edit not found"}
            min_interval = self.limits.get("edit_min_interval_sec")
            if isinstance(min_interval, (int, float)) and min_interval > 0:
                with self.lock:
                    last = record.get("last_edit_at")
                    now = time.monotonic()
                    if isinstance(last, float) and now - last < float(min_interval):
                        retry_after = max(1, int(float(min_interval) - (now - last) + 0.999))
                        return 429, {
                            "ok": False, "error_code": 429,
                            "description": f"Too Many Requests: retry after {retry_after}",
                            "parameters": {"retry_after": retry_after},
                        }
                    record["last_edit_at"] = now
            if method == "editMessageReplyMarkup":
                with self.lock:
                    record["reply_markup"] = params.get("reply_markup")
                return 200, {"ok": True, "result": self._message_json(record)}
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
        if method == "deleteMessage":
            chat_id = _as_int(params.get("chat_id")) or 0
            message_id = _as_int(params.get("message_id")) or 0
            with self.lock:
                record = self.messages.get((chat_id, message_id))
                if record is not None:
                    record["deleted"] = True
            return 200, {"ok": True, "result": True}
        if method == "answerGuestQuery":
            query_id = str(params.get("guest_query_id") or "guest-query")
            return 200, {"ok": True, "result": {"inline_message_id": f"guest_{query_id}"}}
        if method in (
            "answerCallbackQuery", "sendChatAction", "deleteWebhook",
            "setWebhook", "setMyCommands", "setMyName", "setMyShortDescription",
            "setMyDescription", "close",
        ):
            return 200, {"ok": True, "result": True}
        if method in ("getMyName", "getMyShortDescription", "getMyDescription", "getMyCommands"):
            return 200, {"ok": True, "result": {} if method != "getMyCommands" else []}
        return 200, {"ok": True, "result": True}

    def latest_message_payload(self, chat_id: int) -> dict[str, object] | None:
        """Return a Bot API Message object for the newest active outgoing message in chat."""
        with self.lock:
            candidates = [
                record for record in self.messages.values()
                if record.get("chat_id") == chat_id and not record.get("deleted")
            ]
            if not candidates:
                return None
            record = max(candidates, key=lambda item: int(item.get("message_id") or 0))
            payload = self._message_json(record)
            if record.get("reply_markup") is not None:
                payload["reply_markup"] = record["reply_markup"]
            return payload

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
                "telegram_calls": [dict(call) for call in self.telegram_calls],
                "provider_calls": [dict(call) for call in self.provider_calls],
                "messages": messages,
                "active_provider_requests": self.active_provider_requests,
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
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            chunks = []
            while True:
                line = self.rfile.readline(64)
                if not line:
                    break
                size_text = line.split(b";", 1)[0].strip()
                try:
                    size = int(size_text, 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline(2)
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline(2)
            return b"".join(chunks)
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
        created = int(time.time())
        completion_id = f"chatcmpl-headless-{self.backend.seq}"
        model = str(params.get("model") or "headless-model")
        if mode == "error":
            status = int(response.get("status") or 500)
            payload = {"error": {
                "message": str(response.get("message") or "provider error"),
                "type": "fake_error",
                "param": None,
                "code": status,
            }}
            self._send_json(status, payload)
            return
        if mode == "hang":
            # The request is accepted and never answered: the client must hit its own
            # timeout. A merely slow answer would not test that path.
            time.sleep(float(response.get("hang_sec") or 60.0))
            self._send_json(504, {"error": {
                "message": "fake provider hung", "type": "fake_hang", "param": None, "code": 504,
            }})
            return
        if mode == "text":
            tool_calls = response.get("tool_calls")
            if "content" in response:
                content = response.get("content")
            elif "text" in response:
                content = str(response.get("text") or "")
            else:
                content = None if tool_calls else ""
            message: dict[str, object] = {"role": "assistant", "content": content}
            if tool_calls:
                message["tool_calls"] = tool_calls
            finish_reason = response.get("finish_reason") or ("tool_calls" if tool_calls else "stop")
            payload = {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [{
                    "index": 0,
                    "message": message,
                    "finish_reason": str(finish_reason),
                }],
                "usage": response.get("usage") or {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
            self._send_json(200, payload)
            return
        chunks = response.get("chunks") or []
        delay = float(response.get("delay_sec") or 0.02)
        usage = response.get("usage") or {
            "prompt_tokens": 1, "completion_tokens": len(chunks), "total_tokens": 1 + len(chunks),
        }
        stream_options = params.get("stream_options")
        include_usage = isinstance(stream_options, dict) and bool(stream_options.get("include_usage"))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for piece in chunks:
            frame = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{
                    "index": 0,
                    "delta": {"content": str(piece)},
                    "finish_reason": None,
                }],
                "usage": None,
            }
            if not self._write(("data: " + json.dumps(frame, ensure_ascii=False) + "\n\n").encode("utf-8")):
                return
            if delay > 0:
                time.sleep(delay)
        if mode == "stream_error":
            error = response.get("error") or {"message": "stream interrupted", "code": 500}
            if not isinstance(error, dict):
                error = {"message": str(error), "code": 500}
            frame = {"error": {
                "message": str(error.get("message") or "stream interrupted"),
                "type": "server_error",
                "param": None,
                "code": error.get("code", 500),
            }}
            self._write(("data: " + json.dumps(frame, ensure_ascii=False) + "\n\n").encode("utf-8"))
            return
        final = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{
                "index": 0,
                "delta": {},
                "finish_reason": str(response.get("finish_reason") or "stop"),
            }],
            "usage": None,
        }
        if not self._write(("data: " + json.dumps(final, ensure_ascii=False) + "\n\n").encode("utf-8")):
            return
        if include_usage:
            usage_frame = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [],
                "usage": usage,
            }
            if not self._write(("data: " + json.dumps(usage_frame, ensure_ascii=False) + "\n\n").encode("utf-8")):
                return
        self._write(b"data: [DONE]\n\n")

    @staticmethod
    def _gemini_finish_reason(value: object) -> str:
        text = str(value or "STOP").strip().lower()
        if text == "length":
            return "MAX_TOKENS"
        if text == "stop":
            return "STOP"
        return text.upper()

    @staticmethod
    def _gemini_usage(response: dict[str, object], chunks: list[object]) -> dict[str, object]:
        usage = response.get("usage")
        if not isinstance(usage, dict):
            usage = {"prompt_tokens": 1, "completion_tokens": len(chunks), "total_tokens": 1 + len(chunks)}
        return {
            "promptTokenCount": usage.get("prompt_tokens", usage.get("promptTokenCount", 1)),
            "candidatesTokenCount": usage.get("completion_tokens", usage.get("candidatesTokenCount", len(chunks))),
            "totalTokenCount": usage.get("total_tokens", usage.get("totalTokenCount", 1 + len(chunks))),
        }

    @staticmethod
    def _gemini_error_status(status: int) -> str:
        return {
            400: "INVALID_ARGUMENT",
            401: "UNAUTHENTICATED",
            403: "PERMISSION_DENIED",
            404: "NOT_FOUND",
            429: "RESOURCE_EXHAUSTED",
            500: "INTERNAL",
            503: "UNAVAILABLE",
            504: "DEADLINE_EXCEEDED",
        }.get(status, "UNKNOWN")

    def _serve_gemini_http(self, path: str, params: dict[str, object], query: str = "") -> bool:
        match = re.search(r"/models/([^/:]+):(generateContent|streamGenerateContent)", path)
        if not match:
            return False
        model = unquote(match.group(1))
        stream = match.group(2) == "streamGenerateContent"
        payload = dict(params)
        payload["model"] = model
        payload["stream"] = stream
        response = self.backend.next_provider_response("gemini", payload)
        mode = str(response.get("mode") or "text")
        if mode == "error":
            status = int(response.get("status") or 500)
            self._send_json(status, {"error": {
                "code": status,
                "message": str(response.get("message") or "fake gemini error"),
                "status": self._gemini_error_status(status),
            }})
            return True
        if mode == "hang":
            # Accepted and never answered: the caller must time out on its own.
            time.sleep(float(response.get("hang_sec") or 60.0))
            self._send_json(504, {"error": {
                "code": 504, "message": "fake gemini hung", "status": "DEADLINE_EXCEEDED",
            }})
            return True
        chunks = list(response.get("chunks") or [])
        text = str(response.get("text") or "".join(str(piece) for piece in chunks))
        finish_reason = self._gemini_finish_reason(response.get("finish_reason"))
        usage = self._gemini_usage(response, chunks)
        model_version = str(response.get("model_version") or f"{model}-headless")
        response_id = f"resp-headless-{self.backend.seq}"
        if not stream:
            self._send_json(200, {
                "candidates": [{
                    "content": {"role": "model", "parts": [{"text": text}]},
                    "finishReason": finish_reason,
                }],
                "usageMetadata": usage,
                "modelVersion": model_version,
                "responseId": response_id,
            })
            return True
        delay = float(response.get("delay_sec") or 0.02)
        use_sse = "sse" in parse_qs(query).get("alt", [])
        if not use_sse:
            frames = []
            for piece in chunks:
                frames.append({
                    "candidates": [{
                        "content": {"role": "model", "parts": [{"text": str(piece)}]},
                    }],
                    "modelVersion": model_version,
                    "responseId": response_id,
                })
            if delay > 0 and chunks:
                time.sleep(min(delay, 0.05))
            frames.append({
                "candidates": [{
                    "content": {"role": "model", "parts": [{"text": ""}]},
                    "finishReason": finish_reason,
                }],
                "usageMetadata": usage,
                "modelVersion": model_version,
                "responseId": response_id,
            })
            self._send_json(200, frames)
            return True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for piece in chunks:
            frame = {
                "candidates": [{
                    "content": {"role": "model", "parts": [{"text": str(piece)}]},
                }],
                "modelVersion": model_version,
                "responseId": response_id,
            }
            if not self._write(("data: " + json.dumps(frame, ensure_ascii=False) + "\n\n").encode("utf-8")):
                return True
            if delay > 0:
                time.sleep(delay)
        if mode == "stream_error":
            error = response.get("error") or {"message": "stream interrupted", "code": 500}
            if not isinstance(error, dict):
                error = {"message": str(error), "code": 500}
            self._write(("data: " + json.dumps({"error": error}, ensure_ascii=False) + "\n\n").encode("utf-8"))
            return True
        final = {
            "candidates": [{
                "content": {"role": "model", "parts": [{"text": ""}]},
                "finishReason": finish_reason,
            }],
            "usageMetadata": usage,
            "modelVersion": model_version,
            "responseId": response_id,
        }
        self._write(("data: " + json.dumps(final, ensure_ascii=False) + "\n\n").encode("utf-8"))
        return True

    def _serve_gemini_interactions(self, params: dict[str, object]) -> None:
        payload = dict(params)
        payload["model"] = payload.get("model") or "gemini-interactions"
        payload["stream"] = bool(payload.get("stream"))
        response = self.backend.next_provider_response("gemini", payload)
        mode = str(response.get("mode") or "text")
        if mode == "error":
            status = int(response.get("status") or 500)
            self._send_json(status, {"error": {
                "code": status,
                "message": str(response.get("message") or "fake gemini error"),
                "status": self._gemini_error_status(status),
            }})
            return
        if mode == "hang":
            time.sleep(float(response.get("hang_sec") or 60.0))
            self._send_json(504, {"error": {
                "code": 504, "message": "fake gemini hung", "status": "DEADLINE_EXCEEDED",
            }})
            return
        self._send_json(200, {
            "id": "interaction-headless",
            "object": "interaction",
            "status": "completed",
            "outputs": [],
        })

    def _serve_groq(self, params: dict[str, object]) -> None:
        payload = {"model": params.get("model") or "whisper-large-v3-turbo", "stream": False}
        response = self.backend.next_provider_response("groq", payload)
        if str(response.get("mode") or "text") == "error":
            status = int(response.get("status") or 500)
            self._send_json(status, {"error": {
                "message": str(response.get("message") or "groq error"),
                "type": "server_error",
                "param": None,
                "code": status,
            }})
            return
        self._send_json(200, {"text": str(response.get("text") or "")})

    def _serve_cloudflare(self, params: dict[str, object]) -> None:
        payload = {"model": params.get("model") or "cloudflare-image", "stream": False}
        if "cloudflare" in self.backend.scripts:
            response = self.backend.next_provider_response("cloudflare", payload)
        else:
            response = {"mode": "image"}
            self.backend.record_provider_call("cloudflare", payload, response)
        if str(response.get("mode") or "image") == "error":
            status = int(response.get("status") or 500)
            self._send_json(status, {
                "success": False,
                "errors": [{"code": status, "message": str(response.get("message") or "cloudflare error")}],
                "messages": [],
                "result": None,
            })
            return
        self._send_json(200, {
            "success": True,
            "errors": [],
            "messages": [],
            "result": {"image": base64.b64encode(PNG_1X1).decode("ascii")},
        })

    def _serve_pollinations(self, params: dict[str, object]) -> None:
        payload = {"model": "pollinations", "stream": False}
        if "pollinations" in self.backend.scripts:
            response = self.backend.next_provider_response("pollinations", payload)
        else:
            response = {"mode": "image"}
            self.backend.record_provider_call("pollinations", payload, response)
        if str(response.get("mode") or "image") == "error":
            status = int(response.get("status") or 500)
            self._send_json(status, {"error": {
                "code": status,
                "message": str(response.get("message") or "pollinations error"),
            }})
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(PNG_1X1)))
        self.end_headers()
        self.wfile.write(PNG_1X1)

    def _serve_search(self, path: str, params: dict[str, object]) -> None:
        endpoint = path[len("/search/"):].split("/", 1)[0] if path.startswith("/search/") else "search"
        self.backend.record_provider_call("search", {"model": endpoint, "stream": False}, {"mode": "text"})
        fixture = self.backend.search_fixture
        if endpoint == "ddg":
            body = fixture.get("ddg_lite_html", fixture.get("ddg_html"))
            if body is None:
                body = (
                    '<a rel="nofollow" href="https://example.com/cats">Cats news</a>'
                    "<td class='result-snippet'>Cats are popular pets in the latest report.</td>"
                )
            data = str(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if endpoint == "ddg_html":
            body = fixture.get("ddg_full_html", fixture.get("ddg_html"))
            if body is None:
                body = (
                    '<a class="result__a" href="https://example.com/cats">Cats news</a>'
                    '<a class="result__snippet">Cats are popular pets in the latest report.</a>'
                )
            data = str(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if endpoint in ("bing", "bing_news", "google_news"):
            key = "rss" if endpoint != "google_news" else "google_rss"
            body = fixture.get(key)
            if body is None:
                body = '<rss version="2.0"><channel></channel></rss>'
            data = str(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if endpoint == "wiki":
            self._send_json(200, {"query": {"pages": {}}})
            return
        if endpoint == "wikidata":
            if "/entity/" in path:
                self._send_json(200, {})
            else:
                self._send_json(200, {"search": []})
            return
        if endpoint in ("coingecko", "fx", "weather", "geocode"):
            self._send_json(200, {})
            return
        if endpoint in ("youtube", "steam", "stackexchange"):
            self._send_json(200, {"items": []})
            return
        self._send_json(200, {})

    def _serve_read(self, params: dict[str, object]) -> None:
        secret = self.headers.get("X-Lumen-Proxy-Secret") or ""
        if secret != self.backend.expected_proxy_secret:
            self._send_json(401, {"error": "proxy secret required"})
            return
        url = str(params.get("url") or "").strip()
        fixture = self.backend.read_pages.get(url)
        if not url or fixture is None:
            self.backend.record_provider_call(
                "read_page", {"model": url, "stream": False},
                {"mode": "text", "status": 404, "message": "no page fixture"},
            )
            self._send_json(404, {"error": "no page fixture"})
            return
        if isinstance(fixture, str):
            fixture = {"status": 200, "content_type": "text/html; charset=utf-8", "body": fixture}
        if not isinstance(fixture, dict):
            fixture = {}
        status = int(fixture.get("status") or 200)
        body = str(fixture.get("body") or "")
        if status != 200:
            self.backend.record_provider_call(
                "read_page", {"model": url, "stream": False},
                {"mode": "text", "status": status, "message": "fixture status"},
            )
            self._send_json(status, {"error": f"fixture status {status}"})
            return
        self.backend.record_provider_call(
            "read_page", {"model": url, "stream": False},
            {"mode": "text", "status": 200},
        )
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", str(fixture.get("content_type") or "text/html; charset=utf-8"))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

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
            low = parsed.path.lower()
            if "voice" in low or "ogg" in low or "audio" in low:
                data, content_type = OGG_FAKE, "audio/ogg"
            elif "photo" in low or "image" in low or "png" in low:
                data, content_type = PNG_1X1, "image/png"
            else:
                data, content_type = b"fake-file", "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if parsed.path.startswith("/bot"):
            self._serve_telegram(parsed.path, self._params())
            return
        if parsed.path.startswith("/munito/"):
            self.backend.begin_provider_request()
            try:
                self._serve_munito(self._params())
            finally:
                self.backend.end_provider_request()
            return
        if parsed.path == "/read":
            self._serve_read(self._params())
            return
        if parsed.path.startswith("/search/"):
            self.backend.begin_provider_request()
            try:
                self._serve_search(parsed.path, self._params())
            finally:
                self.backend.end_provider_request()
            return
        if parsed.path.startswith("/pollinations/"):
            self.backend.begin_provider_request()
            try:
                self._serve_pollinations(self._params())
            finally:
                self.backend.end_provider_request()
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        params = self._params()
        if parsed.path.startswith("/bot"):
            self._serve_telegram(parsed.path, params)
            return
        if parsed.path.startswith("/munito/"):
            self.backend.begin_provider_request()
            try:
                self._serve_munito(params)
            finally:
                self.backend.end_provider_request()
            return
        if ":generateContent" in parsed.path or ":streamGenerateContent" in parsed.path:
            self.backend.begin_provider_request()
            try:
                if self._serve_gemini_http(parsed.path, params, parsed.query):
                    return
            finally:
                self.backend.end_provider_request()
        if parsed.path.endswith("/interactions"):
            self.backend.begin_provider_request()
            try:
                self._serve_gemini_interactions(params)
            finally:
                self.backend.end_provider_request()
            return
        if parsed.path.startswith("/groq/"):
            self.backend.begin_provider_request()
            try:
                self._serve_groq(params)
            finally:
                self.backend.end_provider_request()
            return
        if parsed.path.startswith("/cloudflare/"):
            self.backend.begin_provider_request()
            try:
                self._serve_cloudflare(params)
            finally:
                self.backend.end_provider_request()
            return
        if parsed.path.startswith("/search/"):
            self.backend.begin_provider_request()
            try:
                self._serve_search(parsed.path, params)
            finally:
                self.backend.end_provider_request()
            return
        self._send_json(404, {"ok": False, "error": "not found"})


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    block_on_close = False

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
        self.backend.base_url = self.base_url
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
