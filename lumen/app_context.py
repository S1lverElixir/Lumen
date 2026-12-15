"""Runtime holder for process-lifetime objects: aiogram Bot, genai client, shared aiohttp session, per-chat locks (B3)."""

from __future__ import annotations

from typing import Any


class AppContext:
    """Tests set fields directly on APP."""

    def __init__(self) -> None:
        self.bot: Any | None = None  # aiogram Bot
        self.client: Any | None = None  # genai Client
        self.http_session: Any | None = None  # shared aiohttp ClientSession
        self.chat_locks: dict[int, Any] = {}


APP = AppContext()
