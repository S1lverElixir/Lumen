"""twin_stand.py - loopback doubles of the Telegram Bot API and provider HTTP endpoints.

The fakes sit at the HTTP boundary: the bot keeps its real aiogram session, its real
SSE parser and its real streaming loop, so a scenario exercises transport code that
unit-level mocks bypass. Nothing here touches the external network; every server
binds to 127.0.0.1 only.
"""
from __future__ import annotations

import json
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.client.telegram import TelegramAPIServer
from aiogram.types import Chat, Message, User
from aiohttp import web

from lumen.telegram_transport import IPv4AiohttpSession


class FakeApiError(Exception):
    """A Bot API error response (ok=false) for a method the real API would reject."""

    def __init__(self, error_code: int, description: str) -> None:
        super().__init__(description)
        self.error_code = error_code
        self.description = description


@dataclass
class TelegramCall:
    method: str
    payload: dict
    at: float
    error: str | None = None


class FakeTelegramAPI:
    """Minimal Bot API over loopback with a journal of every method call."""

    BOT_USER = {"id": 7000001, "is_bot": True, "first_name": "Twin", "username": "twin_bot"}

    def __init__(self) -> None:
        self.calls: list[TelegramCall] = []
        self.messages: dict[int, dict] = {}
        self._next_message_id = 1
        self.base_url = ""
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/bot{token}/{method}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def calls_of(self, method: str) -> list[TelegramCall]:
        return [call for call in self.calls if call.method == method]

    async def _handle(self, request: web.Request) -> web.Response:
        method = request.match_info["method"]
        # aiogram sends urlencoded form data by default, JSON for a few methods:
        # the real Bot API accepts both, so the double must too.
        if request.content_type == "application/json":
            try:
                payload = await request.json()
            except Exception:
                payload = {}
        else:
            payload = dict(await request.post())
        call = TelegramCall(method, payload, time.monotonic())
        self.calls.append(call)
        try:
            result = self._result(method, payload)
        except FakeApiError as exc:
            # The real API sends the method error with its HTTP status (400 for a bad
            # request) and ok=false; aiogram classifies the exception by that status.
            call.error = exc.description
            return web.json_response(
                {"ok": False, "error_code": exc.error_code, "description": exc.description},
                status=exc.error_code,
            )
        return web.json_response({"ok": True, "result": result})

    def _result(self, method: str, payload: dict):
        if method == "getMe":
            return dict(self.BOT_USER)
        if method in {"sendMessage", "sendRichMessage"}:
            return self._new_message(payload)
        if method == "editMessageText":
            message = self.messages.get(int(payload.get("message_id") or 0))
            if message is None:
                raise FakeApiError(400, "Bad Request: message to edit not found")
            if "text" in payload:
                message["text"] = payload["text"]
            return message
        if method == "editMessageReplyMarkup":
            message = self.messages.get(int(payload.get("message_id") or 0))
            if message is None:
                raise FakeApiError(400, "Bad Request: message to edit not found")
            return message
        if method == "deleteMessage":
            message_id = int(payload.get("message_id") or 0)
            if message_id not in self.messages:
                raise FakeApiError(400, "Bad Request: message to delete not found")
            self.messages.pop(message_id, None)
            return True
        if method == "sendChatAction":
            return True
        if method == "getFile":
            return {
                "file_id": payload.get("file_id", "file"),
                "file_unique_id": "unique",
                "file_size": 4,
                "file_path": "voice/file.ogg",
            }
        return True

    def _new_message(self, payload: dict) -> dict:
        try:
            chat_id = int(payload.get("chat_id"))
        except (TypeError, ValueError):
            chat_id = 0
        message = {
            "message_id": self._next_message_id,
            "date": int(time.time()),
            "chat": {"id": chat_id, "type": "private", "first_name": "Twin"},
            "from": dict(self.BOT_USER),
            "text": payload.get("text", ""),
        }
        self.messages[self._next_message_id] = message
        self._next_message_id += 1
        return message


class FakeMunito:
    """OpenAI-compatible SSE endpoint; the script is a queue of per-request plans."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.script: deque = deque()
        self.base_url = ""
        self._runner: web.AppRunner | None = None

    def enqueue(self, chunks, *, status: int = 200, error_chunk: str | None = None) -> None:
        self.script.append({"chunks": list(chunks), "status": status, "error_chunk": error_chunk})

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/chat/completions", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        self.requests.append(body)
        plan = self.script.popleft() if self.script else {"chunks": ["ok"], "status": 200, "error_chunk": None}
        if plan["status"] >= 400:
            return web.json_response(
                {"error": {"message": "no free capacity", "code": plan["status"]}},
                status=plan["status"],
            )
        response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for piece in plan["chunks"]:
            frame = {"choices": [{"delta": {"content": piece}}]}
            await response.write(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n".encode("utf-8"))
        if plan["error_chunk"]:
            frame = {"error": {"message": plan["error_chunk"], "code": 500}}
            await response.write(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n".encode("utf-8"))
        else:
            await response.write(b"data: [DONE]\n\n")
        await response.write_eof()
        return response


class FakeGemini:
    """Gemini streamGenerateContent over SSE; the script is a queue of chunk lists."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.script: deque = deque()
        self.base_url = ""
        self._runner: web.AppRunner | None = None

    def enqueue(self, chunks, *, finish_reason: str = "STOP") -> None:
        self.script.append({"chunks": list(chunks), "finish_reason": finish_reason})

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        self.requests.append({"path": request.path, "query": dict(request.query), "body": body})
        plan = self.script.popleft() if self.script else {"chunks": ["ok"], "finish_reason": "STOP"}
        response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        chunks = plan["chunks"]
        for index, piece in enumerate(chunks):
            payload = {
                "candidates": [{
                    "content": {"parts": [{"text": piece}], "role": "model"},
                    "finishReason": plan["finish_reason"] if index == len(chunks) - 1 else None,
                }],
                "usageMetadata": {
                    "promptTokenCount": 3,
                    "candidatesTokenCount": len(piece),
                    "totalTokenCount": 3 + len(piece),
                },
            }
            await response.write(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8"))
        await response.write_eof()
        return response


class Twin:
    """Starts all three doubles and hands out a real aiogram Bot and Message for a scenario."""

    def __init__(self) -> None:
        self.telegram = FakeTelegramAPI()
        self.munito = FakeMunito()
        self.gemini = FakeGemini()
        self.bot: Bot | None = None

    async def __aenter__(self) -> "Twin":
        await self.telegram.start()
        await self.munito.start()
        await self.gemini.start()
        self.bot = Bot(
            token="123456:TWIN",
            session=IPv4AiohttpSession(api=TelegramAPIServer.from_base(self.telegram.base_url)),
        )
        return self

    async def __aexit__(self, *exc_info) -> None:
        if self.bot is not None:
            await self.bot.session.close()
            self.bot = None
        await self.telegram.stop()
        await self.munito.stop()
        await self.gemini.stop()

    def message(self, chat_id: int, text: str = "Привет!") -> Message:
        return Message(
            # Incoming updates never share an id with the fake's own outbound counter,
            # so a scenario can tell the user's message from the answer bubble.
            message_id=1000,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="private"),
            from_user=User(id=111, is_bot=False, first_name="Owner"),
            text=text,
        )
