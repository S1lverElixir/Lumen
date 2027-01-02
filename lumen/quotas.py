"""lumen.quotas.py — daily provider quotas, daily user limits, and /stats counters in one persistent GLOBAL_QUOTA store."""
from __future__ import annotations

import asyncio
import contextvars
import copy
import json
import logging
import math
import time
from dataclasses import dataclass
from typing import Any, TypedDict

from lumen.state_storage import _drop_surrogates_deep, _has_finite_json_numbers, _is_json_integer
from lumen import config as lumen_config
from lumen import limits as lumen_limits

log = logging.getLogger("bot")


# GLOBAL_QUOTA is shaped by the TypedDict QuotaEntry (annotation only; no runtime change).
class QuotaEntry(TypedDict):
    used: int
    exhausted_at: float | None
    cooldown_until: float | None

GLOBAL_QUOTA: dict[str, Any] = {
    "gemini": {},
    # Reset used/exhausted at LA midnight: otherwise they grow indefinitely and leave "limit exhausted" stuck.
    "quota_day": None,
    # Present from the start: _note_storage_write runs in worker threads, and the first
    # insertion would resize the dict while the event loop serializes it.
    # banned_users/ban_meta are preseeded for the same reason: read paths
    # (_is_banned/_ban_meta) must never insert a top-level key mid-serialization.
    "banned_users": {},
    "ban_meta": {},
    "last_storage_write_ts": 0.0,
}
# The only provider list with daily counters: a new provider must
# be here, otherwise its counter does not reset on a new day and is not loaded from a snapshot.
# "image" — images (Cloudflare/Pollinations); the dictionary key is the provider name.
_QUOTA_PROVIDERS = ("gemini", "groq", "munito", "image")
# The shared JSON guard defaults to 100k nodes; 20k daily user entries need about 120k.
_MAX_QUOTA_JSON_NODES = 200_000
# Ban annotations are owner-written and few; cap the bucket like consent maps
# so a hand-edited snapshot cannot smuggle an unbounded map past validation.
MAX_BAN_META_ENTRIES = 10_000
# Per-user daily counter fields. The last four are optional in stored entries
# (written only when used) so old snapshots and tests keep their exact shape.
_USER_DAILY_COUNTER_FIELDS = (
    "total", "gemini", "tts", "draw", "stt", "search", "tiktok", "tiktok_bytes",
)
_USER_DAILY_OPTIONAL_FIELDS = ("stt", "search", "tiktok", "tiktok_bytes")
TIKTOK_USAGE_KEY = "tiktok_usage"


def _is_finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        # JSON integers are unbounded in Python but not in jq's double representation.
        return False


def _validate_global_quota(raw: Any) -> bool:
    """Reject structurally unusable quota snapshots before they become a backup."""
    if not isinstance(raw, dict) or not _has_finite_json_numbers(raw, max_nodes=_MAX_QUOTA_JSON_NODES):
        return False
    for provider in _QUOTA_PROVIDERS:
        bucket = raw.get(provider, {})
        if not isinstance(bucket, dict):
            return False
        for entry in bucket.values():
            if not isinstance(entry, dict):
                return False
            if "used" in entry and (not _is_json_integer(entry["used"]) or entry["used"] < 0):
                return False
            for field in ("exhausted_at", "cooldown_until"):
                if field in entry and entry[field] is not None and not _is_finite_number(entry[field]):
                    return False
            if "neurons" in entry and (not _is_finite_number(entry["neurons"]) or entry["neurons"] < 0):
                return False
    daily = raw.get(USER_DAILY_KEY, {})
    if not isinstance(daily, dict) or len(daily) > MAX_USER_DAILY_KEYS:
        return False
    for entry in daily.values():
        if not isinstance(entry, dict):
            return False
        for field in (*_USER_DAILY_COUNTER_FIELDS, "bonus"):
            if field in entry and (not _is_json_integer(entry[field]) or entry[field] < 0):
                return False
    stats = raw.get(STATS_KEY, {})
    if not isinstance(stats, dict):
        return False
    if any(not _is_json_integer(value) or value < 0
           for value in stats.values()):
        return False
    usage = raw.get(SEARCH_USAGE_KEY, {})
    if not isinstance(usage, dict):
        return False
    if usage:
        if not isinstance(usage.get("month"), str):
            return False
        if not _is_json_integer(usage.get("calls")) or usage.get("calls") < 0:
            return False
    tiktok_usage = raw.get(TIKTOK_USAGE_KEY, {})
    if not isinstance(tiktok_usage, dict):
        return False
    if tiktok_usage:
        if not isinstance(tiktok_usage.get("day"), str):
            return False
        if not _is_json_integer(tiktok_usage.get("bytes")) or tiktok_usage.get("bytes") < 0:
            return False
    import lumen.chat_state as lcs
    banned = raw.get(lcs.BANNED_KEY, {})
    if not isinstance(banned, dict):
        return False
    if any(not _is_finite_number(value) or value < 0 for value in banned.values()):
        return False
    ban_meta = raw.get(lcs.BAN_META_KEY, {})
    if not isinstance(ban_meta, dict) or len(ban_meta) > MAX_BAN_META_ENTRIES:
        return False
    for meta_entry in ban_meta.values():
        if not isinstance(meta_entry, dict):
            return False
        if set(meta_entry) - {"reason", "username", "name"}:
            return False
        for field in ("reason", "username", "name"):
            if field in meta_entry and not isinstance(meta_entry[field], str):
                return False
        # Writers cap reasons at lcs.BAN_REASON_MAX_LEN and snapshots at 64;
        # validation allows generous headroom but not unbounded strings.
        if isinstance(meta_entry.get("reason"), str) and len(meta_entry["reason"]) > 4096:
            return False
        for field in ("username", "name"):
            if isinstance(meta_entry.get(field), str) and len(meta_entry[field]) > 256:
                return False
    # Per-chat trace consent lives here, not in the evictable chat snapshot: it must survive
    # pruning, a failed snapshot read and a restart before the periodic flush.
    for consent_key in (lcs.TRACE_OPTOUT_KEY, lcs.TRACE_CLEAN_AFTER_KEY):
        bucket = raw.get(consent_key, {})
        if not isinstance(bucket, dict) or len(bucket) > lcs.MAX_TRACE_CONSENT_ENTRIES:
            return False
        for chat_id, stamp in bucket.items():
            try:
                canonical = str(int(chat_id))
            except (TypeError, ValueError):
                return False
            if not isinstance(chat_id, str) or canonical != chat_id:
                return False
            if not _is_finite_number(stamp) or stamp < 0:
                return False
    if "quota_day" in raw and raw["quota_day"] is not None and not isinstance(raw["quota_day"], str):
        return False
    if "last_storage_write_ts" in raw and not _is_finite_number(raw["last_storage_write_ts"]):
        return False
    return True


# Recalculate the date no more than once per minute: calling ZoneInfo every time is expensive.
_QUOTA_CHECK_THROTTLE_SEC = 60.0
# Monotonic moment of the next quota day change: until then the throttle applies, after it - is disabled.
_quota_rollover_due_mono: float = 0.0


_last_gemini_exhausted_alert_monotonic: float = -1e9


async def _maybe_alert_gemini_exhausted() -> None:
    from lumen import chat_state as lumen_chat_state
    import bot
    global _last_gemini_exhausted_alert_monotonic
    now = time.monotonic()
    if now - _last_gemini_exhausted_alert_monotonic < bot.GEMINI_EXHAUSTED_ALERT_COOLDOWN_SEC:
        return
    _last_gemini_exhausted_alert_monotonic = now
    await lumen_chat_state._notify_owner(lumen_chat_state._t(lumen_config.OWNER_ID, "owner_quota_notice"))

# -1e9, not 0: on a fresh runner monotonic() < 60, and the first daily reset
# was skipped, and yesterday's used/exhausted survived until the next minute.
_last_quota_check_monotonic: float = -1e9


