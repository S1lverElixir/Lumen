"""Per-chat / per-user contextvars carried into every log line."""

import contextvars

# id, making it impossible to reconstruct a single request's path from the log (prod 27.10.2026).
_LOG_CHAT: contextvars.ContextVar[str] = contextvars.ContextVar("log_chat", default="")
# one person, not two sources of bad answers (audit 16.11.2026).
_LOG_USER: contextvars.ContextVar[str] = contextvars.ContextVar("log_user", default="")
# one update, so two simultaneous turns in one chat are distinguishable (logging audit 08.12.2026).
_LOG_UPDATE: contextvars.ContextVar[str] = contextvars.ContextVar("log_update", default="")
