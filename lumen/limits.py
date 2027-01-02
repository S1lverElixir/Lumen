"""lumen/limits.py. Sliding-window rate limiting and a queue of clarification buttons.
Split out from bot.py. Storage is in process memory, with no Telegram or LLM.
bot.py re-exports the names, so tests using bot.X did not change.
"""
from __future__ import annotations

import logging
import math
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
    instead of crashing."""
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return cast(default)
    try:
        value = cast(str(raw).strip())
    except (TypeError, ValueError):
        _log.warning("[setup] %s=%r is not a number — using default %s", name, raw, default)
        return cast(default)
    if isinstance(value, float) and not math.isfinite(value):
        _log.warning("[setup] %s=%r is not a finite number — using default %s", name, raw, default)
        return cast(default)
    if min_value is not None and value < min_value:
        _log.warning("[setup] %s=%s is below the allowed minimum %s — using default %s", name, value, min_value, default)
        return cast(default)
    if max_value is not None and value > max_value:
        _log.warning("[setup] %s=%s is above the allowed maximum %s — using default %s", name, value, max_value, default)
        return cast(default)
    return value

def _env_switch(name: str, default: bool = True) -> bool:
    """One grammar for every on/off switch: 1/true/yes/on and 0/false/no/off.

    An empty or unrecognized value keeps the default, so a typo never flips a
    kill switch. Before this, each switch parsed its own way: RICH_MESSAGES_ENABLED
    compared to "1", so an operator writing "true" silently DISABLED rich messages.
    """
    raw = (os.getenv(name) or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


RATE_LIMIT_MAX_REQUESTS = _env_number("RATE_LIMIT_MAX_REQUESTS", 8, cast=int, min_value=1)
RATE_LIMIT_WINDOW_SEC = _env_number("RATE_LIMIT_WINDOW_SEC", 30, min_value=1)
MAX_RATE_LIMIT_KEYS = _env_number("MAX_RATE_LIMIT_KEYS", 20000, cast=int, min_value=100)
user_rate_limits: dict[int, list[float]] = {}
# The privacy switch must not be blocked by a busy conversation: its own window is separate.
settings_rate_limits: dict[int, list[float]] = {}
# Empty /draw and /tts replies must not consume the normal window, but an
# unlimited stream of them still floods Telegram: a separate small bucket.
blank_command_rate_limits: dict[int, list[float]] = {}
# New per-day search/TikTok budgets live in the limits owner module instead of
# growing the bot.py hub; quotas and flows read them from here.
DAILY_USER_SEARCH_LIMIT = _env_number("DAILY_USER_SEARCH_LIMIT", 60, cast=int, min_value=1)
DAILY_USER_TIKTOK_LIMIT = _env_number("DAILY_USER_TIKTOK_LIMIT", 20, cast=int, min_value=1)
DAILY_USER_TIKTOK_BYTES_LIMIT = _env_number(
    "DAILY_USER_TIKTOK_BYTES_LIMIT", 1024 * 1024 * 1024, cast=int, min_value=1024,
)
TIKTOK_DAILY_BYTES_LIMIT = _env_number(
    "TIKTOK_DAILY_BYTES_LIMIT", 5 * 1024 * 1024 * 1024, cast=int, min_value=1024 * 1024,
)
# Navigation is not a chat message: a wider separate window keeps a three-screen
# walk (open, section, back) usable. Hardcoded on purpose; see docs/ENVIRONMENT.md.
SETTINGS_VIEW_MAX_REQUESTS = 15
settings_view_rate_limits: dict[int, list[float]] = {}


def _cleanup_bucket(bucket: dict[int, list[float]], window_sec: float | None = None) -> None:
    now = time.time()
    max_age = max(3600.0, window_sec if window_sec is not None else RATE_LIMIT_WINDOW_SEC)
    stale = [uid for uid, ts in bucket.items() if not ts or now - ts[-1] > max_age]
    for uid in stale:
        bucket.pop(uid, None)


def _cleanup_rate_limit_dict() -> None:
    """Cleanup once an hour. Empty keys accumulated forever and caused a slow leak."""
    _cleanup_bucket(user_rate_limits, RATE_LIMIT_WINDOW_SEC)
    _cleanup_bucket(settings_rate_limits, RATE_LIMIT_WINDOW_SEC)
    _cleanup_bucket(settings_view_rate_limits, RATE_LIMIT_WINDOW_SEC)
    _cleanup_bucket(blank_command_rate_limits, RATE_LIMIT_WINDOW_SEC)


def _check_window(
    bucket: dict[int, list[float]], user_id: int | None,
    max_requests: int, window_sec: float,
) -> bool:
    """Sliding window. On refusal, no marker is written, or the refusal would extend itself."""
    if not user_id:
        return False
    now = time.time()
    if user_id not in bucket and len(bucket) >= MAX_RATE_LIMIT_KEYS:
        _cleanup_bucket(bucket, window_sec)
        # Cleanup removes only stale entries; when fresh IDs are flooding in, a hard purge is needed.
        # Trim to 90 percent of the cap so the dictionary is not scanned for every new ID.
        if len(bucket) >= MAX_RATE_LIMIT_KEYS:
            ordered = sorted(
                bucket,
                key=lambda uid: bucket[uid][-1] if bucket[uid] else 0,
            )
            drop = len(ordered) - int(MAX_RATE_LIMIT_KEYS * 0.9) + 1
            for uid in ordered[:drop]:
                bucket.pop(uid, None)
    timestamps = bucket.setdefault(user_id, [])
    while timestamps and now - timestamps[0] > window_sec:
        timestamps.pop(0)
    if len(timestamps) >= max_requests:
        return True
    timestamps.append(now)
    return False


def _check_and_register_rate_limit(user_id: int | None) -> bool:
    """A 5/30 s window shared by ordinary chat messages."""
    return _check_window(user_rate_limits, user_id, RATE_LIMIT_MAX_REQUESTS, RATE_LIMIT_WINDOW_SEC)


def _check_and_register_settings_rate_limit(user_id: int | None) -> bool:
    """A separate 5/30 s window: a long conversation must not block the privacy switch."""
    return _check_window(settings_rate_limits, user_id, RATE_LIMIT_MAX_REQUESTS, RATE_LIMIT_WINDOW_SEC)


def _check_and_register_blank_command_rate_limit(user_id: int | None) -> bool:
    """Separate 5/30 s window for empty /draw and /tts replies (anti-flood, not the chat window)."""
    return _check_window(blank_command_rate_limits, user_id, RATE_LIMIT_MAX_REQUESTS, RATE_LIMIT_WINDOW_SEC)


def _check_and_register_settings_view_rate_limit(user_id: int | None) -> bool:
    """A wider window for settings navigation; mutations keep the 5/30 s one."""
    return _check_window(settings_view_rate_limits, user_id, SETTINGS_VIEW_MAX_REQUESTS, RATE_LIMIT_WINDOW_SEC)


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
    """Cap clarification buttons in memory by removing entries closest to expiry.

    pending_add accounts for the new token inserted immediately afterward;
    otherwise the maximum would be MAX+1.
    """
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
# getFile/path — reject a larger value before downloading.
TELEGRAM_DOWNLOAD_MAX_BYTES = _env_number("TELEGRAM_DOWNLOAD_MAX_BYTES", 20 * 1024 * 1024, cast=int, min_value=1024 * 1024)
# Automatic model router timings (see the "automatic model selection" below).
# No retries of the same model: any error immediately advances to the next in the route; the overall ROUTE_TOTAL_BUDGET_SEC keeps the chat lock from hanging for minutes.
ROUTE_MODEL_TIMEOUT_SEC = _env_number("ROUTE_MODEL_TIMEOUT_SEC", 22, min_value=1)
# The slice of ROUTE_TOTAL_BUDGET_SEC that stays free for the NEXT provider in the route.
# A provider that accepts the request and never answers used to consume the whole
# route budget, so the reserve provider was never tried and the person got
# "service overloaded" although the reserve was healthy.
ROUTE_RESERVE_FOR_NEXT_PROVIDER_SEC = _env_number("ROUTE_RESERVE_FOR_NEXT_PROVIDER_SEC", 15, min_value=0)
# Shared /draw budget of 120s: otherwise 5 models × 90s produced up to 7.5 minutes of a hanging "Generating" message.
DRAW_TOTAL_BUDGET_SEC = _env_number("DRAW_TOTAL_BUDGET_SEC", 120, min_value=1)
# RICH_MESSAGES_ENABLED — sending final answers via sendRichMessage /
# editMessageText+rich_message (Bot API 10.1+: tables, headings, math).
# Kill switch for rendering problems on old clients: 0 — revert
# to the ordinary HTML path without redeploying code (restart only). Streaming changes always
# use regular HTML (transient); rich formatting applies only to final texts.
RICH_MESSAGES_ENABLED = _env_switch("RICH_MESSAGES_ENABLED", True)
