"""Runtime holder for process-lifetime objects: aiogram Bot, genai client, shared aiohttp session, per-chat locks (B3)."""

from __future__ import annotations

from typing import Any


class AppContext:
    """Tests set fields directly on APP; bot.py keeps a read bridge until B4."""

    def __init__(self) -> None:
        self.bot: Any | None = None  # aiogram Bot
        self.client: Any | None = None  # genai Client
        self.http_session: Any | None = None  # shared aiohttp ClientSession
        self.chat_locks: dict[int, Any] = {}
        self.state_ready = False

    def reset(self) -> None:
        self.bot = None
        self.client = None
        self.http_session = None
        self.chat_locks.clear()
        self.state_ready = False


APP = AppContext()