def _reset_quota_if_new_day(*, force: bool = False) -> None:
    """Resets used/exhausted_at for ALL models of ALL providers in _QUOTA_PROVIDERS if a new calendar day has begun since the last reset (America/Los_Angeles). Called both lazily (see _quota_entry — on every quota access) and explicitly once an hour from the background loop in _webhook_startup, so the reset does not depend on whether a new message arrives just after midnight."""
    from lumen import state_storage as lumen_state_storage
    from lumen import chat_state as lumen_chat_state
    global _last_quota_check_monotonic, _quota_rollover_due_mono
    now_mono = time.monotonic()
    # The throttle applies only until the next midnight in the quota zone: otherwise in the first minute after
    # the day change peek returns yesterday's counters, and a user whose limit has already reset
    # gets a refusal with a zero reset time.
    if (
        not force
        and _last_quota_check_monotonic
        and now_mono - _last_quota_check_monotonic < _QUOTA_CHECK_THROTTLE_SEC
        and now_mono < _quota_rollover_due_mono
    ):
        return
    _last_quota_check_monotonic = now_mono
    today = lumen_state_storage._current_quota_day()
    try:
        _quota_rollover_due_mono = now_mono + max(0.0, float(lumen_state_storage._quota_day_reset_in_sec()))
    except Exception:
        _quota_rollover_due_mono = now_mono + _QUOTA_CHECK_THROTTLE_SEC
    if GLOBAL_QUOTA.get("quota_day") == today:
        return
    had_previous = GLOBAL_QUOTA.get("quota_day") is not None
    for provider in _QUOTA_PROVIDERS:
        for entry in GLOBAL_QUOTA.get(provider, {}).values():
            if isinstance(entry, dict):
                entry["used"] = 0
                entry["exhausted_at"] = None
                entry["cooldown_until"] = None
                # Neuron is a daily weight, not a lifetime counter; keeping it blocks /draw after rollover.
                if "neurons" in entry:
                    entry["neurons"] = 0.0
    # Per-user counters use the same day: zeros for everyone, bonus survives
    # (reserved for paid extension). Without bonus, records are not needed until the first
    # tomorrow's message — otherwise the dictionary would grow forever.
    bucket = GLOBAL_QUOTA.get(USER_DAILY_KEY)
    if isinstance(bucket, dict):
        kept = {}
        for uid, entry in bucket.items():
            if not isinstance(entry, dict):
                continue
            try:
                bonus = int(entry.get("bonus") or 0)
            except (TypeError, ValueError, OverflowError):
                # Garbage in bonus does not crash the daily reset; count it as zero.
                bonus = 0
            if bonus > 0:
                for field in _USER_DAILY_COUNTER_FIELDS:
                    if field in ("total", "gemini", "tts", "draw") or field in entry:
                        entry[field] = 0
                kept[uid] = entry
        GLOBAL_QUOTA[USER_DAILY_KEY] = kept
    # Daily /stats counters follow the same day: reset to zero along with everything else.
    stats = GLOBAL_QUOTA.get(STATS_KEY)
    if isinstance(stats, dict):
        for field in _STATS_FIELDS:
            stats[field] = 0
    else:
        GLOBAL_QUOTA[STATS_KEY] = {field: 0 for field in _STATS_FIELDS}
    tiktok_usage = GLOBAL_QUOTA.get(TIKTOK_USAGE_KEY)
    if isinstance(tiktok_usage, dict):
        tiktok_usage["day"] = today
        tiktok_usage["bytes"] = 0
    GLOBAL_QUOTA["quota_day"] = today
    if had_previous:
        log.info('[quota] New day started (%s) — used/exhausted_at counters reset for all models.', today)
    lumen_chat_state.mark_quota_dirty()

def _read_global_quota() -> dict[str, Any] | None:
    """Read and validate a quota snapshot without touching live state."""
    from lumen import chat_state as lumen_chat_state
    import lumen.chat_state as lcs
    raw = lumen_chat_state._storage_read_text("lumen:global_quota", lcs.GLOBAL_QUOTA_FILE)
    if raw is None:
        return None
    if not raw:
        raise ValueError("empty quota snapshot")
    loaded = json.loads(raw)
    if not _validate_global_quota(loaded):
        raise ValueError("malformed quota snapshot")
    return loaded


def _apply_loaded_quota(loaded: dict[str, Any]) -> None:
    """Replace live quota buckets with a validated snapshot on the caller's thread."""
    import lumen.chat_state as lcs
    # A lone surrogate in any stored string would make the next strict UTF-8 flush fail
    # forever; it carries no data, so remove it at the restore boundary.
    loaded = _drop_surrogates_deep(loaded)
    for provider in _QUOTA_PROVIDERS:
        if provider in loaded:
            if isinstance(loaded[provider], dict):
                clean_provider: dict[str, Any] = {}
                for model_id, entry in loaded[provider].items():
                    sanitized = _sanitize_loaded_entry(entry)
                    if sanitized is not None:
                        clean_provider[model_id] = sanitized
                GLOBAL_QUOTA[provider] = clean_provider
            else:
                log.warning("[quota] Skip provider %s: expected dict, got %s", provider, type(loaded[provider]).__name__)
    raw_bucket = loaded.get(USER_DAILY_KEY)
    if isinstance(raw_bucket, dict):
        clean: dict[str, Any] = {}
        for uid, entry in raw_bucket.items():
            if not isinstance(entry, dict):
                continue
            try:
                clean_entry = {
                    "total": max(0, int(entry.get("total") or 0)),
                    "gemini": max(0, int(entry.get("gemini") or 0)),
                    "tts": max(0, int(entry.get("tts") or 0)),
                    "draw": max(0, int(entry.get("draw") or 0)),
                    "bonus": max(0, int(entry.get("bonus") or 0)),
                }
                for field in _USER_DAILY_OPTIONAL_FIELDS:
                    if field in entry:
                        clean_entry[field] = max(0, int(entry.get(field) or 0))
                clean[str(uid)] = clean_entry
            except (TypeError, ValueError, OverflowError):
                continue
        GLOBAL_QUOTA[USER_DAILY_KEY] = clean
    if "quota_day" in loaded:
        GLOBAL_QUOTA["quota_day"] = loaded["quota_day"]
    raw_stats = loaded.get(STATS_KEY)
    if isinstance(raw_stats, dict):
        clean_stats: dict[str, Any] = {}
        for field in _STATS_FIELDS:
            try:
                clean_stats[field] = max(0, int(raw_stats.get(field) or 0))
            except (TypeError, ValueError, OverflowError):
                clean_stats[field] = 0
        GLOBAL_QUOTA[STATS_KEY] = clean_stats
    raw_usage = loaded.get(SEARCH_USAGE_KEY)
    if isinstance(raw_usage, dict):
        try:
            GLOBAL_QUOTA[SEARCH_USAGE_KEY] = {
                "month": str(raw_usage.get("month") or ""),
                "calls": max(0, int(raw_usage.get("calls") or 0)),
            }
        except (TypeError, ValueError, OverflowError):
            GLOBAL_QUOTA[SEARCH_USAGE_KEY] = {"month": "", "calls": 0}
    else:
        GLOBAL_QUOTA[SEARCH_USAGE_KEY] = {"month": "", "calls": 0}
    raw_tiktok_usage = loaded.get(TIKTOK_USAGE_KEY)
    if isinstance(raw_tiktok_usage, dict):
        try:
            GLOBAL_QUOTA[TIKTOK_USAGE_KEY] = {
                "day": str(raw_tiktok_usage.get("day") or ""),
                "bytes": max(0, int(raw_tiktok_usage.get("bytes") or 0)),
            }
        except (TypeError, ValueError, OverflowError):
            GLOBAL_QUOTA.pop(TIKTOK_USAGE_KEY, None)
    else:
        GLOBAL_QUOTA.pop(TIKTOK_USAGE_KEY, None)
    raw_banned = loaded.get(lcs.BANNED_KEY)
    # Annotations are cleaned against the bans of THIS snapshot, not against
    # the old live map: a snapshot without banned_users is an empty ban list
    # even though the later missing-bucket branch clears it only further down.
    banned_keys: set[str] = set()
    if isinstance(raw_banned, dict):
        clean_banned: dict[str, Any] = {}
        for uid, ts in raw_banned.items():
            try:
                clean_banned[str(int(uid))] = max(0, int(ts or 0))
            except (TypeError, ValueError, OverflowError):
                continue
        GLOBAL_QUOTA[lcs.BANNED_KEY] = clean_banned
        banned_keys = set(clean_banned)
    raw_ban_meta = loaded.get(lcs.BAN_META_KEY)
    if isinstance(raw_ban_meta, dict):
        # Annotations without a ban are orphans from a truncated or edited
        # snapshot: keep only the ones whose ban survived sanitizing above.
        clean_meta: dict[str, Any] = {}
        for uid, entry in raw_ban_meta.items():
            if not isinstance(entry, dict):
                continue
            try:
                key = str(int(uid))
            except (TypeError, ValueError, OverflowError):
                continue
            if key not in banned_keys:
                continue
            clean_entry: dict[str, str] = {}
            reason = lcs._clean_ban_reason(entry.get("reason"))
            if reason:
                clean_entry["reason"] = reason
            for field in ("username", "name"):
                value = lcs._clean_ban_snapshot(entry.get(field))
                if value:
                    clean_entry[field] = value.lstrip("@") if field == "username" else value
            if clean_entry:
                clean_meta[key] = clean_entry
        GLOBAL_QUOTA[lcs.BAN_META_KEY] = clean_meta
    for consent_key in (lcs.TRACE_OPTOUT_KEY, lcs.TRACE_CLEAN_AFTER_KEY):
        raw_consent = loaded.get(consent_key)
        clean_consent: dict[str, float] = {}
        if isinstance(raw_consent, dict):
            for chat_id, stamp in raw_consent.items():
                try:
                    clean_consent[str(int(chat_id))] = max(0.0, float(stamp))
                except (TypeError, ValueError, OverflowError):
                    continue
        GLOBAL_QUOTA[consent_key] = clean_consent
    # Unknown consent is a persisted fact, not a transient flag: a restart must not
    # silently fall back to the default "trace on".
    GLOBAL_QUOTA[CONSENT_UNKNOWN_KEY] = bool(loaded.get(CONSENT_UNKNOWN_KEY))
    raw_ts = loaded.get("last_storage_write_ts")
    try:
        ts_value = float(raw_ts)
    except (TypeError, ValueError, OverflowError):
        ts_value = 0.0
    if not isinstance(raw_ts, bool) and math.isfinite(ts_value) and ts_value > 0:
        GLOBAL_QUOTA["last_storage_write_ts"] = ts_value
    # Missing remote buckets are authoritative; recovery merges the live copy afterward.
    if lcs.BANNED_KEY not in loaded:
        GLOBAL_QUOTA[lcs.BANNED_KEY] = {}
    if lcs.BAN_META_KEY not in loaded:
        # Pruned like consent: annotations without bans are orphans left by a
        # truncated or edited snapshot and must not outlive it.
        GLOBAL_QUOTA[lcs.BAN_META_KEY] = {}
    for provider in _QUOTA_PROVIDERS:
        if provider not in loaded:
            GLOBAL_QUOTA[provider] = {}
    if USER_DAILY_KEY not in loaded:
        GLOBAL_QUOTA[USER_DAILY_KEY] = {}
    if STATS_KEY not in loaded:
        GLOBAL_QUOTA[STATS_KEY] = {field: 0 for field in _STATS_FIELDS}


