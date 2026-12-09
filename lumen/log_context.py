"""Per-chat / per-user contextvars carried into every log line."""

import contextvars
import re

# id, making it impossible to reconstruct a single request's path from the log (prod 27.10.2026).
_LOG_CHAT: contextvars.ContextVar[str] = contextvars.ContextVar("log_chat", default="")
# one person, not two sources of bad answers (audit 16.11.2026).
_LOG_USER: contextvars.ContextVar[str] = contextvars.ContextVar("log_user", default="")
# one update, so two simultaneous turns in one chat are distinguishable (logging audit 08.12.2026).
_LOG_UPDATE: contextvars.ContextVar[str] = contextvars.ContextVar("log_update", default="")

# C0/C1 controls plus bidi/zero-width marks: a contextvar or query value must
# never forge a log record or re-order it in a terminal (logging audit 08.12.2026).
_CONTROL_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)


def _safe_log_text(value: object, limit: int = 64) -> str:
    """One bounded, single-line log field. Total: a hostile __str__ or a
    cleared module global yields a placeholder instead of raising into the
    caller (an audit helper must never break the audited action)."""
    try:
        text = " ".join(str(value).split())
        return _CONTROL_CHARS_RE.sub("", text)[:limit]
    except Exception:
        return "<value>"
