"""lumen.state_storage.py handles persistence: the Upstash Redis REST API client,
backend selection (Upstash/file), and serializing one chat into a JSON snapshot.

Write orchestration ("serialize + write + catch") lives in lumen/chat_state.py: tests patch
`lumen.chat_state._storage_write_text` by name, so moving it here would break the patch.
The backend config is passed as a parameter rather than read from module state;
otherwise tests that swap credentials on the fly would stop working.
"""

from __future__ import annotations

import contextlib
import copy
import errno
import json
import logging
import math
import os
import re
import urllib.parse
import urllib.request as _urllib_request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("bot")

CHAT_STATE_SCHEMA_VERSION = 2
CHAT_REPLACEMENT_SCHEMA_VERSION = 1
_REPLACEMENT_GENERATION_RE = re.compile(r"[0-9a-f]{32}\Z")
ChatJournalEntry = tuple[str, str | None]


@dataclass(frozen=True)
class StorageConfig:
    """Snapshot of the storage backend configuration for ONE call — rebuilt by the caller
    in lumen/chat_state.py on every call (see the module docstring), rather than cached here, so
    replacing `lumen_config.UPSTASH_REDIS_REST_URL`/`chat_state._CHATS_DIR` and the like in tests (or,
    eventually, changing configuration without a restart) takes effect immediately,
    with no risk of stale cached values."""
    use_upstash: bool
    upstash_url: str
    upstash_token: str
    chats_dir: Path


# Upstash Redis REST API client.

def _upstash_request(url: str, token: str, command_path: str, *, method: str = "GET", body: bytes | None = None) -> Any:
    """Synchronous request to the Upstash REST API: urllib from the standard library, no extra
    dependency for one integration. Called only from the helpers below, which chat_state.py and
    quotas.py use: reads happen at startup and recovery, while writes run in a worker thread
    (_flush_dirty_state in bot.py), so the blocking call stays off the event loop."""
    full_url = f"{url}/{command_path}"
    req = _urllib_request.Request(full_url, data=body, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    if body is not None:
        req.add_header("Content-Type", "text/plain; charset=utf-8")
    with _urllib_request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _require_upstash_result(result: Any, action: str) -> Any:
    if not isinstance(result, dict) or "result" not in result:
        # A response without a result field is a gateway failure, not a successful write.
        raise RuntimeError(f"upstash response has no result field ({action})")
    return result.get("result")


def _upstash_set(url: str, token: str, key: str, value: str) -> None:
    result = _upstash_request(
        url, token, f"set/{urllib.parse.quote(key, safe='')}", method="POST", body=value.encode("utf-8"))
    # A 200 with "result": null is a gateway failure, not a stored value: returning
    # quietly cleared the dirty flag and the write was never retried.
    if _require_upstash_result(result, "set") != "OK":
        raise RuntimeError("upstash set did not confirm the write")


def _upstash_get(url: str, token: str, key: str) -> str | None:
    result = _upstash_request(url, token, f"get/{urllib.parse.quote(key, safe='')}", method="GET")
    if not isinstance(result, dict) or "result" not in result:
        # A response without a result field is a gateway failure, not "no key": a silent None
        # at startup allowed the first flush to overwrite the remote index (review 17.11.2026).
        raise RuntimeError("upstash response has no result field")
    return result.get("result")


def _upstash_delete(url: str, token: str, key: str) -> None:
    result = _upstash_request(url, token, f"del/{urllib.parse.quote(key, safe='')}", method="POST")
    _require_upstash_result(result, "del")


# single backend branching point

def _fsync_directory(directory: Path) -> None:
    """Make the rename durable: fsyncing the file does not cover the directory entry.

    Without it a host crash can lose the rename, and the chat silently reverts
    to the previous snapshot. POSIX only: Windows has no directory handle to sync.
    """
    if os.name != "posix":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _sweep_stale_temp_files(chats_dir: Path) -> int:
    """Remove temp snapshots left by a killed write; return how many were removed.

    A process killed between the write and the rename leaves a full-size
    "<id>.json.tmpXXXXXXXX" behind. Nothing swept them, and on the ephemeral
    container disk they pile up until the disk is full.
    """
    removed = 0
    try:
        candidates = list(chats_dir.glob("*.json.tmp*"))
    except OSError:
        return 0
    for candidate in candidates:
        try:
            candidate.unlink()
        except OSError:
            continue
        removed += 1
    return removed


def _storage_write_text(cfg: StorageConfig, key: str, path: Path, text: str) -> None:
    """Single backend branching point: Upstash if configured, otherwise a local file
    (atomically, via .tmp + replace, as before)."""
    if _SURROGATE_RE.search(text):
        # A provider may leave half of a UTF-16 pair in an answer; both backends
        # encode strictly, so one such character made every flush of this chat
        # (and of the quota snapshot) fail forever. The restore path already
        # drops them; the write boundary does the same for live state.
        log.warning("[state] Dropping lone surrogate(s) before writing %s", key)
        text = _SURROGATE_RE.sub("", text)
    if cfg.use_upstash:
        _upstash_set(cfg.upstash_url, cfg.upstash_token, key, text)
        return
    # An external process could remove the chats/ directory; recreate it, or the
    # write fails.
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique tmp per write: on shutdown, a synchronous final flush could write
    # to the same .tmp as an unfinished to_thread periodic flush, —
    # interleaved JSON broke state loading into _state_load_failed.
    temp_path = path.with_name(f"{path.name}.tmp{uuid.uuid4().hex[:8]}")
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(text)
            # fsync before rename: otherwise a hard kill lost the latest snapshot even though the file
            # had already changed (F-048, 17.11.2026). A filesystem that cannot fsync this file is
            # tolerated; a real I/O failure is not. Suppressing every OSError meant an ENOSPC or EIO
            # still renamed a possibly empty file into place, which is the loss F-048 was about.
            try:
                f.flush()
                os.fsync(f.fileno())
            except OSError as exc:
                if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM, errno.ENOSYS):
                    raise
        temp_path.replace(path)
        # The rename itself must reach the disk, not only the file contents.
        _fsync_directory(path.parent)
    except BaseException:
        # A failed write used to leave the unique .tmp file behind, and the 10 s retry cycle
        # then filled the disk exactly when the disk was already failing.
        with contextlib.suppress(OSError):
            temp_path.unlink(missing_ok=True)
        raise


