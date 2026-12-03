"""lumen_limits.py. Sliding-window rate limiting and a queue of clarification buttons.
Split out from bot.py (P2 audit). Storage is in process memory, with no Telegram or LLM.
bot.py re-exports the names, so tests using bot.X did not change.
"""
from __future__ import annotations

import logging
import os
import time

_log = logging.getLogger("bot")
from typing import Any

def _env_number(name: str, default: float | int, *, cast: type = float,
                min_value: float | None = None, max_value: float | None = None) -> float | int:
    """Read a number from an environment variable with clear diagnostics.

    Previously, all timeouts and limits were read with bare int()/float(): a typo
    in an HF Variable (for example, ROUTE_MODEL_TIMEOUT_SEC=22s or an empty value)
    produced a bare ValueError at startup, meaning a crash loop with an unclear
    log instead of a clear message. Invalid values and values below the lower
    bound now fall back to the default with a WARNING (the bot keeps running)
    instead of crashing (audit 26.09.2026)."""
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return cast(default)
    try:
        value = cast(str(raw).strip())
    except (TypeError, ValueError):
        _log.warning("[setup] %s=%r is not a number — using default %s", name, raw, default)
        return cast(default)
    if min_value is not None and value < min_value:
        _log.warning("[setup] %s=%s is below the allowed minimum %s — using default %s", name, value, min_value, default)
        return cast(default)
    if max_value is not None and value > max_value:
        _log.warning("[setup] %s=%s is above the allowed maximum %s — using default %s", name, value, max_value, default)
        return cast(default)
    return value

RATE_LIMIT_MAX_REQUESTS = _env_number("RATE_LIMIT_MAX_REQUESTS", 5, cast=int, min_value=1)
RATE_LIMIT_WINDOW_SEC = _env_number("RATE_LIMIT_WINDOW_SEC", 30, min_value=1)
MAX_RATE_LIMIT_KEYS = _env_number("MAX_RATE_LIMIT_KEYS", 20000, cast=int, min_value=100)
user_rate_limits: dict[int, list[float]] = {}


def _cleanup_rate_limit_dict() -> None:
    """Cleanup once an hour. Empty keys accumulated forever and caused a slow leak."""
    now = time.time()
    stale = [uid for uid, ts in user_rate_limits.items() if not ts or now - ts[-1] > 3600]
    for uid in stale:
        user_rate_limits.pop(uid, None)


def _check_and_register_rate_limit(user_id: int | None) -> bool:
    """A 5/30 s window. On refusal, no marker is written, or the refusal would extend itself."""
    if not user_id:
        return False
    now = time.time()
    if user_id not in user_rate_limits and len(user_rate_limits) >= MAX_RATE_LIMIT_KEYS:
        _cleanup_rate_limit_dict()
        # Cleanup removes only stale entries; when fresh IDs are flooding in, a hard purge is needed (audit).
        # Trim to 90 percent of the cap so the dictionary is not scanned for every new ID.
        if len(user_rate_limits) >= MAX_RATE_LIMIT_KEYS:
            ordered = sorted(
                user_rate_limits,
                key=lambda uid: user_rate_limits[uid][-1] if user_rate_limits[uid] else 0,
            )
            drop = len(ordered) - int(MAX_RATE_LIMIT_KEYS * 0.9) + 1
            for uid in ordered[:drop]:
                user_rate_limits.pop(uid, None)
    timestamps = user_rate_limits.setdefault(user_id, [])
    while timestamps and now - timestamps[0] > RATE_LIMIT_WINDOW_SEC:
        timestamps.pop(0)
    if len(timestamps) >= RATE_LIMIT_MAX_REQUESTS:
        return True
    timestamps.append(now)
    return False


PICK_TTL_SEC = _env_number("PICK_TTL_SEC", 300, min_value=1)
MAX_PENDING_PICKS = _env_number("MAX_PENDING_PICKS", 500, cast=int, min_value=1)
# Memory only. After restart the buttons expire; this is expected.
_pending_picks: dict[str, dict[str, Any]] = {}


def _purge_expired_picks(now: float | None = None) -> None:
    """Remove stale entries when creating a new one: no separate loop was introduced."""
    now = time.monotonic() if now is None else now
    for token in [t for t, rec in _pending_picks.items() if rec["expires"] <= now]:
        del _pending_picks[token]


def _enforce_pending_picks_cap(pending_add: int = 0) -> None:
    """Memory cap for clarification buttons: above the limit, remove those
closest to expiry (AUD-G-001). pending_add accounts for the new token
that will be inserted immediately afterward (otherwise the maximum would be MAX+1)."""
    overflow = len(_pending_picks) + pending_add - MAX_PENDING_PICKS
    if overflow <= 0:
        return
    oldest = sorted(_pending_picks, key=lambda t: _pending_picks[t]["expires"])[:overflow]
    for token in oldest:
        del _pending_picks[token]

TG_MAX_LEN = 4096
TELEGRAM_REQUEST_TIMEOUT = _env_number("TELEGRAM_REQUEST_TIMEOUT", 45, min_value=1)
TELEGRAM_MEDIA_TIMEOUT = _env_number("TELEGRAM_MEDIA_TIMEOUT", 25, min_value=1)
# Telegram download cap: the Bot API does not serve files larger than 20 MB via
# getFile/path (audit D1, 30.09.2026) — reject a larger value before downloading.
TELEGRAM_DOWNLOAD_MAX_BYTES = _env_number("TELEGRAM_DOWNLOAD_MAX_BYTES", 20 * 1024 * 1024, cast=int, min_value=1024 * 1024)
# ── Automatic model router timings (see the "automatic
# model selection" below) ──
# No retries of the same model: any error immediately advances to the next in the route; the overall ROUTE_TOTAL_BUDGET_SEC keeps the chat lock from hanging for minutes.
ROUTE_MODEL_TIMEOUT_SEC = _env_number("ROUTE_MODEL_TIMEOUT_SEC", 22, min_value=1)
# Shared /draw budget of 120s: otherwise 5 models × 90s produced up to 7.5 minutes of a hanging "Generating" message (review 28.08.2026).
DRAW_TOTAL_BUDGET_SEC = _env_number("DRAW_TOTAL_BUDGET_SEC", 120, min_value=1)
# RICH_MESSAGES_ENABLED — sending final answers via sendRichMessage /
# editMessageText+rich_message (Bot API 10.1+: tables, headings, math).
# Kill switch for rendering problems on old clients: 0 — revert
# to the ordinary HTML path without redeploying code (restart only). Streaming changes always
# use regular HTML (transient); rich formatting applies only to final texts.
RICH_MESSAGES_ENABLED = os.getenv("RICH_MESSAGES_ENABLED", "1") == "1"
