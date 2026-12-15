"""Runtime holder for process-lifetime objects: aiogram Bot, genai client, shared aiohttp session, per-chat locks (B3)."""

from __future__ import annotations

from typing import Any


class AppContext:
    """Runtime singleton whose fields tests may set directly."""

    def __init__(self) -> None:
        self.bot: Any | None = None
        self.client: Any | None = None
        self.http_session: Any | None = None
        self.chat_locks: dict[int, Any] = {}


APP = AppContext()