def _storage_read_text(cfg: StorageConfig, key: str, path: Path) -> str | None:
    if cfg.use_upstash:
        return _upstash_get(cfg.upstash_url, cfg.upstash_token, key)
    if not path.exists():
        return None
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _storage_delete_text(cfg: StorageConfig, key: str, path: Path) -> None:
    """Delete a storage entry — required by the per-chat format: when
    _prune_old_chats() in bot.py evicts a chat, its own key/file must actually
    disappear rather than remain orphaned (otherwise Upstash/disk would gradually
    accumulate garbage from long-deleted chats)."""
    if cfg.use_upstash:
        _upstash_delete(cfg.upstash_url, cfg.upstash_token, key)
        return
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


# Per-chat keys/paths and serialization of one chat.

def _chat_storage_key(chat_id: int) -> str:
    return f"lumen:chat:{chat_id}"


def _chat_storage_path(cfg: StorageConfig, chat_id: int) -> Path:
    return cfg.chats_dir / f"{chat_id}.json"


def _serialize_chat_state(
    state: dict[str, Any], *, replacement_generation: str | None = None,
    trace_optout: float | None = None, trace_clean_after: float | None = None,
) -> dict[str, Any]:
    """Builds a JSON-serializable snapshot of ONE chat, sharing logic between
    persistence and manual export (see /export_state in lumen/admin.py).

    Since automatic model routing introduced \"gemini_model\"/
    \"openrouter_text_model\"/\"chat_provider\", these are NO LONGER stored here.
    They used to be explicit user choices through /model and /provider; now the
    provider and model are selected again for every message, so there is no
    reason to store them per chat.
    \"image_model\" was removed for the same reason on August 19, 2026, and
    prompt-based model selection died on 09.11.2026: free Pollinations ignores
    the model parameter (measured /models = [\"sana\"]), so there is nothing to
    keep in state. Old persistent records that still contain these fields
    (created before the corresponding changes) are silently ignored on read;
    see _restore_single_chat in lumen/chat_state.py, which never attempts to read them.
    \"quota\" was removed on August 26, 2026 (technical-debt audit) because the
    field was dead: it was written to ChatState and serialized here but never
    read. Actual quota accounting lives entirely in the module-level
    GLOBAL_QUOTA (lumen/quotas.py); per-chat quota was never actually used. Old records
    with this field in storage are silently ignored on read, like the other
    removed fields above.

    "trace_optout"/"trace_clean_after" mirror the chat's consent from the quota maps, so a
    restore of chats alone keeps an opt-out; both are omitted when the choice is absent or
    explicitly on."""
    # Lazy import: lumen_chat_state imports this module; a top-level import would create a cycle.
    from lumen.memory import MAX_MEMORY_PENDING
    raw_pending = state.get("memory_pending")
    pending = copy.deepcopy(list(raw_pending)) if isinstance(raw_pending, list) else []
    snapshot = {
        "schema_version": CHAT_STATE_SCHEMA_VERSION,
        # Unified log: group background, mentions, and bot replies with authors and media links.
        "history": copy.deepcopy(list(state.get("history", []))),
        # The long-term summary and the queue for it survive deployment together with the log.
        "memory_summary": state.get("memory_summary", "") or "",
        "memory_pending": pending[-MAX_MEMORY_PENDING:],
        "recent_media_ids": {
            uid: copy.deepcopy(list(dq)) if isinstance(dq, list) else list(dq)
            for uid, dq in state.get("recent_media_ids", {}).items()
        },
        # Nicknames survive restarts: without them, after a deploy the bot would not know the authors again.
        "user_names": copy.deepcopy(dict(state.get("user_names", {}) or {})),
        # Wall clock for counting active chats in /stats: monotonic resets
        # on restart and made all chats “active”; time.time() survives it.
        "last_activity": state.get("last_activity", 0.0),
        # The chat's system-message language (see lumen/lang.py, /settings in bot.py).
        # Old snapshots without the field correspond to “en” — see _chat_lang in lumen/chat_state.py.
        "lang": state.get("lang", "en"),
        "memory_enabled": bool(state.get("memory_enabled", True)),
        # Truncated-turn flag: without it, after deploy “continue” denies the answer
        # that a person saw cut off on screen (round 33, r33A).
        "interrupted": bool(state.get("interrupted", False)),
        # Edit/repeat context for the last image: without it, after deployment
        # “add a star” and the “Another option” button cannot find the generation (review 10.11.2026).
        "last_drawn_message_id": state.get("last_drawn_message_id"),
        "last_drawn_at": state.get("last_drawn_at", 0.0),
        "last_drawn_user": state.get("last_drawn_user"),
        "last_draw_prompt": state.get("last_draw_prompt", ""),
        # Versions for “return the previous option”: without them, after deployment, returning
        # replied "no versions" (review 10.11.2026).
        "last_drawn_file_id": state.get("last_drawn_file_id", ""),
        "last_drawn_file_mime": state.get("last_drawn_file_mime", ""),
        "draw_versions": [
            copy.deepcopy(v) for v in list(state.get("draw_versions") or [])[-5:]
            if isinstance(v, dict) and isinstance(v.get("file_id"), str)
        ],
        "draw_redo": [
            copy.deepcopy(v) for v in list(state.get("draw_redo") or [])[-5:]
            if isinstance(v, dict) and isinstance(v.get("file_id"), str)
        ],
    }
    if replacement_generation is not None:
        snapshot["replacement_generation"] = replacement_generation
    # Consent mirrors here so restoring chats alone keeps their opt-outs: the quota
    # snapshot stays the durable store and the authority for removals. Absent choice or
    # an explicit "on" leaves the field out, so old snapshots keep their exact shape.
    if _is_finite_positive_number(trace_optout):
        snapshot["trace_optout"] = trace_optout
    if _is_finite_positive_number(trace_clean_after):
        snapshot["trace_clean_after"] = trace_clean_after
    # /export_state serializes this snapshot itself, outside _storage_write_text:
    # one lone surrogate from a provider would make the whole export (and the
    # daily backup) fail with UnicodeEncodeError.
    return _drop_surrogates_deep(snapshot)