_quota_snapshot_missing = False


def load_global_quota() -> bool:
    """Load a remote quota object and report whether it replaced live state."""
    global _quota_snapshot_missing
    import lumen.chat_state as lcs
    try:
        loaded = _read_global_quota()
        if loaded is None:
            # A fresh install has no snapshot; a live bot with chats and no snapshot has
            # unknown consent. The caller decides by looking at the restored chat state.
            _quota_snapshot_missing = True
            return False
        _quota_snapshot_missing = False
        _apply_loaded_quota(loaded)
        lcs._quota_load_failed = False
        _reset_quota_if_new_day(force=True)
    except Exception as exc:
        _quota_snapshot_missing = False
        lcs._quota_load_failed = True
        log.warning("[quota] Failed to load global quota: %s", exc)
        # A malformed snapshot must not mutate live state; transport failures
        # retain the normal lazy daily rollover behavior.
        if not isinstance(exc, ValueError):
            _reset_quota_if_new_day()
    return not lcs._quota_load_failed

_quota_retry_last_ts = 0.0
_QUOTA_RETRY_SEC = 60.0
_quota_recovery_read_only = contextvars.ContextVar("quota_recovery_read_only", default=False)


def _sanitize_loaded_entry(entry: Any) -> dict[str, Any] | None:
    """Quota with Infinity/unknown: count the message as used so
    nonempty counters do not trigger quota writes from a second worker."""
    if not isinstance(entry, dict):
        return None
    clean = dict(entry)
    for field in ("used", "neurons"):
        if field not in clean:
            continue
        try:
            value = float(clean.get(field) or 0)
        except (TypeError, ValueError, OverflowError):
            value = 0.0
        if not math.isfinite(value) or value < 0:
            value = 0.0
        clean[field] = int(value) if field == "used" else value
    for field in ("exhausted_at", "cooldown_until"):
        if field not in clean:
            continue
        try:
            value = float(clean.get(field) or 0)
        except (TypeError, ValueError, OverflowError):
            value = 0.0
        clean[field] = value if math.isfinite(value) and value > 0 else None
    return clean


def _merge_consent_maps(local: dict[str, Any]) -> None:
    """Consent is not day-scoped: recovery must keep local opt-outs and the stricter cutoff."""
    import lumen.chat_state as lcs
    for consent_key in (lcs.TRACE_OPTOUT_KEY, lcs.TRACE_CLEAN_AFTER_KEY):
        remote = GLOBAL_QUOTA.get(consent_key)
        local_map = local.get(consent_key)
        if not isinstance(remote, dict):
            if not isinstance(local_map, dict) or not local_map:
                continue
            remote = {}
            GLOBAL_QUOTA[consent_key] = remote
        if not isinstance(local_map, dict):
            continue
        for chat_id, stamp in local_map.items():
            if consent_key == lcs.TRACE_CLEAN_AFTER_KEY:
                try:
                    remote[chat_id] = max(
                        float(remote.get(chat_id) or 0.0), float(stamp)
                    )
                except (TypeError, ValueError, OverflowError):
                    continue
            else:
                # An opt-out always wins; a missing local entry does not re-enable anything.
                # The newest opt-out has to win too: setdefault kept an older remote stamp,
                # and the clean-after pass below then lifted the newer local opt-out.
                try:
                    remote_ts = float(remote.get(chat_id) or 0.0)
                    local_ts = float(stamp)
                except (TypeError, ValueError, OverflowError):
                    remote.setdefault(chat_id, stamp)
                else:
                    if local_ts > remote_ts:
                        remote[chat_id] = stamp
        lcs._trim_consent_map(remote)
    optout = GLOBAL_QUOTA.get(lcs.TRACE_OPTOUT_KEY)
    clean_after = GLOBAL_QUOTA.get(lcs.TRACE_CLEAN_AFTER_KEY)
    if isinstance(optout, dict) and isinstance(clean_after, dict) and optout:
        now = time.time()
        for chat_id, stamp in list(optout.items()):
            try:
                optout_ts = float(stamp)
                clean_ts = float(clean_after.get(chat_id) or 0.0)
            except (TypeError, ValueError, OverflowError):
                continue
            # A later explicit "on" supersedes an older opt-out, exactly as /settings did.
            # A future clean stamp is not trusted: a fast clock must not lift an opt-out.
            if clean_ts > optout_ts and clean_ts <= now + lcs._CONSENT_CLOCK_SKEW_SEC:
                optout.pop(chat_id, None)


def _merge_recovered_quota(local: dict[str, Any]) -> bool:
    """Merge outage mutations without exceeding the daily user capacity.

    The merge is additive and therefore not idempotent:
    a repeated call on the same day will double local progress. Double merging is prevented not by raising
    the flag (recovery paths also set it: _merge_recovered_quota, _apply_recovered_quota,
    recover_global_quota_async), but by the fact that when the flag is up save_global_quota does not write, and
    re-entry into recovery is cut off until the flag is reset and by _quota_recovery_due.
    The retry point must be one per flag episode: the code adds
    ABSOLUTE local counters (395-401), not the delta from the deepcopy taken
    before applying the remote snapshot, so a second merge on the same
    day will double progress.
    """
    import lumen.chat_state as lcs
    # Consent and bans are not tied to days: merge them before the quota-day early return,
    # or an opt-out made during an outage disappears on recovery.
    _merge_consent_maps(local)
    for uid, ts in (local.get(lcs.BANNED_KEY) or {}).items():
        if uid not in (GLOBAL_QUOTA.get(lcs.BANNED_KEY) or {}):
            GLOBAL_QUOTA.setdefault(lcs.BANNED_KEY, {})[uid] = ts
    # Ban annotations follow their ban across an outage exactly like the
    # timestamps: remote wins per user, local-only annotations are restored.
    # The merged map still has to pass the snapshot cap: an over-cap snapshot
    # would reject the whole file on the next startup, so overflow loses the
    # new local annotations (bans themselves still merge).
    remote_meta = GLOBAL_QUOTA.get(lcs.BAN_META_KEY)
    meta_room = MAX_BAN_META_ENTRIES - (len(remote_meta) if isinstance(remote_meta, dict) else 0)
    for uid, meta in (local.get(lcs.BAN_META_KEY) or {}).items():
        if uid not in (GLOBAL_QUOTA.get(lcs.BAN_META_KEY) or {}):
            if meta_room <= 0:
                log.warning("[quota] Ban annotations exceed capacity after recovery; local annotations dropped")
                break
            GLOBAL_QUOTA.setdefault(lcs.BAN_META_KEY, {})[uid] = meta
            meta_room -= 1
    # Monthly search usage is not tied to the quota day: merge it before the
    # day-scoped early return, otherwise outage usage across midnight is dropped.
    remote_usage = GLOBAL_QUOTA.setdefault(SEARCH_USAGE_KEY, {"month": "", "calls": 0})
    local_usage = local.get(SEARCH_USAGE_KEY)
    if isinstance(local_usage, dict):
        try:
            local_month = str(local_usage.get("month") or "")
            local_calls = max(0, int(local_usage.get("calls") or 0))
            remote_month = str(remote_usage.get("month") or "")
            if local_month > remote_month:
                remote_usage["month"], remote_usage["calls"] = local_month, local_calls
            elif local_month == remote_month:
                # Both sides count different periods of this month: the local snapshot
                # only holds usage accumulated during the outage, so sum them.
                remote_usage["calls"] = max(int(remote_usage.get("calls") or 0), 0) + local_calls
        except (TypeError, ValueError, OverflowError):
            pass
    local_tiktok = local.get(TIKTOK_USAGE_KEY)
    if isinstance(local_tiktok, dict):
        try:
            local_day = str(local_tiktok.get("day") or "")
            local_bytes = max(0, int(local_tiktok.get("bytes") or 0))
            remote_tiktok = GLOBAL_QUOTA.get(TIKTOK_USAGE_KEY)
            if not isinstance(remote_tiktok, dict):
                remote_tiktok = {"day": local_day, "bytes": local_bytes}
                GLOBAL_QUOTA[TIKTOK_USAGE_KEY] = remote_tiktok
            else:
                remote_day = str(remote_tiktok.get("day") or "")
                remote_bytes = max(0, int(remote_tiktok.get("bytes") or 0))
                if local_day > remote_day:
                    remote_tiktok["day"], remote_tiktok["bytes"] = local_day, local_bytes
                elif local_day == remote_day:
                    remote_tiktok["bytes"] = remote_bytes + local_bytes
        except (TypeError, ValueError, OverflowError):
            pass
    if local.get("quota_day") != GLOBAL_QUOTA.get("quota_day"):
        return True
    remote_daily = GLOBAL_QUOTA.setdefault(USER_DAILY_KEY, {})
    local_daily = local.get(USER_DAILY_KEY)
    if not isinstance(local_daily, dict):
        local_daily = {}

    def _restore_local() -> None:
        remote_bans = GLOBAL_QUOTA.get(lcs.BANNED_KEY)
        remote_meta = GLOBAL_QUOTA.get(lcs.BAN_META_KEY)
        remote_consent = {
            key: dict(GLOBAL_QUOTA[key])
            for key in (lcs.TRACE_OPTOUT_KEY, lcs.TRACE_CLEAN_AFTER_KEY)
            if isinstance(GLOBAL_QUOTA.get(key), dict)
        }
        GLOBAL_QUOTA.clear()
        GLOBAL_QUOTA.update(local)
        if isinstance(remote_bans, dict):
            banned = GLOBAL_QUOTA.get(lcs.BANNED_KEY)
            if not isinstance(banned, dict):
                banned = {}
                GLOBAL_QUOTA[lcs.BANNED_KEY] = banned
            for uid, ts in remote_bans.items():
                banned.setdefault(uid, ts)
        if isinstance(remote_meta, dict) and remote_meta:
            meta_map = GLOBAL_QUOTA.get(lcs.BAN_META_KEY)
            if not isinstance(meta_map, dict):
                meta_map = {}
                GLOBAL_QUOTA[lcs.BAN_META_KEY] = meta_map
            room = MAX_BAN_META_ENTRIES - len(meta_map)
            for uid, meta in remote_meta.items():
                if uid in meta_map:
                    continue
                if room <= 0:
                    break
                meta_map[uid] = meta
                room -= 1
        if remote_consent:
            _merge_consent_maps(remote_consent)

    protected = {
        uid for bucket in (remote_daily, local_daily)
        for uid, entry in bucket.items()
        if not _user_daily_entry_is_idle(entry)
    }
    if len(protected) > MAX_USER_DAILY_KEYS:
        # Dropping any of these entries would restore a spent daily allowance.
        _restore_local()
        lcs._quota_load_failed = True
        log.warning("[quota] Recovery exceeds daily user capacity; keeping local state")
        return False

    # Reserve all required slots in one pass. Scanning victims for every local
    # user turns a full 20k recovery into quadratic event-loop blocking.
    local_only_used = {
        uid for uid, entry in local_daily.items()
        if uid not in remote_daily and not _user_daily_entry_is_idle(entry)
    }
    drop = max(0, len(remote_daily) + len(local_only_used) - MAX_USER_DAILY_KEYS)
    if drop:
        victims = [
            old for old, value in remote_daily.items()
            if _user_daily_entry_is_idle(value)
        ]
        for old in victims[:drop]:
            remote_daily.pop(old, None)

    for uid, entry in local_daily.items():
        if not isinstance(entry, dict):
            continue
        cur = remote_daily.get(uid)
        if not isinstance(cur, dict):
            if len(remote_daily) >= MAX_USER_DAILY_KEYS:
                if _user_daily_entry_is_idle(entry):
                    continue
                _restore_local()
                lcs._quota_load_failed = True
                log.warning("[quota] Recovery cannot place a used daily entry")
                return False
            remote_daily[uid] = dict(entry)
            continue
        for field in _USER_DAILY_COUNTER_FIELDS:
            if field in _USER_DAILY_OPTIONAL_FIELDS and field not in cur and field not in entry:
                continue
            try:
                # Sum, not max: while storage writes are disabled during a failure,
                # and local counters — this is usage that is not in the snapshot.
                cur[field] = int(cur.get(field) or 0) + int(entry.get(field) or 0)
            except (TypeError, ValueError, OverflowError):
                continue
        # bonus is a daily allocation, not usage: adding it to the remote
        # would mean issuing the limit twice.
        try:
            cur["bonus"] = max(int(cur.get("bonus") or 0), int(entry.get("bonus") or 0))
        except (TypeError, ValueError, OverflowError):
            pass
    remote_stats = GLOBAL_QUOTA.setdefault(STATS_KEY, {field: 0 for field in _STATS_FIELDS})
    local_stats = local.get(STATS_KEY) or {}
    for field in _STATS_FIELDS:
        try:
            remote_stats[field] = int(remote_stats.get(field) or 0) + int(local_stats.get(field) or 0)
        except (TypeError, ValueError, OverflowError):
            continue
    for provider in _QUOTA_PROVIDERS:
        local_models = local.get(provider) or {}
        if not isinstance(local_models, dict):
            continue
        remote_models = GLOBAL_QUOTA.setdefault(provider, {})
        for model, entry in local_models.items():
            if not isinstance(entry, dict):
                continue
            cur = remote_models.get(model)
            if not isinstance(cur, dict):
                remote_models[model] = dict(entry)
                continue
            remote_before = dict(cur)
            for field in ("used", "neurons"):
                if field not in entry and field not in cur:
                    continue
                try:
                    if field == "used":
                        cur[field] = int(remote_before.get(field) or 0) + int(entry.get(field) or 0)
                    else:
                        def _weight(source: dict[str, Any], used: int) -> float:
                            if "neurons" not in source:
                                return used * IMAGE_UNIT_NEURONS
                            weight = float(source.get("neurons") or 0.0)
                            if not math.isfinite(weight) or weight < 0:
                                return used * IMAGE_UNIT_NEURONS
                            return weight
                        cur[field] = (
                            _weight(remote_before, int(remote_before.get("used") or 0))
                            + _weight(entry, int(entry.get("used") or 0))
                        )
                except (TypeError, ValueError, OverflowError):
                    continue
            for field in ("exhausted_at", "cooldown_until"):
                try:
                    merged = max(float(cur.get(field) or 0.0), float(entry.get(field) or 0.0))
                except (TypeError, ValueError, OverflowError):
                    continue
                cur[field] = merged if math.isfinite(merged) and merged > 0 else None
    return True


def _quota_recovery_due() -> bool:
    global _quota_retry_last_ts
    now = time.monotonic()
    if _quota_retry_last_ts and now - _quota_retry_last_ts < _QUOTA_RETRY_SEC:
        return False
    _quota_retry_last_ts = now
    return True


def _apply_recovered_quota(loaded: dict[str, Any]) -> bool:
    """Merge a recovered snapshot with mutations made while its read was pending."""
    import lumen.chat_state as lcs
    local = copy.deepcopy(GLOBAL_QUOTA)
    if not _validate_global_quota(loaded):
        lcs._quota_load_failed = True
        return False
    _apply_loaded_quota(loaded)
    _reset_quota_if_new_day(force=True)
    if not _merge_recovered_quota(local):
        return False
    # Runs on the event loop: apply consent copies without blocking on storage I/O;
    # the journal is cleared by _finalize_consent_journal_after_save once the snapshot lands.
    lcs._drain_consent_migrations(persist=False)
    lcs._quota_load_failed = False
    try:
        from lumen import search as lumen_search
        lumen_search._sync_search_month_usage_from_quota()
    except Exception:
        pass
    return True


async def recover_global_quota_async() -> bool:
    """Offload only quota I/O and parsing, then apply and merge on the event loop."""
    from lumen import chat_state as lumen_chat_state
    import lumen.chat_state as lcs
    if not lcs._quota_load_failed:
        return True
    if not _quota_recovery_due():
        return False
    token = _quota_recovery_read_only.set(True)
    try:
        result = await asyncio.to_thread(lumen_chat_state.recover_global_quota)
    except Exception as exc:
        result = exc
    finally:
        _quota_recovery_read_only.reset(token)
    if isinstance(result, Exception):
        lcs._quota_load_failed = True
        log.warning("[quota] Retry failed: %s", result)
        _reset_quota_if_new_day()
        return False
    if result is False:
        return False
    if result is None:
        _reset_quota_if_new_day()
        if lcs._quota_load_failed:
            # The key is provably absent (None, not an exception). Whether that leaves
            # consent unknown depends on chat state, not on how the startup read failed:
            # gating on the startup flag left the block in place forever when a transport
            # error was followed by a missing key.
            lcs._quota_load_failed = False
            if lumen_chat_state._chat_state_present():
                # Chats may hold opt-outs we cannot see. Keep the trace off with an
                # explicit marker, persist it, but let the bot serve and write a fresh
                # snapshot again.
                GLOBAL_QUOTA[CONSENT_UNKNOWN_KEY] = True
                lumen_chat_state.mark_quota_dirty()
                log.warning(
                    '[quota] Quota snapshot is absent: serving again with trace consent kept off '
                    '(%s) until a snapshot is restored.', CONSENT_UNKNOWN_KEY,
                )
            # Without chats there is nothing to lose and nothing to persist: writing a fresh
            # snapshot here would present an empty consent map as authoritative, and chats
            # restored later without the quota key would not fail closed. The key stays
            # absent, so a restore before the first real quota write still fails closed.
            return True
        return not lcs._quota_load_failed
    if not isinstance(result, dict):
        lcs._quota_load_failed = True
        log.warning("[quota] Retry returned an invalid quota snapshot.")
        return False
    return _apply_recovered_quota(result)