def _is_replacement_generation(value: Any) -> bool:
    return isinstance(value, str) and _REPLACEMENT_GENERATION_RE.fullmatch(value) is not None


def _validate_replacement_journal(value: Any) -> dict[int, ChatJournalEntry] | None:
    """Parse replacement and deletion intents without coercing IDs or generations."""
    if not isinstance(value, dict) or not _has_finite_json_numbers(value):
        return None
    version = value.get("schema_version")
    if not _is_json_integer(version) or version != CHAT_REPLACEMENT_SCHEMA_VERSION:
        return None
    pending = value.get("pending")
    if not isinstance(pending, dict):
        return None
    result: dict[int, ChatJournalEntry] = {}
    for raw_id, entry in pending.items():
        if not isinstance(raw_id, str):
            return None
        if isinstance(entry, str) and _is_replacement_generation(entry):
            parsed_entry: ChatJournalEntry = ("replacement", entry)
        elif isinstance(entry, dict) and entry == {"kind": "delete"}:
            parsed_entry = ("delete", None)
        else:
            return None
        try:
            chat_id = int(raw_id)
        except (TypeError, ValueError):
            return None
        if str(chat_id) != raw_id or chat_id in result:
            return None
        result[chat_id] = parsed_entry
    return result


_SURROGATE_RE = re.compile("[" + chr(0xD800) + "-" + chr(0xDFFF) + "]")