def recover_global_quota() -> Any:
    """Recover synchronously, or only read when called by the async recovery worker."""
    import lumen.chat_state as lcs
    if _quota_recovery_read_only.get():
        try:
            return _read_global_quota()
        except Exception as exc:
            return exc
    if not lcs._quota_load_failed:
        return True
    if not _quota_recovery_due():
        return False
    local = copy.deepcopy(GLOBAL_QUOTA)
    try:
        loaded_snapshot = load_global_quota()
    except Exception as exc:
        log.warning("[quota] Retry failed: %s", exc)
        loaded_snapshot = False
    if loaded_snapshot and not lcs._quota_load_failed:
        _merge_recovered_quota(local)
        lcs._drain_consent_migrations()
        try:
            from lumen import search as lumen_search
            lumen_search._sync_search_month_usage_from_quota()
        except Exception:
            pass
    return not lcs._quota_load_failed


def save_global_quota() -> bool:
    """True only when the snapshot reached storage; callers that need durability must check it."""
    from lumen import chat_state as lumen_chat_state
    import lumen.chat_state as lcs
    if lcs._quota_load_failed:
        # A worker cannot safely merge live counters; the event-loop flush owns recovery.
        log.warning('[quota] Skip quota save: startup load failed, keeping remote data intact.')
        return False
    try:
        with lcs._quota_write_lock:
            # Invalidate any periodic payload already queued in to_thread.
            started_generation = lcs._bump_quota_generation()
            payload = json.dumps(GLOBAL_QUOTA, ensure_ascii=False, allow_nan=False)
            lumen_chat_state._storage_write_text("lumen:global_quota", lcs.GLOBAL_QUOTA_FILE, payload)
            lcs._note_storage_write()
            with lcs._quota_meta_lock:
                if lcs._quota_generation == started_generation:
                    lcs._quota_dirty = False
        return True
    except Exception as exc:
        log.warning("[quota] Failed to save global quota: %s", exc)
        return False


def _quota_entry(provider: str, model_id: str) -> QuotaEntry:
    _reset_quota_if_new_day()
    sub = GLOBAL_QUOTA.setdefault(provider, {})
    return sub.setdefault(model_id, {"used": 0, "exhausted_at": None, "cooldown_until": None})

# How long the model remains silent after a ONE-MINUTE 429 (requests-per-minute limit), before its
# try again. Previously a one-minute spike set the mark until midnight, and the model dropped out
# from the route for the rest of the day: there was no way to clear the mark,
# because a known-dead model is never called, while a successful answer clears the marker.
# 10 minutes with ample margin survive Munito's 30-second window (200 requests).
QUOTA_RATE_LIMIT_COOLDOWN_SEC = 600.0

def _mark_quota_exhausted(provider: str, model_id: str) -> None:
    """Daily exhausted marker: used only grows on successes; without it, a 429 looked like 0."""
    from lumen import chat_state as lumen_chat_state
    e = _quota_entry(provider, model_id)
    e["exhausted_at"] = time.time()
    e["cooldown_until"] = None
    lumen_chat_state.mark_quota_dirty()

def _mark_rate_limited(provider: str, model_id: str) -> None:
    """Per-minute request limit: a short pause instead of a daily mark. The model returns
    to the route automatically after QUOTA_RATE_LIMIT_COOLDOWN_SEC — no need to
    wait a day."""
    from lumen import chat_state as lumen_chat_state
    e = _quota_entry(provider, model_id)
    e["cooldown_until"] = time.time() + QUOTA_RATE_LIMIT_COOLDOWN_SEC
    lumen_chat_state.mark_quota_dirty()

def _record_quota_usage(provider: str, model_id: str, *, service: bool = False) -> None:
    """Service calls (history summaries, transcription — service=True) are not written to the quota: otherwise /stats lies, and exhausted triggers fire for things other than answers to people."""
    from lumen import chat_state as lumen_chat_state
    if service:
        log.debug("[quota] Service call %s/%s not counted.", provider, model_id)
        return
    e = _quota_entry(provider, model_id)
    # int(float("inf")) raises OverflowError, and usage accounting crashed on
    # a successful reply. We read as in _daily_field: a corrupted counter is zeroed, the bot replies.
    try:
        used = int(e.get("used") or 0)
    except (TypeError, ValueError, OverflowError):
        used = 0
    e["used"] = used + 1
    e["exhausted_at"] = None
    e["cooldown_until"] = None
    lumen_chat_state.mark_quota_dirty()

# Daily budget and image-provider pause
# The same QuotaEntry as for text models: used on success, exhausted_at until tomorrow,
# cooldown_until for a brief overload. Do not create separate storage.
IMAGE_QUOTA_PROVIDER = "image"
# One budget "unit" is 104.2 Neuron: this is what one klein-4b generation costs
# (80 generations = 8336 Neuron out of 10 000 free). Editing costs more: plus 21 Neuron
# per input megapixel, so a 12 MP photo ≈ 3.4 units.
IMAGE_UNIT_NEURONS = 104.2


def _image_usage_total() -> int:
    _reset_quota_if_new_day()
    sub = GLOBAL_QUOTA.get(IMAGE_QUOTA_PROVIDER)
    if not isinstance(sub, dict):
        return 0
    total = 0
    for entry in sub.values():
        if isinstance(entry, dict):
            try:
                total += max(0, int(entry.get("used") or 0))
            except (TypeError, ValueError, OverflowError):
                continue
    return total


def _image_neurons_total() -> float:
    """Neuron spent during the quota day. An old snapshot without a weight is counted by
    number of images: the upgrade must not reset an already spent budget."""
    _reset_quota_if_new_day()
    sub = GLOBAL_QUOTA.get(IMAGE_QUOTA_PROVIDER)
    if not isinstance(sub, dict):
        return 0.0
    total = 0.0
    for entry in sub.values():
        if not isinstance(entry, dict):
            continue
        try:
            neurons = entry.get("neurons")
            if neurons is None:
                total += max(0, int(entry.get("used") or 0)) * IMAGE_UNIT_NEURONS
            else:
                weight = float(neurons)
                if not math.isfinite(weight):
                    # Infinity in a weight otherwise locks images until midnight,
                    # and NaN is silently zeroed by max() and hides usage. Both go into the per-frame counting.
                    raise ValueError("non-finite neuron weight")
                total += max(0.0, weight)
        except (TypeError, ValueError, OverflowError):
            # Broken neurons must not hide spending: count by the number of images

            try:
                total += max(0, int(entry.get("used") or 0)) * IMAGE_UNIT_NEURONS
            except (TypeError, ValueError, OverflowError):
                continue
    return total


# provisional image-budget reservation. The check ran before
# the network and the charge (_note_image_success) after the response, so two concurrent
# requests could pass the last slot together. asyncio is single-threaded, making synchronous
# reserve/release atomic without a lock. Success and refusal use the same weight; the caller
# stores units itself. Pending weight survives a day change: it is not persisted and briefly
# overstates the new day until open attempts release it in their finally blocks.
_pending_image_neurons = 0.0


def _reserve_image_neurons(units: float) -> bool:
    """True — there is still budget for this generation, and the weight is already reserved.
    For non-owners only: the owner has no limit and needs no reserve."""
    global _pending_image_neurons
    import bot
    weight = max(0.0, float(units)) * IMAGE_UNIT_NEURONS
    if _image_neurons_total() + _pending_image_neurons + weight > float(bot.IMAGE_DAILY_NEURONS):
        return False
    _pending_image_neurons += weight
    return True


def _release_image_neurons(units: float) -> None:
    global _pending_image_neurons
    _pending_image_neurons = max(0.0, _pending_image_neurons - max(0.0, float(units)) * IMAGE_UNIT_NEURONS)


def _image_budget_exhausted() -> bool:
    """Shared daily image budget in Neuron: rejection before contacting the provider. Previously, images were counted by item, so a heavy 12 MP edit consumed one third of the budget while remaining one of 80. The owner has no limit. reserves are accounted for — otherwise a peak wave would start on top of the selected budget."""
    import bot
    return _image_neurons_total() + _pending_image_neurons >= bot.IMAGE_DAILY_NEURONS


def _image_provider_block_reason(provider: str) -> str | None:
    """None — may be retried. \"budget\" — daily budget exhausted (until the next day); \"cooldown\" — recent overload. Snapshot values may be garbage after a corrupt write, so each conversion is wrapped in try/except rather than using a bare float()."""
    entry = _quota_entry(IMAGE_QUOTA_PROVIDER, provider)
    try:
        if entry.get("exhausted_at"):
            return "budget"
        cooldown = entry.get("cooldown_until")
        return "cooldown" if cooldown and time.time() < float(cooldown) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _image_provider_ready(provider: str) -> bool:
    return _image_provider_block_reason(provider) is None


def _note_image_success(provider: str, *, units: float = 1.0) -> None:
    """used++ for /stats and the per-user limit, plus Neuron weight for the provider budget.
The unit is one generation (104.2 Neuron); an edit passes its weight with megapixels."""
    from lumen import chat_state as lumen_chat_state
    entry = _quota_entry(IMAGE_QUOTA_PROVIDER, provider)
    try:
        used = int(entry.get("used") or 0)
    except (TypeError, ValueError, OverflowError):
        used = 0
    try:
        neurons = float(entry.get("neurons") or 0.0)
    except (TypeError, ValueError, OverflowError):
        neurons = 0.0
    if not math.isfinite(neurons) or neurons < 0:
        # otherwise the record goes into allow_nan=False and the quota stops
        # being saved until the day change for everyone.
        neurons = 0.0
    entry["used"] = used + 1
    entry["neurons"] = neurons + max(0.0, float(units)) * IMAGE_UNIT_NEURONS
    entry["exhausted_at"] = None
    entry["cooldown_until"] = None
    lumen_chat_state.mark_quota_dirty()


def _note_image_rate_limited(provider: str, *, retry_after_sec: float | None = None) -> None:
    """Provider pause: use the service's Retry-After, but not less than IMAGE_PROVIDER_COOLDOWN_SEC."""
    from lumen import chat_state as lumen_chat_state
    import bot
    entry = _quota_entry(IMAGE_QUOTA_PROVIDER, provider)
    try:
        wait = float(retry_after_sec or 0.0)
    except (TypeError, ValueError, OverflowError):
        wait = 0.0
    if not math.isfinite(wait) or wait < 0:
        wait = 0.0
    # Daily cap: a bogus Retry-After must not disable images
    # forever — the quota survives restart.
    wait = min(max(float(bot.IMAGE_PROVIDER_COOLDOWN_SEC), wait), 86400.0)
    entry["cooldown_until"] = time.time() + wait
    lumen_chat_state.mark_quota_dirty()


def _note_image_budget_exhausted(provider: str) -> None:
    from lumen import chat_state as lumen_chat_state
    lumen_chat_state._mark_quota_exhausted(IMAGE_QUOTA_PROVIDER, provider)


# Daily counters for /stats (received/answered/refused)
# They live inside GLOBAL_QUOTA: the same file/key and the same flush, with no separate entry
# per message. Day boundaries are the same (quota_day, PT).
STATS_KEY = "stats"
# Set when the quota snapshot was provably absent while chats existed: consent is
# unknown. The trace stays off until the owner restores a snapshot, but the bot may
# serve and write a fresh snapshot again.
CONSENT_UNKNOWN_KEY = "consent_unknown"
# Legacy monthly counter from the removed keyed search provider; kept so old persisted
# object as the model quotas so a redeploy cannot hand out a second free month.
SEARCH_USAGE_KEY = "search_api_usage"
_STATS_FIELDS = (
    "messages_received",
    "answers_sent",
    "all_failed",
    "fallbacks",
    "daily_limit_denials",
    # 08.10.2026: every model attempt and every empty response (exception/empty before
    # shown) — they measure the route's actual efficiency instead of guessing from logs.
    "model_attempts",
    "model_failures",
)


def _stats_entry() -> dict[str, Any]:
    """Live daily-counter record (created with zeros on first access)."""
    # Lazy settle wrote the event to the old day in the up-to-60 s window after midnight, and the reset
    # zeroed it while the charge went to the new day.
    _reset_quota_if_new_day(force=True)
    stats = GLOBAL_QUOTA.get(STATS_KEY)
    if not isinstance(stats, dict):
        stats = {}
        GLOBAL_QUOTA[STATS_KEY] = stats
    for field in _STATS_FIELDS:
        try:
            stats[field] = max(0, int(stats.get(field) or 0))
        except (TypeError, ValueError, OverflowError):
            # _stats_entry is called on every incoming message,
            # an OverflowError here would stop the entire bot.
            stats[field] = 0
    return stats


def _record_stats_event(name: str) -> None:
    """Increment the name counter by one. Ignore unrelated names: a typo in a call must
    not inflate the persistent dictionary.
    """
    from lumen import chat_state as lumen_chat_state
    if name not in _STATS_FIELDS:
        return
    entry = _stats_entry()
    entry[name] = int(entry.get(name) or 0) + 1
    lumen_chat_state.mark_quota_dirty()

# Per-user daily limits (by user_id, not by chat)
# Stored inside GLOBAL_QUOTA["user_daily"]: the same persistent file/key and
# the same batch flush once per FLUSH_INTERVAL_SEC — not a separate Upstash write for
# every message. Day boundaries match the quota (quota_day, PT).
USER_DAILY_KEY = "user_daily"
# Daily record cap: there are orders of magnitude fewer legitimate users per day.
MAX_USER_DAILY_KEYS = 20000


def _user_daily_entry_is_idle(value: Any) -> bool:
    """Only entries without usage or bonus can be evicted without restoring quota."""
    if not isinstance(value, dict):
        return False
    for field in (*_USER_DAILY_COUNTER_FIELDS, "bonus"):
        try:
            if int(value.get(field) or 0) > 0:
                return False
        except (TypeError, ValueError, OverflowError):
            return False
    return True


@dataclass(slots=True)
class _UserDailyReservation:
    """Opaque refund token carrying the quota day and unrefunded amounts."""

    user_id: int
    quota_day: str
    total: int
    tts: int
    draw: int
    gemini: int = 0
    stt: int = 0
    claimed: bool = False
    gemini_counted: bool = False
    tts_counted: bool = False


_user_daily_reservation: contextvars.ContextVar[_UserDailyReservation | None] = contextvars.ContextVar(
    "user_daily_reservation", default=None,
)


class _UserDailyCapacityError(RuntimeError):
    """The daily user bucket has no safe slot for another account."""


def _user_daily_entry(user_id: int | None) -> dict[str, Any]:
    """Return a normalized entry, creating one only while the hard cap allows it."""
    _reset_quota_if_new_day()
    bucket = GLOBAL_QUOTA.setdefault(USER_DAILY_KEY, {})
    key = str(user_id)
    entry = bucket.get(key)
    if not isinstance(entry, dict):
        if len(bucket) >= MAX_USER_DAILY_KEYS:
            # Used counters and bonuses must survive the day; evicting them would
            # restore quota. Only unused entries can make room for a new account.
            drop = max(1, len(bucket) - int(MAX_USER_DAILY_KEYS * 0.9))

            victims = [
                old for old, value in bucket.items()
                if _user_daily_entry_is_idle(value)
            ]
            for old in victims[:drop]:
                bucket.pop(old, None)
        if len(bucket) >= MAX_USER_DAILY_KEYS:
            raise _UserDailyCapacityError
        entry = {}
        bucket[key] = entry
    else:
        # Keep LRU order so the oldest unused entries are reclaimed first.
        bucket[key] = bucket.pop(key)
    for field in ("total", "gemini", "tts", "draw", "bonus"):
        try:
            entry[field] = max(0, int(entry.get(field) or 0))
        except (TypeError, ValueError, OverflowError):
            entry[field] = 0
    for field in _USER_DAILY_OPTIONAL_FIELDS:
        if field in entry:
            try:
                entry[field] = max(0, int(entry.get(field) or 0))
            except (TypeError, ValueError, OverflowError):
                entry[field] = 0
    return entry


def _user_daily_peek(user_id: int | None) -> dict[str, Any] | None:
    """Read without creating: probing the limit does not create an entry or inflate day_users."""
    _reset_quota_if_new_day()
    bucket = GLOBAL_QUOTA.get(USER_DAILY_KEY)
    if not isinstance(bucket, dict):
        return None
    entry = bucket.get(str(user_id))
    return entry if isinstance(entry, dict) else None