def _drop_lone_surrogates(text: str) -> str:
    return _SURROGATE_RE.sub("", text)


def _drop_surrogates_deep(value: Any) -> Any:
    """Rebuild a parsed snapshot without lone surrogates.

    json accepts a "\\ud800" escape and the strict UTF-8 write does not: one such string in a
    restored chat or quota snapshot made every later flush fail. Cleaning at restore loses only
    the impossible code point, which is the fail-open direction."""
    if isinstance(value, str):
        return _drop_lone_surrogates(value)
    if isinstance(value, list):
        return [_drop_surrogates_deep(item) for item in value]
    if isinstance(value, dict):
        cleaned: dict[Any, Any] = {}
        for key, item in value.items():
            new_key = _drop_lone_surrogates(key) if isinstance(key, str) else key
            cleaned[new_key] = _drop_surrogates_deep(item)
        return cleaned
    return value


def _is_finite_positive_number(value: Any) -> bool:
    """Consent stamps are finite positive wall-clock seconds; 0 and negatives mean "none"."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value) and value > 0
    except OverflowError:
        return False


def _is_json_integer(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        try:
            return math.isfinite(value)
        except OverflowError:
            # jq stores numbers as doubles; huge Python integers become infinity there.
            return False
    return isinstance(value, float) and math.isfinite(value) and value.is_integer()


_MAX_JSON_DEPTH = 256
_MAX_JSON_NODES = 100_000


def _has_finite_json_numbers(value: Any, *, max_nodes: int = _MAX_JSON_NODES) -> bool:
    """Validate JSON numbers iteratively so hostile depth cannot exhaust the stack."""
    stack = [(value, 0)]
    nodes = 0
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if depth > _MAX_JSON_DEPTH or nodes > max_nodes:
            return False
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            try:
                if not math.isfinite(item):
                    return False
            except OverflowError:
                return False
        elif isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend((child, depth + 1) for child in item)
    return True


def _validate_chat_snapshot(snapshot: Any, *, expected_version: int = CHAT_STATE_SCHEMA_VERSION) -> bool:
    """Validate the current per-chat contract before restore or backup export."""
    if not isinstance(snapshot, dict) or not _has_finite_json_numbers(snapshot):
        return False
    if not _is_json_integer(snapshot.get("schema_version")) or snapshot["schema_version"] != expected_version:
        return False
    history = snapshot.get("history")
    pending = snapshot.get("memory_pending")
    # Legacy migration retains model roles and text-only entries.
    def _valid_history_item(item: Any) -> bool:
        if not (
            isinstance(item, dict)
            and isinstance(item.get("role"), str)
            and item["role"] in ("user", "assistant", "model")
            and ("content" in item or "text" in item)
            and all(isinstance(item[field], str) for field in ("content", "text") if field in item)
        ):
            return False
        media = item.get("media")
        if media is None:
            # The log shape has no media key; an explicit null is the same "no media".
            # Rejecting it quarantined a chat whose own writer normalized the record
            # (audit 16.12.2026).
            media = []
        if not isinstance(media, list):
            return False
        return all(
            isinstance(ref, dict)
            and isinstance(ref.get("file_id"), str)
            and (("mime" not in ref) or isinstance(ref["mime"], str))
            for ref in media
        )

    if not isinstance(history, list) or not all(_valid_history_item(item) for item in history):
        return False
    if not isinstance(pending, list) or not all(isinstance(item, dict) for item in pending):
        return False
    media_ids = snapshot.get("recent_media_ids")
    user_names = snapshot.get("user_names")
    if not isinstance(media_ids, dict) or not all(isinstance(value, list) for value in media_ids.values()):
        return False
    if not isinstance(user_names, dict) or not all(isinstance(value, dict) for value in user_names.values()):
        return False
    if not isinstance(snapshot.get("memory_summary"), str) or not isinstance(snapshot.get("lang"), str):
        return False
    if not isinstance(snapshot.get("memory_enabled", True), bool):
        return False
    # The draw context entered the snapshot on 2026-11-10 without a schema bump, and
    # memory_enabled later still: a schema-2 snapshot written before those dates carries
    # none of them. Requiring them here unloaded such a chat at every startup and it was
    # never saved again (the restore defaults every one of these fields).
    if not isinstance(snapshot.get("last_draw_prompt", ""), str):
        return False
    replacement_generation = snapshot.get("replacement_generation")
    if replacement_generation is not None and not _is_replacement_generation(replacement_generation):
        return False
    for field in ("trace_optout", "trace_clean_after"):
        value = snapshot.get(field)
        if value is not None and not _is_finite_positive_number(value):
            return False
    for field, default in (("last_activity", 0.0), ("last_drawn_at", 0.0)):
        value = snapshot.get(field, default)
        if (not isinstance(value, (int, float)) or isinstance(value, bool)
                or not math.isfinite(value)):
            return False
    for field in ("last_drawn_message_id", "last_drawn_user"):
        value = snapshot.get(field)
        if value is not None and not _is_json_integer(value):
            return False
    for field in ("draw_versions", "draw_redo"):
        versions = snapshot.get(field, [])
        if (not isinstance(versions, list)
                or not all(isinstance(item, dict) and isinstance(item.get("file_id"), str)
                           for item in versions)):
            return False
    return True


# Date for resetting the daily quota.

def _quota_day_reset_in_sec() -> float:
    """Seconds until midnight America/Los_Angeles, when daily counters reset.
    The same timezone as _current_quota_day below."""
    from datetime import timedelta
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("America/Los_Angeles"))
    except Exception:
        now = datetime.now(timezone.utc)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(0.0, (nxt - now).total_seconds())

_TZ_FALLBACK_LOGGED = False


def _current_quota_day() -> str:
    """Date (ISO, YYYY-MM-DD) used to identify a \"new day\" for quota resets.
    Google resets daily RPD limits at midnight Pacific Time — we use the same
    zone so /stats does not \"reset\" 7-8 hours before or after Google actually
    resets the limit. If timezone data is unavailable in the environment
    (unlikely, but seen in stripped-down Docker images) — quietly fall back
    to UTC: slightly less precise by time of day, but the daily reset still
    happens."""
    global _TZ_FALLBACK_LOGGED
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()
    except Exception as exc:
        # Once per process: otherwise every quota check would write a warning.
        # Fallback shifts the daily reset to 00:00 UTC (03:00 MSK instead of 10:00).
        if not _TZ_FALLBACK_LOGGED:
            _TZ_FALLBACK_LOGGED = True
            log.warning(
                '[quota] ZoneInfo(America/Los_Angeles) unavailable (%s: %s) — quota day falls back to UTC.',
                type(exc).__name__, exc,
            )
        return datetime.now(timezone.utc).date().isoformat()