def _daily_field(entry: dict[str, Any] | None, field: str) -> int:
    """A counter from a snapshot that could survive a broken write: non-number and negative are read
    as zero. We must not throw from reserve/refund — peek returned there without normalizing
    _user_daily_entry, while Infinity passes through json.loads and crashed
    int() with an OverflowError, and that same negative remainder granted extra attempts
    """
    try:
        return max(0, int((entry or {}).get(field) or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _user_daily_admission_blocked(user_id: int | None) -> bool:
    """Report a capacity or integrity refusal separately from a personal limit."""
    from lumen import chat_state as lumen_chat_state
    import lumen.chat_state as lcs
    if user_id is None or lumen_chat_state._is_owner(user_id):
        return False
    if lcs._quota_load_failed:
        return True
    bucket = GLOBAL_QUOTA.get(USER_DAILY_KEY)
    return (
        isinstance(bucket, dict)
        and str(user_id) not in bucket
        and len(bucket) >= MAX_USER_DAILY_KEYS
    )


def _user_daily_limit(user_id: int | None, kind: str, entry: dict[str, Any] | None = None) -> int:
    """Effective limit including the bonus allowance (env base + bonus)."""
    import bot
    base = {
        "total": bot.DAILY_USER_MESSAGE_LIMIT,
        "gemini": bot.DAILY_USER_GEMINI_LIMIT,
        "tts": bot.DAILY_USER_TTS_LIMIT,
        "draw": bot.DAILY_USER_DRAW_LIMIT,
        "stt": bot.DAILY_USER_STT_LIMIT,
        "search": lumen_limits.DAILY_USER_SEARCH_LIMIT,
        "tiktok": lumen_limits.DAILY_USER_TIKTOK_LIMIT,
        "tiktok_bytes": lumen_limits.DAILY_USER_TIKTOK_BYTES_LIMIT,
    }[kind]
    try:
        if entry is None:
            entry = _user_daily_peek(user_id)
        bonus = int((entry or {}).get("bonus") or 0)
        return int(base) + max(0, bonus)
    except Exception:
        return int(base)


def _user_daily_total_exhausted(user_id: int | None, entry: dict[str, Any] | None = None) -> bool:
    """Whether the overall daily limit is exhausted. The owner and an unknown author are
unlimited."""
    from lumen import chat_state as lumen_chat_state
    if user_id is None or lumen_chat_state._is_owner(user_id):
        return False
    if entry is None:
        entry = _user_daily_peek(user_id)
    if entry is None:
        return False
    return _daily_field(entry, "total") >= _user_daily_limit(user_id, "total", entry)


def _user_daily_gemini_exhausted(user_id: int | None, entry: dict[str, Any] | None = None) -> bool:
    from lumen import chat_state as lumen_chat_state
    if user_id is None or lumen_chat_state._is_owner(user_id):
        return False
    if entry is None:
        entry = _user_daily_peek(user_id)
    if entry is None:
        return False
    return _daily_field(entry, "gemini") >= _user_daily_limit(user_id, "gemini", entry)


def _user_daily_tts_exhausted(user_id: int | None, entry: dict[str, Any] | None = None) -> bool:
    from lumen import chat_state as lumen_chat_state
    if user_id is None or lumen_chat_state._is_owner(user_id):
        return False
    if entry is None:
        entry = _user_daily_peek(user_id)
    if entry is None:
        return False
    return _daily_field(entry, "tts") >= _user_daily_limit(user_id, "tts", entry)


def _record_user_daily(user_id: int | None, *, gemini: bool = False, tts: bool = False) -> None:
    """Record a successful answer, consuming a bound reservation exactly once."""
    from lumen import chat_state as lumen_chat_state
    if user_id is None or lumen_chat_state._is_owner(user_id):
        return
    # _quota_load_failed does NOT block writing here: local counters during the failure
    # intentionally accumulate and merge additively with the recovered snapshot
    # The flag only stops
    # accepting new reserves in _reserve_user_daily.
    # The day is checked BEFORE comparing the reserve: without this, the one-minute window between midnight and
    # the nearest reset charged gemini/tts to the new day, while total remained reserved
    # for the old one, and the response came out free.
    _reset_quota_if_new_day(force=True)
    reservation = _user_daily_reservation.get()
    # A previous-day reserve cannot be cleared on the new day: after the date change, the same token would zero
    # total and fail to charge the response, while the remainder would go to a refund against another day.
    if (
        isinstance(reservation, _UserDailyReservation)
        and reservation.user_id == user_id
        and reservation.quota_day == GLOBAL_QUOTA.get("quota_day")
    ):
        try:
            entry = _user_daily_entry(user_id)
        except _UserDailyCapacityError:
            log.warning("[quota] Daily user capacity reached before success accounting")
            return
        if not reservation.claimed:
            reservation.claimed = True
            reservation.total = 0
            # The tts reserve is already in the counter: it cannot be zeroed without counting the unit as charged,
            # otherwise a voiced response would charge two TTS for one.
            if reservation.tts:
                reservation.tts_counted = True
            reservation.tts = 0
            if reservation.gemini:
                if gemini:
                    reservation.gemini_counted = True
                else:
                    entry["gemini"] = max(0, int(entry.get("gemini") or 0) - reservation.gemini)
                reservation.gemini = 0
        if gemini and not reservation.gemini_counted:
            entry["gemini"] = int(entry.get("gemini") or 0) + 1
            reservation.gemini_counted = True
        if tts and not reservation.tts_counted:
            entry["tts"] = int(entry.get("tts") or 0) + 1
            reservation.tts_counted = True
        lumen_chat_state.mark_quota_dirty()
        log.debug("[quota] charged uid=%s gemini=%s tts=%s source=reservation", user_id, gemini, tts)
        return
    try:
        entry = _user_daily_entry(user_id)
    except _UserDailyCapacityError:
        log.warning("[quota] Daily user capacity reached before legacy success accounting")
        return
    entry["total"] = int(entry.get("total") or 0) + 1
    if gemini:
        entry["gemini"] = int(entry.get("gemini") or 0) + 1
    if tts:
        entry["tts"] = int(entry.get("tts") or 0) + 1
    lumen_chat_state.mark_quota_dirty()
    log.debug("[quota] charged uid=%s gemini=%s tts=%s source=legacy", user_id, gemini, tts)


def _mark_user_daily_attempted(*, gemini: bool = False) -> None:
    """Consume the bound daily reservation after a provider call already happened."""
    reservation = _user_daily_reservation.get()
    if not isinstance(reservation, _UserDailyReservation) or reservation.claimed:
        return
    _record_user_daily(reservation.user_id, gemini=gemini)


def _reserve_user_daily(
    user_id: int | None, *, total: int = 0, tts: int = 0, draw: int = 0, gemini: int = 0,
    stt: int = 0, search: int = 0, tiktok: int = 0,
) -> _UserDailyReservation | None:
    """Atomically reserve usage and return the token required to refund it.

    The synchronous check and mutation protect one event-loop process, not replicas.
    """
    from lumen import chat_state as lumen_chat_state
    # A negative reserve would add the counter back and return the token; as in _refund_user_daily,
    # reserve amounts are non-positive.
    total, tts, draw, gemini, stt, search, tiktok = (
        max(0, int(total)), max(0, int(tts)), max(0, int(draw)),
        max(0, int(gemini)), max(0, int(stt)), max(0, int(search)),
        max(0, int(tiktok)),
    )
    if user_id is None or lumen_chat_state._is_owner(user_id):
        # Unlimited callers still need a truthy token so existing command flows proceed.
        return _UserDailyReservation(user_id or 0, str(GLOBAL_QUOTA.get("quota_day") or ""), 0, 0, 0)
    # Untrusted quota state cannot safely admit new paid work.
    import lumen.chat_state as lcs
    if lcs._quota_load_failed:
        return None
    # Reservation boundaries cannot inherit the ordinary one-minute rollover delay.
    _reset_quota_if_new_day(force=True)
    # Limit checks read without creating a record: a rejected reserve left a zero record and
    # inflated day_users, contrary to the documented peek invariant.
    snapshot = _user_daily_peek(user_id)
    used_total = _daily_field(snapshot, "total")
    used_tts = _daily_field(snapshot, "tts")
    used_draw = _daily_field(snapshot, "draw")
    used_gemini = _daily_field(snapshot, "gemini")
    used_stt = _daily_field(snapshot, "stt")
    used_search = _daily_field(snapshot, "search")
    used_tiktok = _daily_field(snapshot, "tiktok")
    if total and used_total + total > _user_daily_limit(user_id, "total", snapshot):
        return None
    if tts and used_tts + tts > _user_daily_limit(user_id, "tts", snapshot):
        return None
    if draw and used_draw + draw > _user_daily_limit(user_id, "draw", snapshot):
        return None
    if gemini and used_gemini + gemini > _user_daily_limit(user_id, "gemini", snapshot):
        return None
    if stt and used_stt + stt > _user_daily_limit(user_id, "stt", snapshot):
        return None
    if search and used_search + search > _user_daily_limit(user_id, "search", snapshot):
        return None
    if tiktok and used_tiktok + tiktok > _user_daily_limit(user_id, "tiktok", snapshot):
        return None
    try:
        entry = _user_daily_entry(user_id)
    except _UserDailyCapacityError:
        return None
    entry["total"] = _daily_field(entry, "total") + total
    if tts:
        entry["tts"] = _daily_field(entry, "tts") + tts
    if draw:
        entry["draw"] = _daily_field(entry, "draw") + draw
    if gemini:
        entry["gemini"] = _daily_field(entry, "gemini") + gemini
    if stt:
        entry["stt"] = _daily_field(entry, "stt") + stt
    if search:
        entry["search"] = _daily_field(entry, "search") + search
    if tiktok:
        entry["tiktok"] = _daily_field(entry, "tiktok") + tiktok
    lumen_chat_state.mark_quota_dirty()
    return _UserDailyReservation(
        user_id, GLOBAL_QUOTA["quota_day"], total, tts, draw, gemini, stt,
    )


_tiktok_pending_by_user: dict[str, int] = {}
_tiktok_pending_total = 0


def _tiktok_usage_day_bytes() -> int:
    usage = GLOBAL_QUOTA.get(TIKTOK_USAGE_KEY)
    today = str(GLOBAL_QUOTA.get("quota_day") or "")
    if not isinstance(usage, dict) or str(usage.get("day") or "") != today:
        return 0
    try:
        return max(0, int(usage.get("bytes") or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _tiktok_bytes_remaining(user_id: int | None) -> int:
    """Remaining TikTok download bytes for this person (and globally right now)."""
    from lumen import chat_state as lumen_chat_state
    _reset_quota_if_new_day(force=True)
    global_limit = int(getattr(lumen_limits, "TIKTOK_DAILY_BYTES_LIMIT", 0) or 0)
    global_left = max(0, global_limit - _tiktok_usage_day_bytes() - _tiktok_pending_total)
    if user_id is None or lumen_chat_state._is_owner(user_id):
        return global_left
    snapshot = _user_daily_peek(user_id)
    user_limit = _user_daily_limit(user_id, "tiktok_bytes", snapshot)
    used = _daily_field(snapshot, "tiktok_bytes")
    pending = _tiktok_pending_by_user.get(str(user_id), 0)
    user_left = max(0, user_limit - used - pending)
    return min(global_left, user_left)


def _reserve_tiktok_bytes(user_id: int | None, cap_bytes: int) -> int:
    """Reserve a bounded download cap against both the person's and global byte budgets.

    Synchronous and reservation-based, like the image and daily reservations: parallel
    slides cannot overshoot the remaining budget before their bytes are known.
    """
    global _tiktok_pending_total
    cap = max(0, int(cap_bytes))
    if cap <= 0:
        return 0
    allowed = min(cap, _tiktok_bytes_remaining(user_id))
    if allowed <= 0:
        return 0
    key = str(user_id) if user_id is not None else "none"
    _tiktok_pending_by_user[key] = _tiktok_pending_by_user.get(key, 0) + allowed
    _tiktok_pending_total += allowed
    return allowed


def _settle_tiktok_bytes(user_id: int | None, granted: int, actual: int) -> None:
    """Release a byte reservation and charge the bytes actually downloaded."""
    global _tiktok_pending_total
    granted = max(0, int(granted))
    # Charge every byte read, even when a 64 KiB chunk crossed the granted cap; the
    # reservation only bounds the stream, it is not an accounting ceiling.
    actual = max(0, int(actual))
    key = str(user_id) if user_id is not None else "none"
    pending = max(0, _tiktok_pending_by_user.get(key, 0) - granted)
    if pending:
        _tiktok_pending_by_user[key] = pending
    else:
        _tiktok_pending_by_user.pop(key, None)
    _tiktok_pending_total = max(0, _tiktok_pending_total - granted)
    if actual <= 0:
        return
    from lumen import chat_state as lumen_chat_state
    _reset_quota_if_new_day(force=True)
    today = str(GLOBAL_QUOTA.get("quota_day") or "")
    usage = GLOBAL_QUOTA.get(TIKTOK_USAGE_KEY)
    if not isinstance(usage, dict) or str(usage.get("day") or "") != today:
        usage = {"day": today, "bytes": 0}
        GLOBAL_QUOTA[TIKTOK_USAGE_KEY] = usage
    try:
        usage["bytes"] = max(0, int(usage.get("bytes") or 0)) + actual
    except (TypeError, ValueError, OverflowError):
        usage["bytes"] = actual
    if user_id is not None and not lumen_chat_state._is_owner(user_id):
        try:
            entry = _user_daily_entry(user_id)
        except _UserDailyCapacityError:
            entry = None
        if entry is not None:
            entry["tiktok_bytes"] = _daily_field(entry, "tiktok_bytes") + actual
    lumen_chat_state.mark_quota_dirty()


def _bind_user_daily_reservation(user_id: int | None, reservation: _UserDailyReservation) -> bool:
    """Bind a reservation to the current task and refund it if the task exits unused."""
    if not isinstance(reservation, _UserDailyReservation) or reservation.user_id != (user_id or 0):
        return False
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return False
    if task is None:
        return False
    _user_daily_reservation.set(reservation)

    def _refund_on_done(_task: asyncio.Task) -> None:
        _release_user_daily_reservation(user_id, reservation)

    task.add_done_callback(_refund_on_done)
    return True


def _release_user_daily_reservation(user_id: int | None, reservation: _UserDailyReservation) -> None:
    """Clear the task binding and refund only the reservation's unused remainder."""
    # The binding done callback calls release with None when no reserve was issued: attribute access
    # raised AttributeError inside the callback, and _refund_user_daily already expects
    # a foreign type anyway.
    if not isinstance(reservation, _UserDailyReservation):
        return
    if _user_daily_reservation.get() is reservation:
        _user_daily_reservation.set(None)
    _refund_user_daily(
        user_id, reservation=reservation,
        total=reservation.total, tts=reservation.tts, draw=reservation.draw,
        gemini=reservation.gemini,
    )


def _refund_user_daily(
    user_id: int | None, *, reservation: _UserDailyReservation,
    total: int = 0, tts: int = 0, draw: int = 0, gemini: int = 0,
) -> None:
    """Refund only the unused remainder of a reservation from the current quota day."""
    from lumen import chat_state as lumen_chat_state
    if user_id is None or lumen_chat_state._is_owner(user_id) or not isinstance(reservation, _UserDailyReservation):
        return
    if not total and not tts and not draw and not gemini:
        return
    # Refunds also work under _quota_load_failed: they decrement the same local counter
    # that is later summed with the recovered snapshot (see _record_user_daily).
    _reset_quota_if_new_day(force=True)
    if reservation.user_id != user_id or reservation.quota_day != GLOBAL_QUOTA.get("quota_day"):
        log.debug("[quota] refund skipped uid=%s reason=day_mismatch", user_id)
        return
    refund_total = min(max(0, total), reservation.total)
    refund_tts = min(max(0, tts), reservation.tts)
    refund_draw = min(max(0, draw), reservation.draw)
    refund_gemini = min(max(0, gemini), reservation.gemini)
    if not refund_total and not refund_tts and not refund_draw and not refund_gemini:
        log.debug("[quota] refund skipped uid=%s reason=nothing_unused", user_id)
        return
    entry = _user_daily_peek(user_id)
    if not isinstance(entry, dict):
        log.warning("[quota] refund skipped uid=%s reason=entry_missing", user_id)
        return
    # The token is cleared only when the counter has actually been restored: previously the decrement came before
    # the entry check, and with a snapshot that did not yet exist, the reserve was considered cleared while the quota was
    # charged forever (callback release would have passed already-zeroed remainders)

    reservation.total -= refund_total
    reservation.tts -= refund_tts
    reservation.draw -= refund_draw
    reservation.gemini -= refund_gemini
    entry["total"] = max(0, _daily_field(entry, "total") - refund_total)
    if refund_tts:
        entry["tts"] = max(0, _daily_field(entry, "tts") - refund_tts)
    if refund_draw:
        entry["draw"] = max(0, _daily_field(entry, "draw") - refund_draw)
    if refund_gemini:
        entry["gemini"] = max(0, _daily_field(entry, "gemini") - refund_gemini)
    lumen_chat_state.mark_quota_dirty()


def _user_key_for_message(message: Any) -> int | None:
    """The author's user_id or the nearest stable identifier (as with rate limiting).

    A message sent on behalf of a chat is charged to that chat: Telegram gives such messages
    one shared fake `from_user` (the same id for every anonymous admin and every channel
    forward), and charging it put them all on a single daily allowance."""
    if message is None:
        return None
    for attr in ("guest_bot_caller_user", "guest_bot_caller_chat"):
        caller = getattr(message, attr, None)
        caller_id = getattr(caller, "id", None) if caller is not None else None
        if isinstance(caller_id, int) and not isinstance(caller_id, bool):
            return caller_id
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat is not None and getattr(sender_chat, "id", None) is not None:
        return sender_chat.id
    from_user = getattr(message, "from_user", None)
    if from_user is not None and getattr(from_user, "id", None) is not None:
        return from_user.id
    chat = getattr(message, "chat", None)
    return getattr(chat, "id", None) if chat is not None else None


def _user_daily_reset_in() -> tuple[int, int]:
    """Hours and minutes until the daily reset (for the global-limit refusal text)."""
    from lumen import state_storage as lumen_state_storage
    try:
        secs = float(lumen_state_storage._quota_day_reset_in_sec())
    except Exception:
        return 0, 0
    return int(secs // 3600), int((secs % 3600) // 60)
