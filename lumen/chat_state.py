"""lumen.chat_state.py — chat state, quotas, and locks: ChatState/chat_state,
persistence (file/Upstash), flushing dirty state, get_state/_t,
chat locks, and owner utilities. The link to bot.py is through deferred imports only.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import tempfile
import threading
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
import time
from collections import deque
from pathlib import Path
from typing import Any, TypedDict

from aiogram.enums import ChatType
from lumen.lang import DEFAULT_LANG, normalize_lang, t as _lang_t
from lumen.memory import (
    MAX_MEMORY_MESSAGES,
    MEMORY_KEEP_MESSAGES,
    MAX_MEMORY_PENDING,
    entry_plain_text,
    summary_batch,
)
from lumen.state_storage import (
    _sweep_stale_temp_files,
    CHAT_REPLACEMENT_SCHEMA_VERSION,
    CHAT_STATE_SCHEMA_VERSION,
    ChatJournalEntry,
    StorageConfig,
    _chat_storage_key,
    _has_finite_json_numbers,
    _is_json_integer,
    _serialize_chat_state,
    _validate_chat_snapshot,
    _validate_replacement_journal,
    _storage_write_text as _lumen_storage_write_text,
    _storage_read_text as _lumen_storage_read_text,
    _storage_delete_text as _lumen_storage_delete_text,
    _chat_storage_path as _lumen_chat_storage_path,
    _drop_lone_surrogates,
    _drop_surrogates_deep,
)

# Re-export for the bot.py/tests seam: bot.X and lcs.X see the same quota objects.
# GLOBAL_QUOTA is only mutated, never rebound — re-export shares the object (audit F-02, 09.11.2026).
# __all__ is explicit so pyflakes sees imports used for the public API rather
# than reporting them as unused.
from lumen.quotas import (
    GLOBAL_QUOTA,
    USER_DAILY_KEY,
    _QUOTA_CHECK_THROTTLE_SEC,
    _mark_quota_exhausted,
    _mark_rate_limited,
    _maybe_alert_gemini_exhausted,
    _image_budget_exhausted,
    _reserve_image_neurons,
    _release_image_neurons,
    _image_neurons_total,
    recover_global_quota,
    _image_provider_block_reason,
    _image_provider_ready,
    _image_usage_total,
    _note_image_budget_exhausted,
    _note_image_rate_limited,
    _note_image_success,
    _record_quota_usage,
    _record_stats_event,
    _record_user_daily,
    _refund_user_daily,
    _reserve_user_daily,
    _reset_quota_if_new_day,
    _stats_entry,
    _user_daily_entry,
    _user_daily_admission_blocked,
    _user_daily_gemini_exhausted,
    _user_daily_limit,
    _user_daily_peek,
    _user_daily_reset_in,
    _user_daily_total_exhausted,
    _user_daily_tts_exhausted,
    _user_key_for_message,
    _quota_entry,
    load_global_quota,
    save_global_quota,
)
from lumen import limits as lumen_limits
from lumen import config as lumen_config
from lumen import transport_calls as lumen_transport
from lumen import quotas as lumen_quotas

__all__ = [
    "GLOBAL_QUOTA",
    "USER_DAILY_KEY",
    "_QUOTA_CHECK_THROTTLE_SEC",
    "_mark_quota_exhausted",
    "_mark_rate_limited",
    "_maybe_alert_gemini_exhausted",
    "_image_budget_exhausted",
    "_reserve_image_neurons",
    "_release_image_neurons",
    "_image_neurons_total",
    "recover_global_quota",
    "_image_provider_block_reason",
    "_image_provider_ready",
    "_image_usage_total",
    "_note_image_budget_exhausted",
    "_note_image_rate_limited",
    "_note_image_success",
    "_record_quota_usage",
    "_record_stats_event",
    "_record_user_daily",
    "_refund_user_daily",
    "_reserve_user_daily",
    "_reset_quota_if_new_day",
    "_stats_entry",
    "_user_daily_entry",
    "_user_daily_admission_blocked",
    "_user_daily_gemini_exhausted",
    "_user_daily_limit",
    "_user_daily_peek",
    "_user_daily_reset_in",
    "_user_daily_total_exhausted",
    "_user_daily_tts_exhausted",
    "_user_key_for_message",
    "_quota_entry",
    "load_global_quota",
    "save_global_quota",
]

log = logging.getLogger("bot")

MAX_CHAT_LIMIT = 5000
_MAX_UNRESOLVED_CHAT_IDS = MAX_CHAT_LIMIT
PRUNED_CHAT_TARGET = 4500
MAX_MEDIA_RECENT_IDS = 8  # stored SEPARATELY for each chat user (see recent_media_ids: dict[user_id, deque])
# A chat has dozens of active media senders; 500 covers large groups with room
# to spare.
# Check recipient membership first, before loading or creating a chat.
MAX_MEDIA_BUCKETS_PER_CHAT = 500
# A single memory limit per chat, including group background (owner's decision 06.11.2026:
# 100 was too few; background content was flushed to zero. 200 is roughly one
# day of an active group chat.
MAX_TOTAL_MEMORY_MESSAGES = MAX_MEMORY_MESSAGES
# How many senders to remember per chat: nicknames for signatures and nickname resolution.
MAX_KNOWN_SENDERS_PER_CHAT = 500


class ChatState(TypedDict, total=False):
    # history is a single chronological log: group background, messages and bot replies.
    history: list[dict[str, Any]]
    memory_summary: str
    memory_pending: list[dict[str, Any]]
    # Memory generation: /reset during summarization must not bring old facts back.
    memory_epoch: int
    memory_enabled: bool
    recent_media_ids: dict[str, "deque[tuple[str, str]]"]
    user_names: dict[str, dict[str, str]]
    last_activity: float
    lang: str
    # Consent mirror cached from the quota maps / the restored snapshot: a quota read
    # failure must not drop an opt-out from the next chat save.
    trace_optout: float
    trace_clean_after: float

chat_state: dict[int, ChatState] = {}


_STATE_DIR = Path(os.getenv("STATE_DIR", "/app")).resolve()
try:
    _STATE_DIR.mkdir(parents=True, exist_ok=True)
except Exception as _state_dir_exc:
    log.warning('[setup] STATE_DIR %s is not writable (%s), using a private temp directory instead.', _STATE_DIR, _state_dir_exc)
    # Private subdirectory with mode 0o700: a bare gettempdir() is readable by others on the machine,
    # where the chat histories are (audit M4, 10.2026).
    _STATE_DIR = Path(tempfile.mkdtemp(prefix="lumen-state-"))
    os.chmod(_STATE_DIR, 0o700)
STATE_FILE_PATH = _STATE_DIR / "chat_state.json"
GLOBAL_QUOTA_FILE = _STATE_DIR / "global_quota.json"
# Per-chat keys instead of one blob: smaller payload and failure blast radius.
_CHATS_DIR = _STATE_DIR / "chats"
with contextlib.suppress(Exception):
    _CHATS_DIR.mkdir(parents=True, exist_ok=True)
CHAT_INDEX_KEY = "lumen:chat_index"
CHAT_INDEX_FILE = _STATE_DIR / "chat_index.json"
CHAT_REPLACEMENTS_KEY = "lumen:chat_replacements"
CHAT_REPLACEMENTS_FILE = _STATE_DIR / "chat_replacements.json"


def _storage_config() -> StorageConfig:
    return StorageConfig(
        use_upstash=lumen_config.USE_UPSTASH, upstash_url=lumen_config.UPSTASH_REDIS_REST_URL,
        upstash_token=lumen_config.UPSTASH_REDIS_REST_TOKEN, chats_dir=_CHATS_DIR,
    )


def _storage_write_text(key: str, path: Path, text: str) -> None:
    _lumen_storage_write_text(_storage_config(), key, path, text)

def _storage_read_text(key: str, path: Path) -> str | None:
    return _lumen_storage_read_text(_storage_config(), key, path)


# The startup load reads the journal, the index and one key per chat with a single attempt
# each, and the fail-closed guards never read a snapshot again: one transient failure (a 429
# inside the fan-out) froze that chat, the index or the whole state until the next redeploy.
# A few attempts with backoff absorb a blip. Retries share a budget, so a backend that is
# down rather than flaky adds seconds here, not 2.5 s per key over thousands of chats.
_STARTUP_READ_ATTEMPTS = 3
_STARTUP_READ_BACKOFF_SEC = (0.5, 2.0)
_STARTUP_READ_RETRY_BUDGET = 6
_startup_retry_sleep = time.sleep  # seam: the test suite does not wait
_startup_retry_lock = threading.Lock()
_startup_retries_left = _STARTUP_READ_RETRY_BUDGET


def _reset_startup_read_retries() -> None:
    global _startup_retries_left
    with _startup_retry_lock:
        _startup_retries_left = _STARTUP_READ_RETRY_BUDGET


def _startup_read_text(key: str, path: Path) -> str | None:
    """_storage_read_text for the startup load only: retries a transient read failure."""
    global _startup_retries_left
    attempt = 0
    while True:
        try:
            return _storage_read_text(key, path)
        except Exception:
            attempt += 1
            with _startup_retry_lock:
                retry = attempt < _STARTUP_READ_ATTEMPTS and _startup_retries_left > 0
                if retry:
                    _startup_retries_left -= 1
            if not retry:
                raise
            log.warning(
                "[state] Reading %s failed (attempt %d/%d) — retrying", key, attempt, _STARTUP_READ_ATTEMPTS,
            )
            _startup_retry_sleep(_STARTUP_READ_BACKOFF_SEC[min(attempt, len(_STARTUP_READ_BACKOFF_SEC)) - 1])

def _storage_delete_text(key: str, path: Path) -> None:
    _lumen_storage_delete_text(_storage_config(), key, path)

def _chat_storage_path(chat_id: int) -> Path:
    return _lumen_chat_storage_path(_storage_config(), chat_id)


_replacement_journal_lock = threading.Lock()
_replacement_state_lock = threading.Lock()
_replacement_generations: dict[int, str] = {}
_journal_deletion_ids: set[int] = set()
_replacement_ambiguous_clears: dict[int, str] = {}
_replacement_publication_dirty: set[int] = set()


def _replacement_journal_document(pending: dict[int, ChatJournalEntry]) -> dict[str, object]:
    serialized = {
        str(chat_id): generation if kind == "replacement" else {"kind": "delete"}
        for chat_id, (kind, generation) in pending.items()
    }
    return {"schema_version": CHAT_REPLACEMENT_SCHEMA_VERSION, "pending": serialized}


def _read_replacement_journal_unlocked(reader: Any = None) -> dict[int, ChatJournalEntry]:
    # Looked up at call time: tests patch lumen.chat_state._storage_read_text.
    raw = (reader or _storage_read_text)(CHAT_REPLACEMENTS_KEY, CHAT_REPLACEMENTS_FILE)
    if raw is None:
        return {}
    parsed = _validate_replacement_journal(json.loads(raw))
    if parsed is None:
        raise ValueError("invalid chat replacement journal")
    return parsed


def _unresolved_chat_ids_locked() -> set[int]:
    return (
        _recreated_chat_ids
        | _pending_chat_deletions
        | _deleting_chat_ids
        | _deletion_index_pending_ids
        | _journal_deletion_ids
        | set(_replacement_generations)
    )


def _reconcile_replacement_state_locked(chat_id: int) -> None:
    _replacement_generations.pop(chat_id, None)
    _journal_deletion_ids.discard(chat_id)
    _replacement_ambiguous_clears.pop(chat_id, None)
    _recreated_chat_ids.discard(chat_id)
    _deleting_chat_ids.discard(chat_id)
    if chat_id in _replacement_publication_dirty:
        _dirty_chat_ids.discard(chat_id)
    _replacement_publication_dirty.discard(chat_id)


def _load_replacement_journal() -> bool:
    """Load the journal fail-closed before any indexed snapshot can be trusted."""
    global _replacement_generations, _journal_deletion_ids, _replacement_ambiguous_clears
    with _replacement_journal_lock:
        try:
            pending = _read_replacement_journal_unlocked(_startup_read_text)
        except Exception as exc:
            with _replacement_state_lock:
                _replacement_generations = {}
                _journal_deletion_ids = set()
                _replacement_ambiguous_clears = {}
            log.warning("[state] Reading chat replacement journal failed: %s", exc)
            return False
        if len(pending) > _MAX_UNRESOLVED_CHAT_IDS:
            with _replacement_state_lock:
                _replacement_generations = {}
                _journal_deletion_ids = set()
                _replacement_ambiguous_clears = {}
            log.warning("[state] Chat replacement journal exceeds the unresolved-state cap.")
            return False
        with _replacement_state_lock:
            _replacement_generations = {
                chat_id: generation
                for chat_id, (kind, generation) in pending.items()
                if kind == "replacement" and generation is not None
            }
            _journal_deletion_ids = {
                chat_id for chat_id, (kind, _generation) in pending.items()
                if kind == "delete"
            }
            _replacement_ambiguous_clears = {}
        return True


def _ensure_replacement_generation(chat_id: int) -> str:
    """Persist the replacement intent before its snapshot and retain it across retries."""
    while True:
        with _replacement_journal_lock:
            pending = _read_replacement_journal_unlocked()
            with _replacement_state_lock:
                unresolved = _unresolved_chat_ids_locked() | set(pending)
                if len(pending) > _MAX_UNRESOLVED_CHAT_IDS or (
                    chat_id not in unresolved and len(unresolved) >= _MAX_UNRESOLVED_CHAT_IDS
                ):
                    raise RuntimeError("chat replacement journal capacity reached")
                current = _replacement_generations.get(chat_id)
                current_entry = pending.get(chat_id)
                generation = (
                    current_entry[1]
                    if current_entry is not None and current_entry[0] == "replacement"
                    else current or uuid.uuid4().hex
                )
            if current_entry != ("replacement", generation):
                pending[chat_id] = ("replacement", generation)
                _storage_write_text(
                    CHAT_REPLACEMENTS_KEY, CHAT_REPLACEMENTS_FILE,
                    json.dumps(_replacement_journal_document(pending), ensure_ascii=False),
                )
                _note_storage_write()
            with _replacement_state_lock:
                if _replacement_generations.get(chat_id) != current:
                    continue
                _replacement_generations[chat_id] = generation
                _journal_deletion_ids.discard(chat_id)
                _replacement_ambiguous_clears.pop(chat_id, None)
                return generation


def _confirm_ambiguous_replacement_clear_locked(chat_id: int, generation: str) -> bool:
    try:
        raw_index = _storage_read_text(CHAT_INDEX_KEY, CHAT_INDEX_FILE)
        parsed_index = _parse_index_document(raw_index) if raw_index is not None else None
        if parsed_index is None or chat_id not in parsed_index[0]:
            return False
        raw_snapshot = _storage_read_text(
            _chat_storage_key(chat_id), _chat_storage_path(chat_id),
        )
        if raw_snapshot is None:
            return False
        snapshot = json.loads(raw_snapshot)
        return bool(
            _validate_chat_snapshot(snapshot)
            and snapshot.get("replacement_generation") == generation
        )
    except Exception as exc:
        log.warning("[state] Confirming chat %s replacement clear failed: %s", chat_id, exc)
        return False


def _clear_replacement_journal_locked(chat_id: int, generation: str) -> bool:
    with _replacement_state_lock:
        if _replacement_generations.get(chat_id) != generation:
            return False
    pending = _read_replacement_journal_unlocked()
    if pending.get(chat_id) == ("replacement", generation):
        pending.pop(chat_id, None)
        try:
            _storage_write_text(
                CHAT_REPLACEMENTS_KEY, CHAT_REPLACEMENTS_FILE,
                json.dumps(_replacement_journal_document(pending), ensure_ascii=False),
            )
            _note_storage_write()
        except Exception:
            with _replacement_state_lock:
                if _replacement_generations.get(chat_id) == generation:
                    _replacement_ambiguous_clears[chat_id] = generation
            raise
        with _replacement_state_lock:
            if _replacement_generations.get(chat_id) != generation:
                return False
            _reconcile_replacement_state_locked(chat_id)
        return True
    if pending.get(chat_id) is not None:
        return False
    with _replacement_state_lock:
        if (
            _replacement_ambiguous_clears.get(chat_id) != generation
            or _replacement_generations.get(chat_id) != generation
        ):
            return False
    if not _confirm_ambiguous_replacement_clear_locked(chat_id, generation):
        return False
    with _replacement_state_lock:
        if (
            _replacement_ambiguous_clears.get(chat_id) != generation
            or _replacement_generations.get(chat_id) != generation
        ):
            return False
        _reconcile_replacement_state_locked(chat_id)
    return True


def _clear_replacement_journal(chat_id: int, generation: str) -> bool:
    """Clear only the generation that was actually published or deleted."""
    with _replacement_journal_lock:
        return _clear_replacement_journal_locked(chat_id, generation)


def _ensure_chat_deletion_intent(
    chat_id: int, *, generation: int, order: _StateWriteOrder,
) -> bool:
    """Persist deletion authority before removing any snapshot."""
    if _state_load_failed:
        return False
    with _replacement_journal_lock:
        pending = _read_replacement_journal_unlocked()
        with _replacement_state_lock:
            unresolved = _unresolved_chat_ids_locked() | set(pending)
            if len(pending) > _MAX_UNRESOLVED_CHAT_IDS or (
                chat_id not in unresolved and len(unresolved) >= _MAX_UNRESOLVED_CHAT_IDS
            ):
                raise RuntimeError("chat deletion journal capacity reached")
        if pending.get(chat_id) != ("delete", None):
            pending[chat_id] = ("delete", None)
            _storage_write_text(
                CHAT_REPLACEMENTS_KEY, CHAT_REPLACEMENTS_FILE,
                json.dumps(_replacement_journal_document(pending), ensure_ascii=False),
            )
            _note_storage_write()
        with _replacement_state_lock:
            if generation != order.generation or chat_id in chat_state:
                return False
            _journal_deletion_ids.add(chat_id)
            _deleting_chat_ids.add(chat_id)
            # A durable deletion intent supersedes an older replacement barrier.
            _recreated_chat_ids.discard(chat_id)
    return True


def _clear_deletion_journal_locked(chat_id: int) -> bool:
    pending = _read_replacement_journal_unlocked()
    if pending.get(chat_id) != ("delete", None):
        return False
    pending.pop(chat_id, None)
    _storage_write_text(
        CHAT_REPLACEMENTS_KEY, CHAT_REPLACEMENTS_FILE,
        json.dumps(_replacement_journal_document(pending), ensure_ascii=False),
    )
    _note_storage_write()
    with _replacement_state_lock:
        _reconcile_replacement_state_locked(chat_id)
    return True


def _finish_chat_deletions(
    chat_ids: set[int], *, generation: int | None = None,
    order: _StateWriteOrder | None = None, delete_snapshots: bool = False,
) -> set[int]:
    """Publish durable index exclusions before releasing replacement journals."""
    global _index_dirty
    if not chat_ids:
        return set()
    if _state_load_failed:
        log.warning("[state] Chat deletion index publication blocked: startup state is unreadable.")
        return set()
    with _replacement_journal_lock:
        try:
            pending = _read_replacement_journal_unlocked()
        except Exception as exc:
            log.warning("[state] Reading chat deletion journal failed: %s", exc)
            return set()
        entries = {cid: pending.get(cid) for cid in chat_ids}
        if delete_snapshots:
            try:
                for cid in sorted(chat_ids):
                    _storage_delete_text(_chat_storage_key(cid), _chat_storage_path(cid))
            except Exception as exc:
                log.warning("[state] Removing interrupted chat snapshot(s) failed: %s", exc)
                return set()
        _index_dirty = True
        started_generation = _bump_index_generation()
        try:
            payload = json.dumps(_index_document(exclude=chat_ids))
            saved = _save_chat_index_payload(payload, generation=started_generation)
        except Exception as exc:
            log.warning("[state] Publishing chat deletion index failed: %s", exc)
            return set()
        if not saved or _index_generation != started_generation:
            log.warning("[state] Chat deletion index publication failed or was superseded; keeping retry state.")
            return set()
        if order is not None and generation != order.generation:
            return set()
        completed: set[int] = set()
        for cid in sorted(chat_ids):
            entry = entries[cid]
            if entry is not None and entry[0] == "delete":
                try:
                    cleared = _clear_deletion_journal_locked(cid)
                except Exception as exc:
                    log.warning("[state] Chat %s was deleted but its deletion journal could not be cleared: %s", cid, exc)
                    continue
                if not cleared:
                    log.warning("[state] Chat %s was deleted but its deletion journal could not be cleared.", cid)
                    continue
            elif entry is not None:
                try:
                    cleared = _clear_replacement_journal_locked(cid, entry[1] or "")
                except Exception as exc:
                    log.warning("[state] Chat %s was deleted but its replacement journal could not be cleared: %s", cid, exc)
                    continue
                if not cleared:
                    log.warning("[state] Chat %s was deleted but its replacement journal could not be cleared.", cid)
                    continue
            else:
                with _replacement_state_lock:
                    current = _replacement_generations.get(cid)
                    if cid in chat_state or (
                        current is not None
                        and current != _replacement_ambiguous_clears.get(cid)
                    ):
                        continue
                    _reconcile_replacement_state_locked(cid)
            with _replacement_state_lock:
                if order is not None and (
                    generation != order.generation or cid in _recreated_chat_ids
                ):
                    continue
                _pending_chat_deletions.discard(cid)
                _index_extra_ids.discard(cid)
                _legacy_migration_pending_ids.discard(cid)
                _deletion_index_pending_ids.discard(cid)
            completed.add(cid)
        return completed


def _finish_chat_deletion(
    chat_id: int, *, generation: int | None = None,
    order: _StateWriteOrder | None = None,
) -> bool:
    """Keep the recreation barrier if durable deletion cannot clear its journal."""
    return _finish_chat_deletions(
        {chat_id}, generation=generation, order=order,
    ) == {chat_id}


def _finish_interrupted_chat_deletions(chat_ids: set[int]) -> None:
    """Finalize journaled missing snapshots, or retain them for a storage retry."""
    if not chat_ids:
        return
    with _replacement_state_lock:
        _deletion_index_pending_ids.update(chat_ids)
    completed = _finish_chat_deletions(chat_ids, delete_snapshots=True)
    with _replacement_state_lock:
        _legacy_migration_pending_ids.difference_update(chat_ids)
        _pending_chat_deletions.difference_update(completed)
        _pending_chat_deletions.update(chat_ids - completed)
    if completed:
        log.info("[state] Finalized %d interrupted chat deletion(s).", len(completed))
    if completed != chat_ids:
        log.warning("[state] Keeping %d interrupted chat deletion(s) queued for retry.", len(chat_ids - completed))


# Time of the last successful write for /stats: the duplicate in GLOBAL_QUOTA survives
# restart; otherwise, after a restart it showed "there were no records" despite live data.
_LAST_STORAGE_WRITE_TS: float | None = None


def _note_storage_write() -> None:
    """Records a successful write (see above). Call only on success."""
    global _LAST_STORAGE_WRITE_TS
    _LAST_STORAGE_WRITE_TS = time.time()
    try:
        GLOBAL_QUOTA["last_storage_write_ts"] = _LAST_STORAGE_WRITE_TS
    except Exception:
        pass


def _last_storage_write_ts() -> float | None:
    """When storage last accepted a write; None means it never has."""
    if _LAST_STORAGE_WRITE_TS is not None:
        return _LAST_STORAGE_WRITE_TS
    try:
        ts = GLOBAL_QUOTA.get("last_storage_write_ts")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
            return float(ts)
    except Exception:
        pass
    return None


# Put the real code here, not wrappers over storage; otherwise tests could not intercept calls through bot._storage_*.
def _save_chat_to_storage(chat_id: int, state: dict[str, Any]) -> bool:
    """True/False for retrying the flash: previously, a failure silently lost history until restart."""
    if _state_load_failed:
        # Index not read: we do not know which chats already exist remotely. While the flag
        # is set, do not write to any chat — otherwise the first message to an old chat overwrites
        # history earlier than a retry lists ids (the third pass on 16.11.2026).
        log.debug("[state] Skip chat %s shutdown save: chat index unreadable.", chat_id)
        return False
    if chat_id in _chat_snapshot_unloaded:
        # The same protective skip as in the async flush: the shutdown path on HF Space
        # runs on almost every restart (run-2 audit, review 08.11.2026).
        log.debug("[state] Skip chat %s shutdown save: remote snapshot was never restored.", chat_id)
        return False
    try:
        # Round 19 (R-F2, critic B): the same contract as for the quota record. Dumps with NaN writes
        # a literal that the next load rejects, and the chat goes into _chat_snapshot_unloaded
        # until restart. Rejecting the write is cheaper than corrupting the snapshot.
        optout, clean_after = _chat_consent_mirror(chat_id, state)
        payload = json.dumps(
            _serialize_chat_state(state, trace_optout=optout, trace_clean_after=clean_after),
            ensure_ascii=False, allow_nan=False,
        )
        _order, generation = _reserve_state_write(chat_id)
        saved = _save_chat_payload(chat_id, payload, generation=generation, order=_order)
        if saved is not True:
            # The locked writer keeps its failure at DEBUG (the periodic flush
            # summarises throttled); this synchronous caller is the shutdown
            # path, where a lost save has no next cycle — warn here.
            log.warning("[state] Saving chat %s failed, keeping it queued.", chat_id)
        return saved
    except Exception as exc:
        log.warning("[state] Saving chat %s failed: %s", chat_id, exc)
        return False

def _delete_chat_storage(
    chat_id: int, *, generation: int | None = None,
    order: _StateWriteOrder | None = None,
) -> bool:
    """As above: undeleted items return to the queue, otherwise orphaned keys remain forever."""
    if chat_id in _legacy_migration_pending_ids:
        log.warning('[state] Skip deleting chat %s: legacy migration is not complete.', chat_id)
        return False
    if generation is None:
        order, generation = _reserve_state_write(chat_id)
    elif order is None:
        order = _state_write_order(chat_id)
    with order.lock:
        if generation != order.generation:
            # No deletion happened. Retry so a later prune cannot orphan the newer key.
            return False
        try:
            if not _ensure_chat_deletion_intent(chat_id, generation=generation, order=order):
                return False
            _storage_delete_text(_chat_storage_key(chat_id), _chat_storage_path(chat_id))
            _note_storage_write()
            with _replacement_state_lock:
                if (
                    generation != order.generation
                    or chat_id in _recreated_chat_ids
                    or chat_id in chat_state
                ):
                    return False
                _deletion_index_pending_ids.add(chat_id)
            if generation != order.generation:
                return False
            return _finish_chat_deletion(chat_id, generation=generation, order=order)
        except Exception as exc:
            # DEBUG: every caller summarises the failure itself (periodic
            # flush throttled, shutdown per chat) — a warning here repeats
            # per chat per cycle during a storage outage.
            log.debug("[state] Deleting chat %s failed (%s)", chat_id, type(exc).__name__)
            return False

# schema_version is groundwork for the next migration (if version < N); old records = v0 with no behavior change.

def _split_legacy_ctx_line(line: str) -> tuple[str | None, str]:
    """Old background line "Display: text" → (display, text); without the marker — the entire text."""
    head, sep, tail = line.partition(": ")
    if sep and head and len(head) <= 80 and "\n" not in head:
        return head.strip(), tail.strip()
    return None, line.strip()


def _restore_single_chat(cid: int, s: dict[str, Any]) -> None:
    """Expands a serialized snapshot of one chat (see _serialize_chat_state) back into chat_state[cid]: shared logic between the new per-chat read format and the one-time migration from the old shared blob (see load_state_from_disk).

Legacy model fields are ignored: routing is automatic; schema is only a placeholder for now."""
    # Lone surrogates from an edited or provider-written backup would break every later
    # UTF-8 write of this chat; they carry no information, so drop them before restoring.
    s = _drop_surrogates_deep(s)
    # Freeze a chat only for deletion: a load failure must not cause partial
    #     history to be overwritten; preserve the warning.
    if not isinstance(s, dict):
        log.warning('[state] Skip chat %s: snapshot is not a dict', cid)
        return
    schema_version = s.get("schema_version", 0)
    log.debug('[state] Restoring chat %s (schema_version=%s)', cid, schema_version)
    legacy_schema = type(schema_version) is int and schema_version in (0, 1)
    if not _has_finite_json_numbers(s):
        raise ValueError("invalid chat snapshot: non-finite number")
    if not legacy_schema:
        # Versions 0 and 1 used the legacy field set. Current snapshots are a
        # strict contract; silent normalization could publish a partial backup.
        if (not _is_json_integer(schema_version)
                or schema_version != CHAT_STATE_SCHEMA_VERSION
                or not _validate_chat_snapshot(s, expected_version=CHAT_STATE_SCHEMA_VERSION)):
            raise ValueError("invalid current chat snapshot")
    raw_media = s.get("recent_media_ids", {})
    if isinstance(raw_media, dict):
        media_buckets: dict[str, Any] = {}
        for uid, items in raw_media.items():
            # A string instead of a list produced a deque of characters — discard such a bucket.
            if not isinstance(items, list):
                continue
            clean = [
                tuple(it) if isinstance(it, list) else it
                for it in items
                if isinstance(it, (list, tuple)) and len(it) == 2
                and isinstance(it[0], str) and isinstance(it[1], str)
            ]
            media_buckets[str(uid)] = deque(clean, maxlen=MAX_MEDIA_RECENT_IDS)
        if len(media_buckets) > MAX_MEDIA_BUCKETS_PER_CHAT:
            # A snapshot older than the fix may have accumulated extras — retain the tail; new entries are evicted in _save_media_to_history.
            media_buckets = dict(list(media_buckets.items())[-MAX_MEDIA_BUCKETS_PER_CHAT:])
    else:
        # Old format (a flat list for the entire chat) — do not migrate its contents,
        # just start from clean state; new records will populate it on their own.
        media_buckets = {}
    if "history" in s:
        raw_history = s.get("history")
        if raw_history is None:
            history = []
        elif not isinstance(raw_history, list):
            # list("string") produced a list of characters and re-saved garbage; skip the write.
            log.warning('[state] Skip chat %s: history is not a list', cid)
            return
        else:
            history = list(raw_history)
    else:
        # Migration from the old split memory format: concatenate both histories.
        # The exact order can no longer be restored; the fact of the history matters more.
        raw_gem = s.get("gemini_history")
        raw_or = s.get("or_history")
        if raw_gem is not None and not isinstance(raw_gem, list):
            log.warning('[state] Skip chat %s: gemini_history is not a list', cid)
            return
        if raw_or is not None and not isinstance(raw_or, list):
            log.warning('[state] Skip chat %s: or_history is not a list', cid)
            return
        # Do not trim old messages here: the overall limit and summary queue handle that below.
        history = list(raw_gem or []) + list(raw_or or [])
    # Old background (ctx) is no longer separate storage: merge it into the common log
    # at the end. The exact order between old formats cannot be reconstructed, but the
    #     facts are intact.
    raw_ctx = s.get("ctx")
    if isinstance(raw_ctx, list):
        for line in raw_ctx[:MAX_TOTAL_MEMORY_MESSAGES]:
            if not isinstance(line, str) or not line.strip():
                continue
            ctx_sender, ctx_text = _split_legacy_ctx_line(line)
            entry: dict[str, Any] = {"role": "user", "content": ctx_text, "addressed": False}
            if ctx_sender:
                entry["sender"] = ctx_sender
            history.append(entry)
    # Round 26 (critics C8/C9): the role "model" passes the v2 validator
    # (lumen/state_storage.py:280) and in the payload builder is read as a user turn -
    # the provider gets a fabricated message. Normalization is idempotent for clean
    # records, so we call it for any schema, not just legacy v0/v1.
    history = _normalize_legacy_history(history)
    raw_summary = s.get("memory_summary")
    summary = raw_summary.strip()[:8000] if isinstance(raw_summary, str) else ""
    raw_pending = s.get("memory_pending")
    pending = (
        [item for item in raw_pending if isinstance(item, dict)][-MAX_MEMORY_PENDING:]
        if isinstance(raw_pending, list) else []
    )
    memory_enabled = s.get("memory_enabled", True) is not False
    # Reading/updating counters is also a write: merging must include those chats,
    #     not just add ours.
    if len(history) > MAX_TOTAL_MEMORY_MESSAGES:
        if memory_enabled:
            pending = (pending + history[:-MEMORY_KEEP_MESSAGES])[-MAX_MEMORY_PENDING:]
        del history[:-MEMORY_KEEP_MESSAGES]
    chat_state[cid] = {
        "history": history,
        "memory_summary": summary,
        "memory_pending": pending,
        "recent_media_ids": media_buckets,
        "user_names": _restore_user_names(s.get("user_names")),
        # Wall clock, not monotonic: the latter resets on restart and made all
        # chats as “active” in /stats. Snapshots without a marker get 0: such a chat is inactive.
        "last_activity": _restore_last_activity(s),
        # The language survives a restart: the serializer writes it, and restoration
        # previously lost (production bug: the language reset on every deploy).
        "lang": normalize_lang(s.get("lang")),
        "memory_enabled": memory_enabled,
        # The language survives restart for the same reason; old snapshots without the field give False,
        # and a fully completed turn resets the flag even before the snapshot is written (r33A).
        "interrupted": bool(s.get("interrupted", False)),
        # Context for image editing/regeneration (the serializer writes it; old snapshots get nothing).
        "last_drawn_message_id": _restore_int_field(s, "last_drawn_message_id"),
        "last_drawn_at": _restore_last_drawn_at(s),
        "last_drawn_user": _restore_int_field(s, "last_drawn_user"),
        "last_draw_prompt": s.get("last_draw_prompt")[:600] if isinstance(s.get("last_draw_prompt"), str) else "",
        "last_drawn_file_id": s.get("last_drawn_file_id") if isinstance(s.get("last_drawn_file_id"), str) else "",
        "last_drawn_file_mime": s.get("last_drawn_file_mime") if isinstance(s.get("last_drawn_file_mime"), str) else "",
        "draw_versions": _restore_draw_versions(s.get("draw_versions")),
        "draw_redo": _restore_draw_versions(s.get("draw_redo")),
    }
    _merge_chat_consent_from_snapshot(cid, s)


def _normalize_legacy_history(raw_history: list[Any]) -> list[dict[str, Any]]:
    """Legacy v0/v1 wrote raw provider objects into content and non-lists into media:
    old appends did not normalize the shape to the contract (round 19). Such a snapshot crashed
    history readers on the very first message, and the next write turned it into
    invalid v2 -> chat quarantine and 503 on /export_state for the whole instance.
    A legacy record is copied: the same object is returned only to a record with an already prepared
    media list, a text field, and a role from the contract; there is no silent loss of text."""
    out: list[dict[str, Any]] = []
    dropped = 0
    for item in raw_history:
        if not isinstance(item, dict):
            dropped += 1
            continue
        role = item.get("role")
        # The format is not in the snapshot contract: such a role must not be passed to the model.
        if not isinstance(role, str) or role not in ("user", "assistant", "model"):
            dropped += 1
            continue
        media = item.get("media")
        # A record without a media key is the shape append_user produces: it is
        # already clean. Copying it stripped the whitespace of every restored
        # message on every restore (audit 16.12.2026).
        valid_media = media is None or (isinstance(media, list) and all(
            isinstance(ref, dict)
            and isinstance(ref.get("file_id"), str)
            and (("mime" not in ref) or isinstance(ref.get("mime"), str))
            for ref in media
        ))
        clean_text_fields = (
            isinstance(item.get("content"), str)
            and (("text" not in item) or isinstance(item.get("text"), str))
        )
        if clean_text_fields and valid_media and role != "model":
            out.append(item)
            continue
        entry = dict(item)
        if role == "model":
            entry["role"] = "assistant"
        text = entry_plain_text(entry)
        if not text and isinstance(entry.get("content"), list):
            # Round 23 (panel W-B F1 + critic Z1): chunks {"type": "text", "text": "..."} were
            # read by neither entry_plain_text nor format_entry, and the reply landed empty.
            chunks = []
            for part in entry["content"]:
                if isinstance(part, str):
                    chunks.append(part)
                elif isinstance(part, dict):
                    value = part.get("text")
                    if isinstance(value, str):
                        chunks.append(value)
            text = "".join(chunks).strip()
        # Round 28 (panel B2 + critic V1): the {"role", "text"} record is accepted
        # by the contract, but context builders read only content - without this
        # assignment, the restored reply vanished from context silently.
        entry["content"] = text
        if "text" in entry:
            entry["text"] = text
        if isinstance(media, list):
            clean_media = [
                dict(ref) for ref in media
                if isinstance(ref, dict)
                and isinstance(ref.get("file_id"), str)
                and (("mime" not in ref) or isinstance(ref.get("mime"), str))
            ]
            if clean_media:
                entry["media"] = clean_media
            else:
                entry.pop("media", None)
        else:
            # The recent_media reader turned non-list media into a TypeError.
            entry.pop("media", None)
        out.append(entry)
    if dropped:
        # No user text: counter only (logging policy).
        log.warning("[state] Legacy history: dropped %s entries outside contract", dropped)
    return out


def _restore_draw_versions(raw: Any) -> list[dict[str, Any]]:
    """Image versions after a restart: dictionaries with file_id, at most five, with the description truncated like last_draw_prompt (review 10.11.2026)."""
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw[-5:]:
        if not isinstance(item, dict) or not isinstance(item.get("file_id"), str):
            continue
        version = dict(item)
        if "prompt" in version:
            if isinstance(version.get("prompt"), str):
                version["prompt"] = version["prompt"][:600]
            else:
                version.pop("prompt", None)
        out.append(version)
    return out


def _restore_last_drawn_at(s: dict[str, Any]) -> float:
    """Time of the last generation from the snapshot; 0 for old snapshots (no context)."""
    raw = s.get("last_drawn_at")
    if isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)) and raw > 0:
        return float(raw)
    return 0.0


def _restore_int_field(s: dict[str, Any], key: str) -> int | None:
    """An integer from the snapshot: bool is also an int in Python, and garbage in the id field
    turned every "Show another option" tap into a permanent refusal (review 10.11.2026)."""
    raw = s.get(key)
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and math.isfinite(raw) and raw.is_integer():
        return int(raw)
    return None


def _restore_last_activity(s: dict[str, Any]) -> float:
    """A mark from the snapshot, or 0 for old records without one (see above)."""
    raw = s.get("last_activity")
    if isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)) and raw > 0:
        return float(raw)
    return 0.0


def _sender_display(username: str | None, first_name: str | None) -> str:
    """Display name: @username, with first_name in parentheses if they differ."""
    clean_username = username.strip().lstrip("@") if isinstance(username, str) else ""
    clean_first = first_name.strip()[:64] if isinstance(first_name, str) and first_name.strip() else ""
    if clean_username:
        if clean_first and clean_first.lower() != clean_username.lower():
            return f"@{clean_username} ({clean_first})"
        return "@" + clean_username
    if clean_first:
        return clean_first
    return "User"


def _note_sender(state: dict[str, Any], user_id: int | None, username: str | None, first_name: str | None) -> str:
    """Remembers the sender in state[user_names] and returns the display name."""
    try:
        if user_id is None:
            return _sender_display(username, first_name)
        bucket = state.get("user_names")
        if not isinstance(bucket, dict):
            bucket = {}
            state["user_names"] = bucket
        key = str(user_id)
        entry = bucket.get(key)
        if not isinstance(entry, dict):
            entry = {}
            bucket[key] = entry
        if isinstance(username, str) and username.strip():
            entry["username"] = username.strip().lstrip("@")[:64]
        if isinstance(first_name, str) and first_name.strip():
            entry["first_name"] = first_name.strip()[:64]
        if len(bucket) > MAX_KNOWN_SENDERS_PER_CHAT:
            # Evict the oldest: the dictionary is insertion-ordered.
            for old_key in list(bucket.keys())[:len(bucket) - MAX_KNOWN_SENDERS_PER_CHAT]:
                bucket.pop(old_key, None)
        display = _sender_display(username, first_name)
        # Two people may share one first_name and have no @username at all: one label for both
        # is how the model merged their facts and answered the wrong person (02.12.2026).
        rivals = [other_key for other_key, other in bucket.items()
                  if other_key != key and isinstance(other, dict)
                  and _sender_display(other.get("username"), other.get("first_name")) == display]
        if rivals:
            # The suffix has to separate them even when the short ids match, so it grows.
            suffix = key[-4:]
            if any(other_key.endswith(suffix) for other_key in rivals):
                suffix = key
            display = f"{display}#{suffix}"
        return display
    except Exception:
        pass
    return _sender_display(username, first_name)


def _restore_user_names(raw: Any) -> dict[str, dict[str, str]]:
    """Sender dictionary from a snapshot; discard garbage."""
    clean: dict[str, dict[str, str]] = {}
    if not isinstance(raw, dict):
        return clean
    for uid, entry in list(raw.items())[:MAX_KNOWN_SENDERS_PER_CHAT]:
        try:
            key = str(int(uid))
        except (TypeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        item: dict[str, str] = {}
        for field in ("username", "first_name"):
            val = entry.get(field)
            if isinstance(val, str) and val.strip():
                item[field] = val.strip()[:64]
        if item:
            clean[key] = item
    return clean


def _resolve_nick(state: dict[str, Any], nick: str) -> str | None:
    """Nickname to display name: searches username and first_name case-insensitively.

Checks both directions: "blin" matches "Blinchik", and "blinchika" also matches "Blinchik" (inflections in natural speech). Short matches are discarded; otherwise two-letter fragments would create noise on every message."""
    try:
        needle = (nick or "").strip().lstrip("@").lower()
        if len(needle) < 3:
            return None
        bucket = state.get("user_names") or {}
        if not isinstance(bucket, dict):
            return None
        matched: list[str] = []
        for entry in bucket.values():
            if not isinstance(entry, dict):
                continue
            for field in ("username", "first_name"):
                val = entry.get(field)
                if not isinstance(val, str):
                    continue
                low = val.lower()
                if needle in low or (len(low) >= 4 and low in needle):
                    matched.append(_sender_display(entry.get("username"), entry.get("first_name")))
                    break
        # Two people can answer to one nickname: naming the first of them is how the hint
        # sent the answer to the wrong person (group, 02.12.2026).
        if len(matched) == 1:
            return matched[0]
    except Exception:
        pass
    return None


def _parse_index_document(raw: str) -> tuple[list[int], set[int]] | None:
    """Read both the completed index format and the migration-pending extension."""
    try:
        parsed = json.loads(raw)
    except Exception:
        return None
    if isinstance(parsed, list):
        raw_ids = parsed
        raw_pending: list[object] = []
    elif isinstance(parsed, dict):
        raw_ids = parsed.get("ids")
        raw_pending = parsed.get("legacy_pending", [])
        if not isinstance(raw_ids, list) or not isinstance(raw_pending, list):
            return None
    else:
        return None
    ids: list[int] = []
    for value in raw_ids:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        ids.append(value)
    pending: set[int] = set()
    for value in raw_pending:
        # This extension is an authority boundary: coercing 991001.9 or "991001"
        # could make stale legacy data authoritative for a different, deleted chat.
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        pending.add(value)
    if not pending.issubset(ids):
        return None
    return ids, pending


def _index_ids_unlocked(
    *, include_recreated: set[int] | None = None,
    exclude: set[int] | None = None,
) -> list[int]:
    # A pruned chat leaves memory before its remote key is deleted. Keep it discoverable
    # until deletion succeeds so a transient failure cannot orphan the stored snapshot.
    # A recreated chat is different: its old remote snapshot must stay undiscoverable
    # until the replacement snapshot is durable, or a failed first save resurrects it.
    return sorted(
        (
            (set(chat_state.keys())
             | _index_extra_ids
             | _pending_chat_deletions
             | _deleting_chat_ids
             | _legacy_migration_pending_ids)
            - _recreated_chat_ids
            | (include_recreated or set())
        )
        - (exclude or set())
        - _deletion_index_pending_ids
    )


def _index_ids(
    *, include_recreated: set[int] | None = None,
    exclude: set[int] | None = None,
) -> list[int]:
    with _replacement_state_lock:
        return _index_ids_unlocked(include_recreated=include_recreated, exclude=exclude)


def _index_document(
    pending: set[int] | None = None, *, include_recreated: set[int] | None = None,
    exclude: set[int] | None = None,
) -> list[int] | dict[str, object]:
    """Pending migration IDs share the index's atomic write and generation fence."""
    with _replacement_state_lock:
        migration_pending = set(_legacy_migration_pending_ids if pending is None else pending)
        migration_pending -= _deletion_index_pending_ids
        # The parser treats "legacy_pending is a subset of ids" as an authority
        # boundary and rejects the whole index otherwise (all chats unloadable on
        # the next start). A recreated chat is excluded from ids until its
        # replacement is published, so it cannot stay listed as legacy-pending.
        migration_pending -= _recreated_chat_ids - set(include_recreated or ())
        if exclude:
            migration_pending -= exclude
        ids = _index_ids_unlocked(include_recreated=include_recreated, exclude=exclude)
    if migration_pending:
        return {"ids": ids, "legacy_pending": sorted(migration_pending)}
    return ids


def _fetch_index_ids(*, migration_pending: set[int] | None = None) -> set[int] | None:
    """Throttles and reads the remote index WITHOUT mutating shared sets.

Called from to_thread: the previous version changed _index_extra_ids and _chat_snapshot_unloaded directly in a worker thread, and the window between update and clear removed protection from a chat created in the meantime (review 17.11.2026)."""
    global _state_load_failed, _index_retry_last_ts
    if not _state_load_failed:
        return set()
    now = time.monotonic()
    # Zero means "not tried yet": on a fresh runner, monotonic() is under a minute.
    if _index_retry_last_ts and now - _index_retry_last_ts < _INDEX_RETRY_SEC:
        return None
    _index_retry_last_ts = now
    try:
        raw = _storage_read_text(CHAT_INDEX_KEY, CHAT_INDEX_FILE)
    except Exception as exc:
        log.warning('[state] Chat index retry failed: %s', exc)
        return None
    if raw is None:
        # None means both "there is no key" and "the gateway returned no result". An empty index
        # must not be counted this way (audit 16.11.2026).
        log.warning('[state] Chat index retry returned no body — keeping the write guard.')
        return None
    parsed = _parse_index_document(raw)
    if parsed is None:
        _state_load_failed = True
        log.warning('[state] Chat index is invalid — keeping the write guard.')
        return None
    ids, pending = parsed
    if migration_pending is not None:
        migration_pending.update(pending)
    return set(ids)


def _apply_recovered_ids(ids: set[int], migration_pending: set[int] | None = None) -> bool:
    """Merge the read index with memory — from the loop thread only."""
    global _state_load_failed
    if _replacement_journal_load_failed:
        # DEBUG: callers report the False result (periodic flush throttled,
        # shutdown warns when it skips the index save).
        log.debug('[state] Chat index recovery blocked: replacement journal is unreadable.')
        return False
    # Do not resurrect evicted or deleted ids (second audit pass 16.11.2026).
    ids = {cid for cid in ids if cid not in _pending_chat_deletions and cid not in _deleted_chat_ids}
    recovered_pending = (
        (set(migration_pending or ()) | _legacy_migration_pending_ids)
        - _pending_chat_deletions - _deleted_chat_ids
    )
    _legacy_migration_pending_ids.clear()
    _legacy_migration_pending_ids.update(recovered_pending)
    _index_extra_ids.update(ids)
    # Freeze only those whose snapshot was not read (not in memory).
    _chat_snapshot_unloaded.update(cid for cid in ids if cid not in chat_state)
    # Pending migration snapshots were not read on this path; legacy is not
    # authoritative enough to overwrite whatever per-chat copy may already exist.
    _chat_snapshot_unloaded.update(recovered_pending)
    # Freeze only outage-created chats that actually exist remotely. An ID proven
    # absent is new and must remain writable after its index entry is published.
    existing_outage_chats = _created_during_outage & ids
    _chat_snapshot_unloaded.update(existing_outage_chats)
    # A recovered remote snapshot proves this is an existing chat: remove only the
    # replacement barrier while preserving the freeze and dirty queue.
    with _replacement_state_lock:
        _recreated_chat_ids.difference_update(existing_outage_chats)
        for cid in existing_outage_chats:
            _replacement_generations.pop(cid, None)
    _created_during_outage.clear()
    _state_load_failed = False
    log.info('[state] Chat index recovered after the startup failure: %d remote id(s) merged.', len(ids))
    return True


def _recover_index_ids() -> bool:
    """Synchronous path (shutdown): reading + merging in one thread."""
    if not _state_load_failed:
        return True
    migration_pending: set[int] = set()
    ids = _fetch_index_ids(migration_pending=migration_pending)
    if ids is None:
        return False
    return _apply_recovered_ids(ids, migration_pending)


def _save_chat_index() -> bool:
    """True/False for retry in _flush_state_now: failure was previously lost silently (audit A5-1)."""
    try:
        return _save_chat_index_payload(json.dumps(_index_document()), generation=_index_generation)
    except Exception as exc:
        log.warning("[state] Saving chat index failed: %s", exc)
        return False

def _save_chat_index_payload(payload: str, *, generation: int | None = None) -> bool:
    """Write one index snapshot; a cancelled flush's late worker cannot replace a newer index."""
    with _index_write_lock:
        if generation is not None and generation != _index_generation:
            return False
        try:
            _storage_write_text(CHAT_INDEX_KEY, CHAT_INDEX_FILE, payload)
            _note_storage_write()
            return True
        except Exception as exc:
            # DEBUG: callers log the False result (periodic flush throttled,
            # deletion/migration publishers and shutdown warn per operation).
            log.debug("[state] Saving chat index failed (%s)", type(exc).__name__)
            return False


def _publish_recreated_chats(saved_ids: set[int]) -> bool:
    """Publish durable replacements, then clear their journals and barriers."""
    global _index_dirty
    with _replacement_state_lock:
        candidates = saved_ids & _recreated_chat_ids & set(chat_state)
        candidates -= _pending_chat_deletions | _deleted_chat_ids
    if not candidates:
        return True
    try:
        with _replacement_journal_lock:
            pending = _read_replacement_journal_unlocked()
        with _replacement_state_lock:
            generations: dict[int, str] = {}
            for cid in candidates:
                entry = pending.get(cid)
                generation = (
                    entry[1]
                    if entry is not None and entry[0] == "replacement"
                    else None
                )
                current = _replacement_generations.get(cid)
                if generation is None and current == _replacement_ambiguous_clears.get(cid):
                    generation = current
                generations[cid] = generation
        if any(not generation for generation in generations.values()):
            log.warning("[state] Replacement journal is missing a saved chat; keeping barriers.")
            return False
        _index_dirty = True
        started_generation = _bump_index_generation()
        document = _index_document(include_recreated=candidates)
        payload = json.dumps(document)
        # Snapshot the gate at build time: only ids actually stored below may
        # leave _unindexed_chat_ids (mirrors the flush index branch). Ids
        # added after the build, and recreated chats excluded from the
        # document, stay gated until a later index write includes them.
        published_ids = set(document["ids"] if isinstance(document, dict) else document)
        unindexed_at_build = set(_unindexed_chat_ids)
        if not _save_chat_index_payload(payload, generation=started_generation):
            log.warning("[state] Republishing recreated chat(s) failed, keeping index dirty.")
            return False
        if _index_generation != started_generation:
            return False
        for cid, generation in generations.items():
            if not _clear_replacement_journal(cid, generation):
                log.warning("[state] Clearing replacement journal for chat %s failed.", cid)
        if _index_generation != started_generation:
            return False
        with _replacement_state_lock:
            _unindexed_chat_ids.difference_update(published_ids & unindexed_at_build)
            _index_dirty = bool(candidates & _recreated_chat_ids)
        return not _index_dirty
    except Exception as exc:
        log.warning("[state] Publishing recreated chat(s) failed: %s", exc)
        return False

async def _persist_migration_progress(saved_ids: set[int]) -> bool:
    """Publish snapshot completion before allowing legacy-backed chats to be deleted.

    False means the completion index was not stored (the chats stay queued):
    the periodic flush counts it in its throttled summary, so the failure
    itself stays at DEBUG here instead of repeating every cycle."""
    global _index_dirty
    completed = _legacy_migration_pending_ids & saved_ids
    if not completed:
        return True
    remaining = _legacy_migration_pending_ids - completed
    # Clear only IDs that have not been mutated again since their snapshot write.
    # A newer dirty mark must survive both the await and successful completion.
    newer_dirty = completed & _dirty_chat_ids
    _dirty_chat_ids.difference_update(completed - newer_dirty)
    _index_dirty = True
    started_generation = _bump_index_generation()
    payload = json.dumps(_index_document(remaining))
    try:
        saved = await asyncio.to_thread(
            _save_chat_index_payload, payload, generation=started_generation
        )
    except asyncio.CancelledError:
        _dirty_chat_ids.update(completed)
        raise
    if saved and _index_generation == started_generation:
        _legacy_migration_pending_ids.clear()
        _legacy_migration_pending_ids.update(remaining)
        _index_dirty = False
        return True
    _dirty_chat_ids.update(completed)
    log.debug('[state] Legacy migration completion write failed; keeping deletion blocked.')
    return False


def _persist_migration_progress_sync(saved_ids: set[int]) -> None:
    """Synchronous shutdown counterpart of _persist_migration_progress."""
    global _index_dirty
    completed = _legacy_migration_pending_ids & saved_ids
    if not completed:
        return
    remaining = _legacy_migration_pending_ids - completed
    _dirty_chat_ids.difference_update(completed)
    _index_dirty = True
    started_generation = _bump_index_generation()
    saved = _save_chat_index_payload(
        json.dumps(_index_document(remaining)), generation=started_generation
    )
    if saved and _index_generation == started_generation:
        _legacy_migration_pending_ids.clear()
        _legacy_migration_pending_ids.update(remaining)
        _index_dirty = False
    else:
        _dirty_chat_ids.update(completed)
        log.warning('[state] Legacy migration completion write failed; keeping deletion blocked.')


def _save_quota_payload(payload: str, *, generation: int | None = None) -> bool | None:
    """Write one quota snapshot unless a newer mutation already invalidated it.

    Returns None for a superseded write (different from a storage failure), so a
    consent caller can retry with the newer state instead of reporting an error."""
    with _quota_write_lock:
        if generation is not None and generation != _quota_generation:
            return None
        try:
            _storage_write_text("lumen:global_quota", GLOBAL_QUOTA_FILE, payload)
            _note_storage_write()
            _consent_save_pending.clear()
            return True
        except Exception as exc:
            # DEBUG: the periodic flush counts it in the throttled summary;
            # the consent caller reports saved=False to the user.
            log.debug("[quota] Failed to save global quota (%s)", type(exc).__name__)
            return False

# Previously, save_state_to_disk()/save_global_quota() ran synchronously on almost every
# message. The hot path now only marks the specific chat dirty; background coroutines
# write changed chats once per FLUSH_INTERVAL_SEC. Dumping the entire state on every
# message stalled the loop for all chats at once.
_dirty_chat_ids: set[int] = set()
# Legacy chat keys stay unwritten until their discovery index entry is durable.
_unindexed_chat_ids: set[int] = set()
# IDs whose per-chat snapshots still depend on the retained legacy blob.
_legacy_migration_pending_ids: set[int] = set()
_pending_chat_deletions: set[int] = set()
# New and recreated chats stay undiscoverable until their replacement snapshot,
# index and journal commit; otherwise a failed first save leaves an orphaned ID.
_recreated_chat_ids: set[int] = set()
# This completeness marker covers in-flight deletions and replacement recovery.
# Backups must refuse windows with partial memory; unsaved new chats are already complete.
_deleting_chat_ids: set[int] = set()
# A missing snapshot must not be rediscovered by another index writer before its
# durable exclusion and journal clearance finish.
_deletion_index_pending_ids: set[int] = set()
_index_dirty = False
_quota_dirty = False
# Mutation generations guard the race "payload built — write pending — state
# changed”: the flush resets the flag only if the generation has not increased during
# record, otherwise the change would be lost before the next mutation.
_index_generation = 0


def _bump_index_generation() -> int:
    """Increment and return the index generation under one lock.

    `+=` on a global int is load/add/store: the event loop and an executor thread can
    interleave and lose one increment, after which the fence in _save_chat_index_payload
    cannot tell an older payload from a newer one (audit 08.12.2026). The lock is a leaf:
    it never wraps I/O or another lock."""
    global _index_generation
    with _index_meta_lock:
        _index_generation += 1
        return _index_generation
# periodic and shutdown index writes share one lock; a cancelled to_thread worker
# otherwise can commit its older payload after the final flush.
_index_write_lock = threading.Lock()
# Guards _index_generation increments: the event loop and executor threads both bump it,
# and a lost increment lets the index fence accept an older payload (audit 08.12.2026).
_index_meta_lock = threading.Lock()
_quota_write_lock = threading.Lock()
# Guards _quota_generation and its dirty fences: marks come from the load thread, fences
# from the event loop and executor threads (audit 08.12.2026).
_quota_meta_lock = threading.Lock()
_quota_generation = 0


def _bump_quota_generation() -> int:
    """Increment and return the quota generation under the same leaf lock as its fences."""
    global _quota_generation
    with _quota_meta_lock:
        _quota_generation += 1
        return _quota_generation



# Startup load failure: while this is set, do not overwrite the index or quota,
# otherwise the first flush would overwrite good remote data with an empty
# snapshot (audit A5-2).
_state_load_failed = False
# True while load_state_from_disk runs in its worker thread: the periodic flush
# must not write partially loaded state (audit 08.12.2026).
_state_loading = False
_replacement_journal_load_failed = False
# A QUOTA READ failure has its own flag: lifting index protection after a successful
# a retry must not unblock a write of an empty quota over bans and
# daily counters (audit 16.11.2026).
_quota_load_failed = False
# IDs read from a deleted index must not return after a startup failure: recovery
# rebuilds the index by merging instead of replacing it with only our chats
# (audit 16.11.2026: new chats received a key, dropped out of the index, and remained
# orphans after a restart).
_index_extra_ids: set[int] = set()
# Chats created in memory while the index was unreadable: we do not have their remote copy
# were seen, so after recovery they are frozen rather than overwritten.
_created_during_outage: set[int] = set()
# ids actually deleted by this process: an index retry must not bring them back.
_deleted_chat_ids: set[int] = set()
_index_retry_last_ts = 0.0
_INDEX_RETRY_SEC = 60.0
# Parallel chat reads at startup: Upstash/disk responds in tens of milliseconds,
# and eight threads reduce cold-start time severalfold without pressure on the quota.
_PARALLEL_CHAT_READS = 8
# Chats whose remote snapshot was NOT restored: their keys must not be overwritten
# a one-line in-memory snapshot; the remote copy is fuller (run-2 audit,
# 08.11.2026).
_chat_snapshot_unloaded: set[int] = set()
# A subset of the frozen chats: the remote key does not exist at all (the read
# returned nothing), so there is no history to keep discoverable. A chat whose
# read FAILED may still have its snapshot, and must stay in the index
# (audit 16.12.2026).
_chat_snapshot_missing: set[int] = set()
FLUSH_INTERVAL_SEC = 10.0
# A storage outage must not write a per-chat line and a traceback every 10 s:
# one warning per minute with a count, per-chat details stay at DEBUG (logging audit 08.12.2026).
_flush_failure_count = 0
_flush_failure_logged_at: float | None = None
_flush_failure_warned = False


def _note_flush_failure(detail: str) -> None:
    """Count one failed flush cycle; warn at most once a minute.

    Every failure path of a cycle (per-chat gather results, deletions and an
    outer raise) funnels here once per cycle, so an Upstash outage cannot
    bypass the throttle through the gather path. Callers keep the per-cycle
    details (ids, counts) at DEBUG."""
    global _flush_failure_count, _flush_failure_logged_at, _flush_failure_warned
    _flush_failure_count += 1
    now = time.monotonic()
    if _flush_failure_logged_at is None or now - _flush_failure_logged_at >= 60.0:
        _flush_failure_logged_at = now
        _flush_failure_warned = True
        log.warning("[state] Periodic state flush failed (%d in a row): %s",
                    _flush_failure_count, detail)
    else:
        log.debug("[state] Periodic state flush still failing: %s", detail)


def _note_flush_recovered() -> None:
    global _flush_failure_count, _flush_failure_logged_at, _flush_failure_warned
    if _flush_failure_warned:
        log.info("[state] Periodic state flush recovered after %d failure(s)", _flush_failure_count)
    _flush_failure_warned = False
    _flush_failure_count = 0
    _flush_failure_logged_at = None
# Serialize flushes with a semaphore: a burst of "dirty" chats would otherwise create hundreds of parallel HTTP requests to Upstash.
def _flush_concurrency() -> int:
    """Lazily via lumen_limits._env_number: bare int() crashed the import on garbage input,
    while 0 created a hanging semaphore."""
    return lumen_limits._env_number("STATE_FLUSH_CONCURRENCY", 10, cast=int, min_value=1)


_state_flush_semaphore: asyncio.Semaphore | None = None

# to_thread survives cancellation of the awaiting flush. Serialize each chat's writes and
# invalidate older snapshots so a late worker cannot overwrite the final shutdown state.
class _StateWriteOrder:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.generation = 0


_state_write_registry_lock = threading.Lock()
# Active callers keep their order alive; idle chats must not leave permanent registry entries.
_state_write_orders: weakref.WeakValueDictionary[int, _StateWriteOrder] = weakref.WeakValueDictionary()


def _state_write_order(chat_id: int) -> _StateWriteOrder:
    with _state_write_registry_lock:
        order = _state_write_orders.get(chat_id)
        if order is None:
            order = _StateWriteOrder()
            _state_write_orders[chat_id] = order
        return order


def _reserve_state_write(chat_id: int) -> tuple[_StateWriteOrder, int]:
    with _state_write_registry_lock:
        order = _state_write_orders.get(chat_id)
        if order is None:
            order = _StateWriteOrder()
            _state_write_orders[chat_id] = order
        order.generation += 1
        return order, order.generation


def _flush_semaphore() -> asyncio.Semaphore:
    """One semaphore per process, created on the first flush."""
    global _state_flush_semaphore
    if _state_flush_semaphore is None:
        _state_flush_semaphore = asyncio.Semaphore(_flush_concurrency())
    return _state_flush_semaphore

async def _save_chat_to_storage_limited(chat_id: int, state: dict[str, Any]) -> bool:
    from lumen import state_storage as lumen_state_storage
    async with _flush_semaphore():
        if chat_id in _chat_snapshot_unloaded:
            # The same protective skip as the locked writer, hoisted before the
            # snapshot is built: serializing a full history that the writer then
            # refuses burned the event loop for every frozen chat on every
            # flush (audit 16.12.2026). The load-failure gate stays in the writer:
            # that path is pinned separately.
            return False
        # The JSON snapshot is taken HERE, not in the stream: dumps without await is atomic for the loop,
        # and live state in to_thread could mutate between iterations (broken snapshot).
        try:
            optout, clean_after = _chat_consent_mirror(chat_id, state)
            payload = json.dumps(
                lumen_state_storage._serialize_chat_state(
                    state, trace_optout=optout, trace_clean_after=clean_after,
                ),
                ensure_ascii=False, allow_nan=False,
            )
        except Exception as exc:
            # DEBUG: the periodic flush reports the cycle once, throttled; the
            # shutdown caller logs its own warning when the save returns False.
            log.debug("[state] Saving chat %s failed (%s)", chat_id, type(exc).__name__)
            return False
        _order, generation = _reserve_state_write(chat_id)
        return await asyncio.to_thread(_save_chat_payload, chat_id, payload, generation=generation, order=_order)

def _save_chat_payload(
    chat_id: int, payload: str, *, generation: int | None = None,
    order: _StateWriteOrder | None = None,
) -> bool:
    """Write one ready snapshot unless a newer write or deletion has superseded it."""
    if order is None:
        order = _state_write_order(chat_id)
    with order.lock:
        if generation is not None and generation != order.generation:
            # A newer save may have failed; this worker wrote nothing and must not
            # let migration completion treat the snapshot as durable.
            return False
        return _save_chat_payload_locked(chat_id, payload)


def _save_chat_payload_locked(chat_id: int, payload: str) -> bool:
    """Only blocking I/O that writes a ready snapshot (see above), for to_thread."""
    if _state_load_failed:
        # See the shutdown path: an unknown set of remote chats prohibits writes.
        log.debug("[state] Skip chat %s save: chat index unreadable, keeping remote data intact.", chat_id)
        return False
    if chat_id in _chat_snapshot_unloaded:
        # Removing the protection requires a full state reload (process startup);
        # for the lifetime of the process, keep the key; the queue remains dirty.
        log.debug("[state] Skip chat %s save: its remote snapshot was never restored, keeping the remote copy.", chat_id)
        return False
    try:
        with _replacement_state_lock:
            recreated = chat_id in _recreated_chat_ids
        if recreated:
            replacement_generation = _ensure_replacement_generation(chat_id)
            snapshot = json.loads(payload)
            if not isinstance(snapshot, dict):
                raise ValueError("replacement snapshot is not an object")
            snapshot["replacement_generation"] = replacement_generation
            payload = json.dumps(snapshot, ensure_ascii=False, allow_nan=False)
        _storage_write_text(_chat_storage_key(chat_id), _chat_storage_path(chat_id), payload)
        _note_storage_write()
        return True
    except Exception as exc:
        # DEBUG for the same reason as in _save_chat_to_storage_limited: the
        # periodic cycle summarises throttled, shutdown warns per chat itself.
        log.debug("[state] Saving chat %s failed (%s)", chat_id, type(exc).__name__)
        return False

async def _delete_chat_storage_limited(chat_id: int) -> bool:
    async with _flush_semaphore():
        # The chat may have been recreated while this deletion waited for a
        # semaphore slot. Never let the stale task supersede that newer state.
        if chat_id in chat_state:
            _cancel_chat_deletion(chat_id)
            return True
        _order, generation = _reserve_state_write(chat_id)
        return await asyncio.to_thread(_delete_chat_storage, chat_id, generation=generation, order=_order)

def mark_state_dirty(chat_id: int | None = None) -> None:
    """Marks a chat state as requiring persistence.
An explicit chat_id (the preferred path for new code) marks ONLY
that chat 'dirty', nothing else. A call WITHOUT chat_id (migration from the old
shared blob) marks ALL current chats and the entire index 'dirty'."""
    global _index_dirty
    if chat_id is not None:
        with _replacement_state_lock:
            _replacement_publication_dirty.discard(chat_id)
            _dirty_chat_ids.add(chat_id)
    else:
        with _replacement_state_lock:
            _replacement_publication_dirty.clear()
            _dirty_chat_ids.update(chat_state.keys())
        _index_dirty = True
        _bump_index_generation()

def _begin_chat_replacement_locked(chat_id: int) -> None:
    """Hide the ID from the index until the snapshot is durable; journal before writing."""
    unresolved = _unresolved_chat_ids_locked()
    if chat_id not in unresolved and len(unresolved) >= _MAX_UNRESOLVED_CHAT_IDS:
        raise RuntimeError("unresolved chat state capacity reached")
    _recreated_chat_ids.add(chat_id)
    _replacement_generations[chat_id] = uuid.uuid4().hex
    _replacement_ambiguous_clears.pop(chat_id, None)


def _mark_new_chat_id(chat_id: int) -> None:
    """Route a new chat through the replacement barrier before its first snapshot.

    Index-first publication made a crash durable as an ID without a snapshot.
    The journal now precedes the snapshot, and the index is published only after it.
    """
    global _index_dirty
    with _replacement_state_lock:
        _begin_chat_replacement_locked(chat_id)
        _replacement_publication_dirty.discard(chat_id)
        _dirty_chat_ids.add(chat_id)
        _unindexed_chat_ids.discard(chat_id)
    _reserve_state_write(chat_id)
    _index_dirty = True
    _bump_index_generation()


def _keep_frozen_chat_indexed(chat_id: int) -> None:
    """Keep a chat whose snapshot was not restored visible in the index.

    The freeze (``_chat_snapshot_unloaded``) protects the remote copy: the writes
    are refused, so the old history stays intact. The index entry is what makes
    that copy discoverable again after a restart. The replacement barrier must
    not be used here: it hides the chat from the index until a NEW snapshot is
    durable, and a frozen chat never gets one — the barrier would stay forever
    and drop the chat from the index (audit 16.12.2026).
    """
    global _index_dirty
    with _replacement_state_lock:
        _recreated_chat_ids.discard(chat_id)
        _replacement_generations.pop(chat_id, None)
        _replacement_ambiguous_clears.pop(chat_id, None)
        _replacement_publication_dirty.discard(chat_id)
        _unindexed_chat_ids.discard(chat_id)
        _index_extra_ids.add(chat_id)
        _dirty_chat_ids.add(chat_id)
    _reserve_state_write(chat_id)
    _index_dirty = True
    _bump_index_generation()


def _cancel_chat_deletion(chat_id: int) -> None:
    """A returning chat invalidates queued and in-flight pruning deletes."""
    global _index_dirty
    with _replacement_state_lock:
        _begin_chat_replacement_locked(chat_id)
        _pending_chat_deletions.discard(chat_id)
        _deleting_chat_ids.discard(chat_id)
        _deletion_index_pending_ids.discard(chat_id)
        _deleted_chat_ids.discard(chat_id)
        # Backup completeness already treats this set as unresolved storage work.
        _deleting_chat_ids.add(chat_id)
    _reserve_state_write(chat_id)
    _index_dirty = True
    _bump_index_generation()


def mark_quota_dirty() -> None:
    global _quota_dirty
    _quota_dirty = True
    _bump_quota_generation()

async def _flush_dirty_state_once() -> None:
    """The body of ONE iteration of periodic state flushing — extracted from
    _flush_dirty_state (which now only sleeps and calls this function in a loop)
    into a separate function so it can be tested directly without waiting for
    the real FLUSH_INTERVAL_SEC in tests."""
    global _index_dirty, _quota_dirty
    if _state_loading:
        # Startup loading is still running in its thread: a flush now would publish a
        # partial index (not-yet-read chats silently vanish) and could dump a half-filled
        # quota (audit 08.12.2026). The webhook already answers 503 until loading ends.
        return
    attempted_ids: list[int] = []
    failed_ids: set[int] = set()
    # One throttled count per cycle, however many paths fail inside it; the
    # recovery line fires only after a cycle with no noted failure.
    cycle_failed = False
    try:
        if _pending_chat_deletions:
            to_delete = list(_pending_chat_deletions - (_deleting_chat_ids - _recreated_chat_ids))
            _pending_chat_deletions.difference_update(to_delete)
            revived = {cid for cid in to_delete if cid in chat_state}
            for cid in revived:
                _cancel_chat_deletion(cid)
            to_delete = [cid for cid in to_delete if cid not in revived]
            # Deletion is also a storage write: a frozen chat and a chat during a failure
            # on load retain the deleted copy until a successful read. Previously, protection
            # was only on the write (review 17.11.2026).
            guarded = {cid for cid in to_delete
                       if _state_load_failed or cid in _chat_snapshot_unloaded
                       or cid in _legacy_migration_pending_ids}
            if guarded:
                _pending_chat_deletions.update(guarded)
                to_delete = [cid for cid in to_delete if cid not in guarded]
                if not cycle_failed:
                    cycle_failed = True
                    _note_flush_failure("deletions skipped (snapshot not restored)")
                log.debug('[state] Skip %d chat deletion(s): remote snapshot not restored yet.',
                            len(guarded))
            _deleting_chat_ids.update(to_delete)
            delete_gather = asyncio.gather(
                *(_delete_chat_storage_limited(cid) for cid in to_delete),
                return_exceptions=True,
            )
            cancelled = False
            while True:
                try:
                    # Cancellation must not abandon a running storage thread or
                    # clear the incomplete-state marker before its result is known.
                    del_results = await asyncio.shield(delete_gather)
                    break
                except asyncio.CancelledError:
                    cancelled = True
            try:
                # Failed IDs are returned to the queue for retry instead of being lost on Upstash 5xx/429.
                failed_deletes = {
                    cid for cid, res in zip(to_delete, del_results)
                    if res is not True and cid not in chat_state
                }
                completed_deletes = {
                    cid for cid, res in zip(to_delete, del_results)
                    if res is True and cid not in chat_state
                }
                if completed_deletes:
                    # Only a real delete proves that the old recreated key is gone.
                    _recreated_chat_ids.difference_update(completed_deletes)
                    # The previous index may have retained these IDs while deletion failed.
                    # A successful retry must schedule their removal even if _index_dirty was cleared.
                    _index_dirty = True
                    _bump_index_generation()
                if failed_deletes:
                    _pending_chat_deletions.update(failed_deletes)
                    if not cycle_failed:
                        cycle_failed = True
                        _note_flush_failure(f"{len(failed_deletes)} deletion(s)")
                    log.debug(
                        '[state] %d chat deletion(s) failed, will retry next cycle: %s',
                        len(failed_deletes), ", ".join(str(c) for c in sorted(failed_deletes)),
                    )
            finally:
                # Keep the marker until failed IDs are queued again; otherwise an
                # export can observe neither pending nor in-flight deletion.
                _deleting_chat_ids.difference_update(set(to_delete) - _recreated_chat_ids)
            if cancelled:
                raise asyncio.CancelledError
        if _state_load_failed and _dirty_chat_ids:
            # Deleted histories are not overwritten: the in-memory file is either a new chat,
            # either everything left after a failed load; the index and quota must
            # are not written there (audit A5-2, 28.10.2026).
            if not cycle_failed:
                cycle_failed = True
                _note_flush_failure("startup load failed")
            log.debug('[state] Startup load failed; saving chats from memory, index stays untouched.')
        if _state_load_failed or (_index_dirty and not (_recreated_chat_ids & _dirty_chat_ids)):
            # Persist discovery metadata before new per-chat keys. If this write fails,
            # an otherwise successful snapshot would be orphaned after a restart.
            if _state_load_failed:
                # The remote index is newer than empty memory: merge it, never replace it.
                recovered_pending: set[int] = set()
                fetched_ids = await asyncio.to_thread(
                    _fetch_index_ids, migration_pending=recovered_pending
                )
                if fetched_ids is None:
                    if not cycle_failed:
                        cycle_failed = True
                        _note_flush_failure("index save skipped (load failed)")
                    log.debug('[state] Skip index save: startup load failed, keeping remote data intact.')
                else:
                    if _apply_recovered_ids(fetched_ids, recovered_pending) is False:
                        # Recovery refused (unreadable replacement journal):
                        # never replace the remote index with the unmerged
                        # local document — the shutdown path gates the same
                        # way. The cycle did not recover either.
                        if not cycle_failed:
                            cycle_failed = True
                            _note_flush_failure("index recovery blocked")
                        log.debug('[state] Skip index save: recovery refused, keeping remote data intact.')
                    else:
                        indexed_new_ids = set(_unindexed_chat_ids)
                        index_payload = json.dumps(_index_document())
                        started_index_generation = _index_generation
                        if await asyncio.to_thread(
                            _save_chat_index_payload, index_payload, generation=started_index_generation
                        ):
                            if _index_generation == started_index_generation:
                                _unindexed_chat_ids.difference_update(indexed_new_ids)
                                _index_dirty = False
                        elif _index_generation == started_index_generation and not cycle_failed:
                            # A False with the generation unchanged is a real storage
                            # failure, not a superseded write: count it throttled and
                            # keep the recovery line from firing while it persists.
                            cycle_failed = True
                            _note_flush_failure("index save")
            else:
                indexed_new_ids = set(_unindexed_chat_ids)
                index_payload = json.dumps(_index_document())
                started_index_generation = _index_generation
                if await asyncio.to_thread(
                    _save_chat_index_payload, index_payload, generation=started_index_generation
                ):
                    if _index_generation == started_index_generation:
                        _unindexed_chat_ids.difference_update(indexed_new_ids)
                        _index_dirty = False
                elif _index_generation == started_index_generation and not cycle_failed:
                    cycle_failed = True
                    _note_flush_failure("index save")
        if _dirty_chat_ids:
            to_save = list(_dirty_chat_ids)
            _replacement_publication_dirty.update(set(to_save) & _recreated_chat_ids)
            _dirty_chat_ids.clear()
            # Each chat has its own independent write; if one fails, it does not
            # affect saving the other chats from the same batch.
            attempted_ids = [
                cid for cid in to_save
                if cid in chat_state and (cid not in _unindexed_chat_ids or _state_load_failed)
                # A frozen chat cannot be written until a restart: attempting it marked the
                # whole cycle failed every 10 s and muted the real-outage warning (audit 16.12.2026).
                and cid not in _chat_snapshot_unloaded
            ]
            # A failed index write leaves new chats queued, not silently clean.
            _dirty_chat_ids.update(
                cid for cid in set(to_save) - set(attempted_ids)
                if cid in chat_state and cid not in _deleted_chat_ids
            )
            try:
                save_results = await asyncio.gather(
                    *(_save_chat_to_storage_limited(cid, chat_state[cid]) for cid in attempted_ids),
                    return_exceptions=True,
                )
            except asyncio.CancelledError:
                # Cancellation (shutdown/restart) must not lose dirty chats:
                # ids are already removed from the set; return them before exiting (audit 29.10.2026).
                _dirty_chat_ids.update(attempted_ids)
                raise
            # Failed IDs return to the dirty set for retry instead of being lost on Upstash 5xx/429 errors.
            failed_ids = {cid for cid, res in zip(attempted_ids, save_results) if res is not True}
            retry_ids = {
                cid for cid in failed_ids
                if cid in chat_state and cid not in _deleted_chat_ids
            }
            if retry_ids:
                _dirty_chat_ids.update(retry_ids)
                if not cycle_failed:
                    cycle_failed = True
                    _note_flush_failure(f"{len(retry_ids)} chat save(s)")
                log.debug(
                    '[state] %d chat(s) failed to save this cycle, will retry next: %s',
                    len(retry_ids), ", ".join(str(c) for c in sorted(retry_ids)),
                )
        saved_ids = set(attempted_ids) - failed_ids
        # A saved replacement stays dirty until its index and journal both commit.
        _dirty_chat_ids.update(saved_ids & _recreated_chat_ids)
        if not _state_load_failed:
            published = await asyncio.to_thread(_publish_recreated_chats, saved_ids)
            if not published and (saved_ids & _recreated_chat_ids):
                _index_dirty = True
                if not cycle_failed:
                    cycle_failed = True
                    _note_flush_failure("recreated publish")
        migrated = await _persist_migration_progress(saved_ids)
        if migrated is False and not cycle_failed:
            cycle_failed = True
            _note_flush_failure("migration progress")
        if _quota_dirty:
            import lumen.quotas as lq
            if _quota_load_failed and not await lq.recover_global_quota_async():
                # The remote quota is newer than empty memory: do not overwrite it; the queue stays alive.
                if not cycle_failed:
                    cycle_failed = True
                    _note_flush_failure("quota save skipped (load failed)")
                log.debug('[quota] Skip quota save: startup load failed, keeping remote data intact.')
            else:
                quota_payload = json.dumps(GLOBAL_QUOTA, ensure_ascii=False, allow_nan=False)
                started_quota_generation = _quota_generation
                if await asyncio.to_thread(
                    _save_quota_payload,
                    quota_payload,
                    generation=started_quota_generation,
                ):
                    with _quota_meta_lock:
                        if _quota_generation == started_quota_generation:
                            _quota_dirty = False
                    _finalize_consent_journal_after_save()
                elif _quota_generation == started_quota_generation and not cycle_failed:
                    cycle_failed = True
                    _note_flush_failure("quota save")
    except Exception as exc:
        if cycle_failed:
            # Already counted and reported for this cycle by the failing path.
            log.debug("[state] Periodic state flush also raised (%s)", type(exc).__name__)
        else:
            _note_flush_failure(type(exc).__name__)
    else:
        if not cycle_failed:
            _note_flush_recovered()


async def _flush_dirty_state() -> None:
    while True:
        await asyncio.sleep(FLUSH_INTERVAL_SEC)
        await _flush_dirty_state_once()
def _flush_state_now() -> None:
    """Synchronously flushes all "dirty" state at shutdown; used only when stopping the process (main(), finally): the event loop is stopping anyway, so blocking calls are not a problem, but losing unsaved changes between the last periodic flush tick and container shutdown is."""
    global _index_dirty
    if _state_loading:
        # Startup loading runs in a thread and shutdown only cancels the await, so its
        # view is partial and still mutating. Nothing user-visible changed during the
        # load (the webhook answers 503), so skipping keeps remote state intact instead
        # of overwriting it with a partial index (audit 08.12.2026).
        log.warning('[state] Shutdown during startup load: skipping the final flush.')
        return
    # Failure goes back into the queue with a loud log, as in the async flush: silently
    # clearing queues on shutdown would silently lose records (audit A5-1).
    for cid in list(_pending_chat_deletions):
        if cid in chat_state:
            _cancel_chat_deletion(cid)
            continue
        if (_state_load_failed or cid in _chat_snapshot_unloaded
                or cid in _legacy_migration_pending_ids):
            # Shutdown does not bypass deletion protection: a frozen chat retains
            # the deleted copy until a successful read (adversarial pass 17.11.2026).
            log.warning('[state] Shutdown: skip deleting chat %s, snapshot not restored.', cid)
            continue
        try:
            deleted = _delete_chat_storage(cid)
        except Exception as exc:
            deleted = False
            log.warning('[state] Deleting chat %s failed: %s', cid, exc)
        if cid in chat_state:
            _cancel_chat_deletion(cid)
            continue
        if deleted is True:
            _pending_chat_deletions.discard(cid)
            _recreated_chat_ids.discard(cid)
            _index_dirty = True
            _bump_index_generation()
        else:
            log.warning('[state] Chat %s deletion failed, keeping it queued.', cid)
    if _state_load_failed or (_index_dirty and not (_recreated_chat_ids & _dirty_chat_ids)):
        # Mirror the periodic flush: a new key must be discoverable before it exists.
        indexed_new_ids = set(_unindexed_chat_ids)
        started_index_generation = _index_generation
        index_saved = False
        if _state_load_failed:
            if _recover_index_ids():
                index_saved = _save_chat_index() is True
            else:
                log.warning('[state] Skip index save: startup load failed, keeping remote data intact.')
        else:
            try:
                index_saved = _save_chat_index() is True
            except Exception as exc:
                index_saved = False
                log.warning('[state] Saving chat index failed: %s', exc)
        if index_saved and _index_generation == started_index_generation:
            _unindexed_chat_ids.difference_update(indexed_new_ids)
            _index_dirty = False
        elif not index_saved:
            log.warning('[state] Chat index save failed, keeping it dirty.')
    saved_ids: set[int] = set()
    _replacement_publication_dirty.update(set(_dirty_chat_ids) & _recreated_chat_ids)
    for cid in list(_dirty_chat_ids):
        if cid in _unindexed_chat_ids or cid in _chat_snapshot_unloaded:
            continue
        st = chat_state.get(cid)
        if st is None:
            _dirty_chat_ids.discard(cid)
            continue
        try:
            saved = _save_chat_to_storage(cid, st)
        except Exception as exc:
            saved = False
            log.warning('[state] Saving chat %s failed: %s', cid, exc)
        if saved is True:
            saved_ids.add(cid)
            if cid not in _legacy_migration_pending_ids and cid not in _recreated_chat_ids:
                _dirty_chat_ids.discard(cid)
        else:
            log.warning('[state] Chat %s save failed, keeping it dirty.', cid)
    _persist_migration_progress_sync(saved_ids)
    if not _state_load_failed:
        published = _publish_recreated_chats(saved_ids)
        if not published and (saved_ids & _recreated_chat_ids):
            _index_dirty = True

def _restore_pending_replacement_chats() -> set[int]:
    """Recover matching snapshots and identify journaled interrupted deletions."""
    global _index_dirty
    interrupted_deletions: set[int] = set()
    for cid in list(_journal_deletion_ids):
        chat_state.pop(cid, None)
        _recreated_chat_ids.add(cid)
        _deleting_chat_ids.add(cid)
        interrupted_deletions.add(cid)
        log.info("[state] Journaled chat %s has a deletion intent; finalizing interrupted deletion.", cid)
    for cid, generation in list(_replacement_generations.items()):
        chat_state.pop(cid, None)
        _recreated_chat_ids.add(cid)
        _deleting_chat_ids.add(cid)
        try:
            raw = _startup_read_text(_chat_storage_key(cid), _chat_storage_path(cid))
            if raw is None:
                interrupted_deletions.add(cid)
                log.info("[state] Journaled chat %s has no snapshot; finalizing interrupted deletion.", cid)
                continue
            snapshot = json.loads(raw)
            if not _validate_chat_snapshot(snapshot):
                raise ValueError("replacement snapshot is malformed")
            if snapshot.get("replacement_generation") != generation:
                interrupted_deletions.add(cid)
                log.info("[state] Journaled chat %s has a stale snapshot; finalizing interrupted deletion.", cid)
                continue
            _restore_single_chat(cid, snapshot)
            if cid not in chat_state:
                raise ValueError("replacement snapshot did not restore")
        except Exception as exc:
            _chat_snapshot_unloaded.add(cid)
            log.warning("[state] Quarantining replacement chat %s: %s", cid, exc)
            continue
        _replacement_publication_dirty.add(cid)
        _dirty_chat_ids.add(cid)
        _index_dirty = True
        _bump_index_generation()
        log.info("[state] Recovered replacement chat %s from its journal.", cid)
    return interrupted_deletions


def _chat_state_present() -> bool:
    """Whether chats exist in memory, only remotely, or behind an unreadable index.

    Both consent decisions read this one condition: startup fails closed and recovery
    marks consent unknown. Keeping the three sources in a single place stops them from
    drifting apart."""
    return bool(chat_state or _chat_snapshot_unloaded or _state_load_failed)


def _fail_closed_if_consent_missing(quota_loaded: bool) -> None:
    """A live bot without a quota snapshot has unknown trace consent; never guess "opt-in"."""
    global _quota_load_failed
    if quota_loaded or not getattr(lumen_quotas, "_quota_snapshot_missing", False):
        return
    if _chat_state_present():
        _quota_load_failed = True
        # Let the periodic flush attempt the documented recovery: if the key is provably
        # absent, it clears the service block while keeping consent off.
        mark_quota_dirty()
        log.warning(
            "[quota] Quota snapshot is missing while chat state exists; "
            "trace consent is unknown, recording stays off until storage is restored."
        )


def _corrupt_storage_key(chat_id: int) -> str:
    """The key of the preserved copy of an unreadable snapshot."""
    return f"lumen:chat:{chat_id}:corrupt"


def _corrupt_storage_path(chat_id: int) -> Path:
    return _CHATS_DIR / f"{chat_id}.json.corrupt"


def _preserve_corrupt_snapshot(chat_id: int, raw: str | None) -> bool:
    """Keep the unreadable copy of a chat snapshot before the chat is rewritten.

    A snapshot that cannot be parsed cannot be restored, and the chat stayed
    frozen for the whole process lifetime: every new message of that chat was
    answered from an empty history and never saved, so the loss grew without
    bound. The copy is kept aside (a tool can still salvage it) and the chat
    takes the repair path of a missing key: it becomes writable again.
    """
    if not raw:
        return False
    try:
        _storage_write_text(_corrupt_storage_key(chat_id), _corrupt_storage_path(chat_id), raw)
    except Exception as exc:
        log.warning(
            '[state] Could not preserve the unreadable snapshot of chat %s: %s',
            chat_id, type(exc).__name__,
        )
        return False
    return True


def _quarantine_corrupt_chat(chat_id: int, raw: str | None) -> None:
    """A chat whose snapshot cannot be read: keep the copy, then let the chat live again."""
    if _preserve_corrupt_snapshot(chat_id, raw):
        _chat_snapshot_missing.add(chat_id)
        _chat_snapshot_unloaded.discard(chat_id)
        # Dirty: the next flush writes a fresh snapshot and releases the chat.
        _dirty_chat_ids.add(chat_id)
        log.warning(
            '[state] Chat %s had an unreadable snapshot; the copy is kept aside and the chat continues.',
            chat_id,
        )
    else:
        # Without a preserved copy the freeze stays: overwriting the only copy of
        # the history is worse than refusing to write.
        _chat_snapshot_unloaded.add(chat_id)
    _index_extra_ids.add(chat_id)


def load_state_from_disk() -> None:
    """Load persisted state; the periodic flush waits until this returns (see _state_loading)."""
    global _state_loading
    _state_loading = True
    try:
        _load_state_from_disk()
    finally:
        _state_loading = False


def _load_state_from_disk() -> None:
    global _state_load_failed, _quota_load_failed, _index_retry_last_ts
    global _replacement_journal_load_failed
    # A new attempt clears the old refusal; a failure below will set it again.
    _state_load_failed = False
    _quota_load_failed = False
    _reset_startup_read_retries()
    if not lumen_config.USE_UPSTASH:
        # A kill between the write and the rename leaves a full-size temp file
        # behind; nothing swept them and they pile up on the ephemeral disk.
        try:
            swept = _sweep_stale_temp_files(_CHATS_DIR)
        except OSError:
            swept = 0
        if swept:
            log.info('[state] Removed %d stale temp snapshot(s) from a previous run.', swept)
    replacement_journal_failed = not _load_replacement_journal()
    _replacement_journal_load_failed = replacement_journal_failed
    if replacement_journal_failed:
        _state_load_failed = True
    _index_extra_ids.clear()
    _unindexed_chat_ids.clear()
    _legacy_migration_pending_ids.clear()
    _created_during_outage.clear()
    _deleted_chat_ids.clear()
    _deletion_index_pending_ids.clear()
    _recreated_chat_ids.clear()
    _replacement_publication_dirty.clear()
    _index_retry_last_ts = 0.0
    _chat_snapshot_unloaded.clear()
    _chat_snapshot_missing.clear()
    # The quota snapshot is the authoritative consent store, and its load replaces the
    # consent maps wholesale. A chat recovered from the replacement journal merges its
    # opt-out into those maps, so the quota load has to happen first: the other order
    # silently re-enabled trace collection for such a chat until the next restart.
    quota_loaded = lumen_quotas.load_global_quota()
    interrupted_deletions = _restore_pending_replacement_chats()

    def _finish_load() -> None:
        # The consent-migration journal drains only after chat snapshots are restored:
        # an opt-out that survived only in a chat mirror (the capped quota map can
        # evict it) used to be consumed by the early drain while chat_state was empty.
        if quota_loaded:
            _drain_consent_migrations()
        _fail_closed_if_consent_missing(quota_loaded)
        _finish_interrupted_chat_deletions(interrupted_deletions)

    if replacement_journal_failed:
        # Without the pending set, an old snapshot cannot be distinguished from a
        # replacement. Load nothing and keep every persistence write blocked, but apply the
        # same fail-closed consent rule as every other exit: an absent quota snapshot with
        # chats present must not leave trace collection on.
        _fail_closed_if_consent_missing(quota_loaded)
        return

    index_raw = None
    index_read_failed = False
    try:
        index_raw = _startup_read_text(CHAT_INDEX_KEY, CHAT_INDEX_FILE)
    except Exception as exc:
        index_read_failed = True
        _state_load_failed = True
        log.warning("[state] Reading chat index failed, falling back to legacy combined blob: %s", exc)

    if index_raw is not None:
        # New format (per-chat keys) — the index already exists; read each
        # the chat separately under its own key.
        parsed_index = _parse_index_document(index_raw)
        if parsed_index is None:
            # The set of deleted chats is unknown: overwriting the index would lose
            # per-chat records absent from the legacy blob (audit 16.11.2026).
            _state_load_failed = True
            log.warning('[state] Failed to parse chat index.')
            chat_ids = None
            legacy_pending: set[int] = set()
        else:
            chat_ids, legacy_pending = parsed_index
            _legacy_migration_pending_ids.update(legacy_pending)
        if isinstance(chat_ids, list):
            loaded_count = 0
            missing_ids: list[int] = []
            ids: list[int] = []
            for chat_id_raw in chat_ids:
                if chat_id_raw in _recreated_chat_ids:
                    continue
                try:
                    ids.append(int(chat_id_raw))
                except Exception:
                    continue

            def _read_one(cid: int) -> tuple[int, object]:
                try:
                    return cid, _startup_read_text(_chat_storage_key(cid), _chat_storage_path(cid))
                except Exception as exc:
                    return cid, exc

            # Reads run in parallel: sequentially walking 4500 chats one
            # An HTTPS request took minutes of cold start, and throughout that time the webhook
            # returned 503 (audit 16.11.2026). Restoration into memory remains in
            # in this thread: do not touch shared dictionaries from the pool.
            workers = max(1, min(_PARALLEL_CHAT_READS, len(ids)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for cid, raw in pool.map(_read_one, ids):
                    if isinstance(raw, Exception):
                        _chat_snapshot_unloaded.add(cid)
                        _index_extra_ids.add(cid)
                        log.warning('[state] Failed to read chat %s: %s', cid, raw)
                        continue
                    if not raw:
                        _index_extra_ids.add(cid)
                        _chat_snapshot_missing.add(cid)
                        missing_ids.append(cid)
                        if cid in _legacy_migration_pending_ids:
                            # The durable journal says the legacy blob is the authoritative
                            # history: keep the chat frozen until that copy is read.
                            _chat_snapshot_unloaded.add(cid)
                            continue
                        # Otherwise there is no remote copy to protect: the chat is NOT
                        # frozen — the freeze plus the replacement barrier refused every
                        # write forever and lost all new history (audit 16.12.2026). It
                        # takes the barrier via _mark_new_chat_id and becomes writable
                        # like a new chat.
                        continue
                    try:
                        parsed_chat = json.loads(raw)
                    except Exception as exc:
                        # The copy exists but cannot be read: keep it aside and let
                        # the chat live again (see _quarantine_corrupt_chat).
                        log.warning('[state] Failed to parse chat state %s: %s', cid, exc)
                        _quarantine_corrupt_chat(cid, raw)
                        continue
                    try:
                        _restore_single_chat(cid, parsed_chat)
                    except Exception as exc:
                        # One corrupt record does not interrupt recovery of the other chats.
                        log.warning('[state] Skip chat %s: restore failed: %s', cid, exc)
                        _quarantine_corrupt_chat(cid, raw)
                        continue
                    if cid in chat_state:
                        loaded_count += 1
                        if cid in _legacy_migration_pending_ids:
                            # Re-save once so the completion marker can advance safely.
                            _dirty_chat_ids.add(cid)
                    else:
                        # Structurally invalid JSON can be skipped without raising.
                        # The copy is kept aside and the chat continues (see
                        # _quarantine_corrupt_chat); before, it stayed frozen for
                        # the whole process lifetime and lost every new message.
                        log.warning('[state] Skip chat %s: snapshot did not restore', cid)
                        _quarantine_corrupt_chat(cid, raw)
            recoverable_ids = [cid for cid in missing_ids if cid in legacy_pending]
            if recoverable_ids:
                # Only the durable pending set proves that legacy is authoritative.
                # Other missing keys may be deletions and must stay quarantined.
                try:
                    legacy_raw = _startup_read_text("lumen:chat_state", STATE_FILE_PATH)
                except Exception as exc:
                    legacy_raw = None
                    log.warning('[state] Failed to read legacy fallback for missing snapshots: %s', exc)
                legacy_chats: object = None
                if legacy_raw:
                    try:
                        legacy_chats = json.loads(legacy_raw)
                    except Exception as exc:
                        log.warning('[state] Failed to parse legacy fallback for missing snapshots: %s', exc)
                if isinstance(legacy_chats, dict):
                    for cid in recoverable_ids:
                        snapshot = legacy_chats.get(str(cid))
                        if snapshot is None:
                            log.warning('[state] Legacy fallback has no snapshot for pending chat %s', cid)
                            continue
                        try:
                            _restore_single_chat(cid, snapshot)
                        except Exception as exc:
                            log.warning('[state] Failed to restore legacy fallback for chat %s: %s', cid, exc)
                            continue
                        if cid in chat_state:
                            _chat_snapshot_unloaded.discard(cid)
                            _dirty_chat_ids.add(cid)
                            loaded_count += 1
                        else:
                            log.warning('[state] Legacy fallback did not restore chat %s', cid)
                else:
                    log.warning('[state] Legacy fallback unavailable; keeping pending chats quarantined.')
            log.info("[state] Restored states for %d chats (per-chat storage, %d parallel reads).",
                     loaded_count, workers)
            _finish_load()
            return
        # The index is corrupt, but per-chat files may be intact; try the legacy blob:
        # better to keep old data than empty chats (found by an external audit).

    # Legacy format (one blob for all chats, old key "lumen:chat_state")
    # There is no old index — first run on the new format. Restored chats
    # mark them dirty: the very first flush will rewrite them. The old key
    # do not delete — do not touch other people's data during migration.
    try:
        raw = _startup_read_text("lumen:chat_state", STATE_FILE_PATH)
        if not raw:
            if index_raw is not None:
                # The index existed but could not be parsed, and there is no legacy: deleted per-chat
                # data is newer than empty memory; the next flush would overwrite it.
                _state_load_failed = True
                log.warning("[state] Chat index unreadable and no legacy blob, keeping remote data intact.")
            _finish_load()
            return
        loaded = json.loads(raw)
        for chat_id_str, s in loaded.items():
            try:
                cid = int(chat_id_str)
            except Exception:
                # An unidentifiable record cannot be quarantined in the integer index.
                _state_load_failed = True
                log.warning('[state] Legacy chat ID is not an integer; preserving the legacy blob.')
                break
            if cid in _recreated_chat_ids:
                continue
            try:
                _restore_single_chat(cid, s)
            except Exception as exc:
                # Keep the legacy-backed ID discoverable without freezing valid siblings.
                chat_state.pop(cid, None)
                _chat_snapshot_unloaded.add(cid)
                _index_extra_ids.add(cid)
                _legacy_migration_pending_ids.add(cid)
                log.warning('[state] Skip chat %s: restore failed: %s', cid, exc)
                continue
            if cid not in chat_state:
                # Structural validation can reject a record without raising.
                _chat_snapshot_unloaded.add(cid)
                _index_extra_ids.add(cid)
                _legacy_migration_pending_ids.add(cid)
                log.warning('[state] Skip chat %s: snapshot did not restore', cid)
        log.info(
            '[state] Restored states for %d chats (migrated from the old shared storage format — will be rewritten in the new per-chat format on next flush).',
            len(chat_state),
        )
        if _state_load_failed or index_read_failed or index_raw is not None:
            # The index was not read (or is corrupt), while per-chat keys may be NEWER than the blob:
            # restored from the blob is suitable only for replies; writing it back
            # is impossible, otherwise an old snapshot would overwrite newer history (audit 16.11.2026).
            for _cid in list(chat_state):
                try:
                    _chat_snapshot_unloaded.add(int(_cid))
                except Exception:
                    continue
            log.warning(
                '[state] Restored %d chats from the legacy blob for answering only; remote per-chat data is kept.',
                len(chat_state),
            )
        else:
            # Legacy migration creates discoverable IDs only when the new index lands;
            # a journal-restored replacement is published through its own barrier instead.
            migratable = set(chat_state.keys()) - _recreated_chat_ids
            _legacy_migration_pending_ids.update(migratable)
            _unindexed_chat_ids.update(migratable)
            mark_state_dirty()
    except Exception as exc:
        _state_load_failed = True
        log.warning("[state] Restoring states failed: %s", exc)
    _finish_load()

def get_state(chat_id: int) -> dict[str, Any]:
    if chat_id not in chat_state:
        if chat_id in _pending_chat_deletions or chat_id in _deleted_chat_ids:
            _cancel_chat_deletion(chat_id)
        if chat_id in _chat_snapshot_unloaded and (
            chat_id not in _chat_snapshot_missing
            or chat_id in _legacy_migration_pending_ids
        ):
            # The remote snapshot exists (or is pending in the durable legacy
            # migration journal) but was not restored: it stays authoritative and
            # must stay discoverable. The replacement barrier would hide the chat
            # from the index, and it is never released because the writes stay
            # frozen - the chat and its history would be lost after the next
            # restart (audit 16.12.2026). A missing key without legacy authority
            # has no copy to protect and takes the barrier like a new chat.
            _keep_frozen_chat_indexed(chat_id)
        else:
            # Barrier before insertion: when the journal cap is full, a new ID must not
            # remain in memory without protection against orphan-index publication.
            _mark_new_chat_id(chat_id)
        if _state_load_failed:
            _created_during_outage.add(chat_id)
        chat_state[chat_id] = {
            "history": [],
            "memory_summary": "",
            "memory_pending": [],
            "memory_epoch": 0,
            "memory_enabled": True,
            "recent_media_ids": {},
            "user_names": {},
            # Wall-clock time: monotonic resets on restart and broke /stats.
            "last_activity": time.time(),
        }
    else:
        # Wall clock: monotonic resets on restart and broke /stats.
        chat_state[chat_id]["last_activity"] = time.time()
    if len(chat_state) > MAX_CHAT_LIMIT:
        # The requested chat may be the only removable entry when memory is full.
        # Never evict it before returning state to its active caller.
        _prune_old_chats(keep_chat_id=chat_id)
    return chat_state[chat_id]

TRACE_OPTOUT_KEY = "devtrace_optout_chats"
TRACE_CLEAN_AFTER_KEY = "devtrace_clean_after"


MAX_TRACE_CONSENT_ENTRIES = 5000
# A restored "on" stamp further in the future than this cannot be trusted: a snapshot from
# a host with a fast clock must not lift a live opt-out.
_CONSENT_CLOCK_SKEW_SEC = 300.0
_consent_save_pending: set[int] = set()
_PENDING_MIGRATIONS_FILE = _STATE_DIR / "devtrace_consent_migrations.jsonl"
_pending_migrations_lock = threading.Lock()
_consent_migration_unsaved = False


def _consent_map(key: str, *, create: bool = False) -> dict[str, Any]:
    raw = lumen_quotas.GLOBAL_QUOTA.get(key)
    if raw is None:
        if not create:
            return {}
        raw = {}
        lumen_quotas.GLOBAL_QUOTA[key] = raw
    if not isinstance(raw, dict):
        raise ValueError("invalid trace consent map")
    return raw


def _consent_stamp(value: Any) -> float:
    try:
        stamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return stamp if stamp > 0 else 0.0


def _trusted_consent_stamp(value: Any, *, now: float | None = None) -> float:
    """A clean-after stamp dated in the future is ignored: a skewed clock cannot lift an opt-out."""
    stamp = _consent_stamp(value)
    if not stamp:
        return 0.0
    current = time.time() if now is None else now
    return stamp if stamp <= current + _CONSENT_CLOCK_SKEW_SEC else 0.0


def _trim_consent_map(mapping: dict[str, Any]) -> None:
    """Keep the quota snapshot inside its node budget: preserve the newest opt-outs."""
    if len(mapping) <= MAX_TRACE_CONSENT_ENTRIES:
        return
    ordered = sorted(mapping, key=lambda chat_id: _consent_stamp(mapping[chat_id]))
    for chat_id in ordered[:len(mapping) - MAX_TRACE_CONSENT_ENTRIES]:
        mapping.pop(chat_id, None)


def _trace_optout_map(*, create: bool = False) -> dict[str, Any]:
    return _consent_map(TRACE_OPTOUT_KEY, create=create)


def _trace_clean_after_map(*, create: bool = False) -> dict[str, Any]:
    return _consent_map(TRACE_CLEAN_AFTER_KEY, create=create)


def _chat_consent_mirror(
    chat_id: int, state: dict[str, Any] | None = None,
) -> tuple[float | None, float | None]:
    """Consent stamps to keep inside the chat snapshot.

    The quota snapshot is the durable store and the authority for removals, but a restore
    of chats without it must not re-enable collection for a chat that opted out. The chat
    state caches the last effective stamps so a quota read failure cannot drop the mirror
    on the next save. Reading the live maps is O(1) and never creates an entry."""
    key = str(chat_id)
    try:
        optout = _consent_stamp(_trace_optout_map().get(key))
    except Exception:
        optout = 0.0
    try:
        clean = _consent_stamp(_trace_clean_after_map().get(key))
    except Exception:
        clean = 0.0
    if isinstance(state, dict):
        optout = max(optout, _consent_stamp(state.get("trace_optout")))
        clean = max(clean, _consent_stamp(state.get("trace_clean_after")))
    if (clean and optout and optout < clean
            and clean <= time.time() + _CONSENT_CLOCK_SKEW_SEC):
        # The last effective choice is "on": a stale opt-out would read as a contradiction
        # in the snapshot, and the merge would skip it anyway. A future stamp is kept in
        # the mirror but not trusted to lift the opt-out.
        optout = 0.0
    return (optout or None, clean or None)


def _sync_chat_consent_state(chat_id: int) -> None:
    """Cache the effective consent in the chat state (see _chat_consent_mirror)."""
    state = chat_state.get(chat_id)
    if state is None:
        return
    optout, clean = _chat_consent_mirror(chat_id, state)
    if optout:
        state["trace_optout"] = optout
    else:
        state.pop("trace_optout", None)
    if clean:
        state["trace_clean_after"] = clean
    else:
        state.pop("trace_clean_after", None)


def _merge_chat_consent_from_snapshot(chat_id: int, snapshot: dict[str, Any]) -> None:
    """Apply an opt-out that travelled with the chat snapshot.

    The later of the snapshot's and the live clean-after stamp is the last explicit "on",
    so a stale backup cannot undo a choice made after it, while a lost quota map gets its
    opt-outs back. A future stamp is ignored: a snapshot from a host with a fast clock
    must not lift a real opt-out and turn collection back on."""
    try:
        optout = _consent_stamp(snapshot.get("trace_optout"))
        clean = _trusted_consent_stamp(snapshot.get("trace_clean_after"))
        if optout or clean:
            key = str(chat_id)
            changed = False
            live_clean = _trusted_consent_stamp(_trace_clean_after_map().get(key))
            if clean > live_clean:
                _trace_clean_after_map(create=True)[key] = clean
                live_clean = clean
                changed = True
            live_optout = _consent_stamp(_trace_optout_map().get(key))
            keep_optout = False
            if optout and optout >= live_clean:
                keep_optout = True
                if optout > live_optout:
                    _trace_optout_map(create=True)[key] = optout
                    changed = True
            elif live_optout and live_clean > live_optout:
                # A later explicit "on" wins over an older opt-out, exactly as /settings did.
                _trace_optout_map(create=True).pop(key, None)
                log.info(
                    '[state] Chat %s: a newer opt-in in the snapshot supersedes the stored opt-out.',
                    chat_id,
                )
                changed = True
            if changed:
                _trim_consent_map(_trace_optout_map(create=True))
                _trim_consent_map(_trace_clean_after_map(create=True))
                mark_quota_dirty()
            state = chat_state.get(chat_id)
            if keep_optout and isinstance(state, dict):
                state["trace_optout"] = max(
                    _consent_stamp(state.get("trace_optout")), optout, live_optout,
                )
        _sync_chat_consent_state(chat_id)
    except Exception as exc:
        log.warning('[state] Restoring consent for chat %s failed: %s', chat_id, exc)


def _collection_settings_available() -> bool:
    """Consent lives in the quota store; without a successful load a choice cannot be trusted."""
    return not _quota_load_failed and not lumen_quotas.GLOBAL_QUOTA.get(lumen_quotas.CONSENT_UNKNOWN_KEY)


def _consent_save_pending_for(chat_id: int) -> bool:
    return chat_id in _consent_save_pending


def _collection_enabled(chat_id: int | None) -> bool:
    """Whether the diagnostic trace may record this chat. Default on; fail closed when unknown."""
    if chat_id is None:
        return False
    try:
        if not _collection_settings_available():
            return False
        key = str(chat_id)
        optout = _trace_optout_map()
        # Validate the second map too: a corrupt cutoff must fail closed, not silently drop it.
        clean_map = _trace_clean_after_map()
        if key in optout:
            return False
        # The quota map is capped, and the trim keeps the newest decisions: an older opt-out
        # can be evicted while the chat lives on. Its own snapshot carries the last effective
        # stamps, so an opt-out that survived there still wins over the default "on".
        state = chat_state.get(chat_id)
        if isinstance(state, dict):
            mirrored_optout = _consent_stamp(state.get("trace_optout"))
            # A newer opt-in recorded in the live quota map beats the snapshot mirror;
            # a future stamp is not trusted here, exactly as in the restore merge.
            live_clean = _trusted_consent_stamp(clean_map.get(key))
            mirrored_clean = max(_trusted_consent_stamp(state.get("trace_clean_after")), live_clean)
            if mirrored_optout and mirrored_optout >= mirrored_clean:
                return False
        return True
    except Exception:
        return False


def _trace_clean_after(chat_id: int | None) -> float | None:
    """Start of the current trace context: everything older was said while collection was off."""
    if chat_id is None:
        return None
    try:
        value = _trusted_consent_stamp(_trace_clean_after_map().get(str(chat_id)))
    except Exception:
        value = 0.0
    state = chat_state.get(chat_id)
    if isinstance(state, dict):
        # The capped quota map can evict an older stamp while the chat snapshot keeps it.
        value = max(value, _trusted_consent_stamp(state.get("trace_clean_after")))
    return value or None


def _copy_consent(old_chat_id: int, new_chat_id: int) -> bool:
    old_key, new_key = str(old_chat_id), str(new_chat_id)
    changed = False
    optout = _trace_optout_map(create=True)
    clean = _trace_clean_after_map(create=True)
    old_state = chat_state.get(old_chat_id)
    mirror: tuple[float | None, float | None] | None = None

    def _old_mirror() -> tuple[float | None, float | None]:
        nonlocal mirror
        if mirror is None:
            mirror = _chat_consent_mirror(old_chat_id, old_state)
        return mirror

    old_optout = _consent_stamp(optout.get(old_key)) if old_key in optout else 0.0
    if not old_optout and new_key not in optout:
        old_optout, _old_clean = _old_mirror()
    if old_optout and new_key not in optout:
        new_clean = _trusted_consent_stamp(clean.get(new_key))
        if old_optout >= new_clean:
            optout[new_key] = old_optout
            changed = True
    old_clean_value = clean[old_key] if old_key in clean else None
    if old_clean_value is None and old_key not in clean:
        _old_optout, old_clean_value = _old_mirror()
    if old_clean_value is not None:
        merged = max(_consent_stamp(clean.get(new_key)), _consent_stamp(old_clean_value))
        if _consent_stamp(clean.get(new_key)) != merged:
            clean[new_key] = merged
            changed = True
    if changed:
        _trim_consent_map(optout)
        _trim_consent_map(clean)
    return changed


_CONSENT_MIGRATIONS_KEY = "lumen:consent_migrations"
_CONSENT_MIGRATIONS_FILE = _STATE_DIR / "consent_migrations.json"


def _read_durable_consent_migrations() -> list[dict[str, int]]:
    """The consent-migration pairs parked in the durable store."""
    try:
        raw = _storage_read_text(_CONSENT_MIGRATIONS_KEY, _CONSENT_MIGRATIONS_FILE)
    except Exception:
        return []
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        log.warning("[devtrace] Durable consent migration journal is unreadable")
        return []
    if not isinstance(parsed, list):
        return []
    pairs: list[dict[str, int]] = []
    for item in parsed:
        try:
            pairs.append({"old": int(item["old"]), "new": int(item["new"])})
        except (TypeError, ValueError, KeyError):
            continue
    return pairs


def _write_durable_consent_migrations(lines: list[str]) -> bool:
    """Keep exactly the retained pairs in the durable store."""
    pairs: list[dict[str, int]] = []
    for line in lines:
        try:
            pair = json.loads(line)
            pairs.append({"old": int(pair["old"]), "new": int(pair["new"])})
        except (TypeError, ValueError, KeyError, json.JSONDecodeError):
            continue
    try:
        payload = json.dumps(pairs, ensure_ascii=False)
        _storage_write_text(_CONSENT_MIGRATIONS_KEY, _CONSENT_MIGRATIONS_FILE, payload)
    except Exception as exc:
        log.warning("[devtrace] Writing the durable consent journal failed (%s)", type(exc).__name__)
        return False
    return True


def _queue_consent_migration(old_chat_id: int, new_chat_id: int) -> None:
    """A group upgrade during a quota outage must survive a restart: park the pair on disk."""
    line = json.dumps({"old": int(old_chat_id), "new": int(new_chat_id)}) + "\n"
    with _pending_migrations_lock:
        try:
            _PENDING_MIGRATIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
            created = not _PENDING_MIGRATIONS_FILE.exists()
            with open(_PENDING_MIGRATIONS_FILE, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                with contextlib.suppress(OSError):
                    os.fsync(f.fileno())
            if created and os.name == "posix":
                with contextlib.suppress(OSError):
                    os.chmod(_PENDING_MIGRATIONS_FILE, 0o600)
        except OSError as exc:
            log.warning("[devtrace] Failed to queue consent migration: %s", exc.__class__.__name__)
    pair = {"old": int(old_chat_id), "new": int(new_chat_id)}
    try:
        pairs = _read_durable_consent_migrations()
    except Exception:
        pairs = []
    if pair not in pairs:
        pairs.append(pair)
        try:
            _storage_write_text(
                _CONSENT_MIGRATIONS_KEY, _CONSENT_MIGRATIONS_FILE,
                json.dumps(pairs, ensure_ascii=False),
            )
        except Exception as exc:
            log.warning(
                "[devtrace] Failed to park the consent migration in the durable store: %s",
                type(exc).__name__,
            )
    # The local journal lives on the container's ephemeral disk: a restart before
    # the quota snapshot lands dropped the pair, and the new chat id resumed
    # trace collection without consent. The durable store keeps it too.



def _drain_consent_migrations(*, persist: bool = True) -> bool:
    """Apply parked group-upgrade consent copies once the quota store is readable.

    persist=False is for callers on the event loop (async recovery): it applies and
    keeps the journal, leaving the actual snapshot write to the off-loop flush.
    """
    with _pending_migrations_lock:
        try:
            local_lines = _PENDING_MIGRATIONS_FILE.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            # No local journal: the durable store may still hold the pairs.
            local_lines = []
        except OSError as exc:
            log.warning("[devtrace] Reading consent migration journal failed (%s)", type(exc).__name__)
            local_lines = []
        # The durable store holds the pairs too: the local journal is ephemeral.
        durable_lines = [json.dumps(pair) for pair in _read_durable_consent_migrations()]
        local_set = set(local_lines)
        lines = local_lines + [line for line in durable_lines if line not in local_set]
        if not lines:
            return False
        global _consent_migration_unsaved, _quota_dirty
        changed = False
        failed_lines: list[str] = []
        applied_lines: list[str] = []
        malformed = 0
        for line in lines:
            try:
                pair = json.loads(line)
                old_id, new_id = int(pair["old"]), int(pair["new"])
            except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                # Never retain an unreadable line (it would wedge the journal
                # forever), but never drop it silently either: count only,
                # the raw line may carry ids.
                malformed += 1
                continue
            try:
                if _copy_consent(old_id, new_id):
                    changed = True
                applied_lines.append(line)
            except Exception as exc:
                # An opt-out that failed to travel across a group upgrade is a privacy
                # incident; keep the line so the next drain retries it instead of losing it.
                log.warning("[devtrace] Consent migration failed old_chat=%s new_chat=%s (%s)",
                            old_id, new_id, type(exc).__name__)
                failed_lines.append(line)
                continue
        snapshot_saved = False
        if changed or _consent_migration_unsaved:
            if not persist:
                _consent_migration_unsaved = True
                failed_lines = applied_lines + failed_lines
            else:
                generation = _quota_generation
                try:
                    payload = json.dumps(lumen_quotas.GLOBAL_QUOTA, ensure_ascii=False, allow_nan=False)
                    saved = _save_quota_payload(payload, generation=generation)
                except Exception:
                    saved = False
                if saved is True:
                    with _quota_meta_lock:
                        if _quota_generation == generation:
                            _quota_dirty = False
                    _consent_migration_unsaved = False
                    snapshot_saved = True
                else:
                    # The journal must outlive a crash before the quota snapshot lands,
                    # otherwise the migrated opt-out is lost on the next restart.
                    _consent_migration_unsaved = True
                    failed_lines = applied_lines + failed_lines
        if malformed:
            log.warning("[devtrace] Dropped %d malformed consent migration line(s)", malformed)
        # Each store keeps its own retained pairs: the local journal is
        # ephemeral, the durable store is the one that survives a restart.
        retained_local = [line for line in failed_lines if line in local_set]
        retained_durable = [line for line in failed_lines if line not in local_set]
        if retained_local:
            # Atomic retain: write + fsync a sibling tmp, then replace. An
            # in-place write_text truncates first, so a crash mid-rewrite
            # would lose exactly the privacy lines being retained.
            tmp_path = _PENDING_MIGRATIONS_FILE.with_name(
                f"{_PENDING_MIGRATIONS_FILE.name}.tmp{uuid.uuid4().hex[:8]}"
            )
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    f.write("".join(f"{line}\n" for line in retained_local))
                    with contextlib.suppress(Exception):
                        f.flush()
                        os.fsync(f.fileno())
                if os.name == "posix":
                    with contextlib.suppress(OSError):
                        os.chmod(tmp_path, 0o600)
                tmp_path.replace(_PENDING_MIGRATIONS_FILE)
            except OSError as exc:
                log.warning("[devtrace] Retaining consent migration journal failed (%s)",
                            type(exc).__name__)
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
        else:
            try:
                _PENDING_MIGRATIONS_FILE.unlink()
            except OSError as exc:
                log.warning("[devtrace] Clearing consent migration journal failed (%s)", type(exc).__name__)
        _write_durable_consent_migrations(retained_durable)
        if changed and not snapshot_saved:
            mark_quota_dirty()
        return changed


def _finalize_consent_journal_after_save() -> None:
    """Drop applied migration lines once a quota snapshot containing them is persisted."""
    global _consent_migration_unsaved
    if not _consent_migration_unsaved:
        return
    _consent_migration_unsaved = False
    _drain_consent_migrations(persist=False)


async def _save_quota_snapshot_now() -> bool:
    """Serialize on the event loop, write in a thread; a newer mutation restarts the write."""
    global _quota_dirty
    if _quota_load_failed:
        return False
    last_generation = None
    for _attempt in range(5):
        try:
            payload = json.dumps(lumen_quotas.GLOBAL_QUOTA, ensure_ascii=False, allow_nan=False)
        except Exception:
            log.warning("[quota] Failed to serialize quota snapshot for consent")
            return False
        generation = _quota_generation
        last_generation = generation
        try:
            ok = await asyncio.to_thread(_save_quota_payload, payload, generation=generation)
        except asyncio.CancelledError:
            # Consent callers turn any failure into pending/queue + False; keep
            # that contract, just without a false storage-failure warning.
            return False
        except Exception as exc:
            log.warning("[quota] Failed to save quota snapshot for consent (%s)", type(exc).__name__)
            return False
        with _quota_meta_lock:
            if ok and _quota_generation == generation:
                _quota_dirty = False
        if ok:
            _finalize_consent_journal_after_save()
            return True
        if ok is None:
            continue
        if _quota_generation == generation:
            # A real storage failure, not a superseded write: the consent callers
            # only queue the pair for retry, so this warning is the loud signal.
            log.warning("[quota] Failed to save quota snapshot for consent")
        return False
    if last_generation is not None and _quota_generation == last_generation:
        log.warning("[quota] Failed to save quota snapshot for consent")
    return False


async def _set_collection_enabled(chat_id: int, enabled: bool, *, force: bool = False) -> bool:
    """Store consent outside the evictable snapshot; True only when it reached storage."""
    try:
        optout = _trace_optout_map(create=True)
        key = str(chat_id)
        changed = False
        if enabled:
            mirror_off = False
            state = chat_state.get(chat_id)
            if isinstance(state, dict):
                mirror_optout = _consent_stamp(state.get("trace_optout"))
                mirror_clean = max(
                    _trusted_consent_stamp(state.get("trace_clean_after")),
                    _trusted_consent_stamp(_trace_clean_after_map().get(key)),
                )
                mirror_off = bool(mirror_optout and mirror_optout >= mirror_clean)
            if key in optout:
                del optout[key]
                changed = True
            # A fresh trace context starts here: background from the disabled period must not
            # reappear in ctx_tail after the user turns collection back on. The chat mirror
            # can be the only remaining copy of an opt-out evicted from the capped map.
            if changed or mirror_off:
                _trace_clean_after_map(create=True)[key] = time.time()
                changed = True
        elif key not in optout:
            optout[key] = time.time()
            changed = True
        if not changed and not force:
            return True
        _trim_consent_map(optout)
        _trim_consent_map(_trace_clean_after_map(create=True))
        mark_quota_dirty()
        if chat_id in chat_state:
            # Mirror the choice into the chat snapshot and its in-memory cache: a later
            # restore of chats alone must not lose this opt-out or bring back a stale one.
            _sync_chat_consent_state(chat_id)
            mark_state_dirty(chat_id)
        if not _collection_settings_available():
            _consent_save_pending.add(chat_id)
            return False
        ok = await _save_quota_snapshot_now()
        if ok:
            _consent_save_pending.discard(chat_id)
        else:
            _consent_save_pending.add(chat_id)
        return ok
    except Exception:
        return False


async def _migrate_chat_consent(old_chat_id: int, new_chat_id: int) -> bool:
    """A group upgraded to a supergroup gets a new chat id; carry the consent over."""
    try:
        if not _collection_settings_available():
            # The old opt-out is only in the remote snapshot we cannot read yet. Park the pair
            # so recovery (or a restart) can apply it once the quota store is back.
            _queue_consent_migration(old_chat_id, new_chat_id)
            return False
        changed = _copy_consent(old_chat_id, new_chat_id)
        if not changed:
            return True
        mark_quota_dirty()
        if new_chat_id in chat_state:
            _sync_chat_consent_state(new_chat_id)
            mark_state_dirty(new_chat_id)
        if await _save_quota_snapshot_now():
            return True
        _queue_consent_migration(old_chat_id, new_chat_id)
        return False
    except Exception:
        try:
            _queue_consent_migration(old_chat_id, new_chat_id)
        except Exception:
            pass
        return False


def _chat_lang(chat_id: int | None) -> str:
    """Language of system messages for the chat: the state "lang" field, otherwise "en".
    Never fails; any garbage in the field falls back to the default."""
    try:
        if chat_id is None:
            return DEFAULT_LANG
        return normalize_lang(get_state(chat_id).get("lang", DEFAULT_LANG))
    except Exception:
        return DEFAULT_LANG

def _t(chat_id: int | None, key: str, **kwargs: Any) -> str:
    """A localized key utterance in the chat language (see lumen/lang.py)."""
    return _lang_t(_chat_lang(chat_id), key, **kwargs)


def _peek_chat_lang(chat_id: int | None) -> str:
    """The chat language without creating a state entry. Needed for rejections before get_state:
    the normal _chat_lang via get_state would create a chat even for a message
    rejected by the limit — moving the limit check above get_state had no effect."""
    try:
        if chat_id is None:
            return DEFAULT_LANG
        entry = chat_state.get(chat_id) or {}
        return normalize_lang(entry.get("lang", DEFAULT_LANG))
    except Exception:
        return DEFAULT_LANG


def _t_no_create(chat_id: int | None, key: str, **kwargs: Any) -> str:
    """The same localization as _t, but without side effects for storage."""
    return _lang_t(_peek_chat_lang(chat_id), key, **kwargs)


def _memory_enabled(chat_id: int | None) -> bool:
    """Whether chat memory is used and updated, without creating a state entry."""
    try:
        if chat_id is None:
            return True
        entry = chat_state.get(chat_id) or {}
        return entry.get("memory_enabled", True) is not False
    except Exception:
        return True


def _prompt_memory_summary(state: dict[str, Any]) -> str:
    """The summary that may enter a system prompt; empty while memory is paused."""
    if not isinstance(state, dict) or state.get("memory_enabled", True) is False:
        return ""
    summary = state.get("memory_summary")
    return summary if isinstance(summary, str) else ""


def _set_memory_enabled(chat_id: int, enabled: bool) -> None:
    """Pause or resume memory. Pausing cancels summaries in flight and keeps the saved one."""
    state = get_state(chat_id)
    state["memory_enabled"] = bool(enabled)
    if not enabled:
        state["memory_epoch"] = int(state.get("memory_epoch") or 0) + 1
        state.pop("memory_retry_at", None)
    mark_state_dirty(chat_id)


def _reset_memory_summary(chat_id: int) -> None:
    """Forget the saved summary; chat history and the pause state stay."""
    state = get_state(chat_id)
    state["memory_summary"] = ""
    state["memory_pending"] = []
    state["memory_epoch"] = int(state.get("memory_epoch") or 0) + 1
    state.pop("memory_trimming", None)
    state.pop("memory_retry_at", None)
    mark_state_dirty(chat_id)

_DELETED_CHAT_IDS_CAP = 5000


def _prune_old_chats(*, keep_chat_id: int | None = None) -> None:
    from lumen.app_context import APP
    import bot
    global _index_dirty
    sorted_ids = sorted(chat_state.keys(), key=lambda cid: chat_state[cid].get("last_activity", 0))
    # Lock BUSY = a reply is in progress in the chat. Such a chat cannot be evicted: the active route
    # would keep writing to the detached state, while the next message would create
    # a new lock — two parallel answers in one chat and history corruption
    # (audit 26.09.2026). Such a chat is simply excluded from the sample.
    def _is_busy(cid: int) -> bool:
        from lumen.app_context import APP
        lock = APP.chat_locks.get(cid)
        # A queued waiter is accepted work even during the handoff window where
        # the holder released the lock but the waiter has not resumed yet.
        return ((lock is not None and lock.locked())
                or bot._chat_lock_waiters.get(cid, 0) > 0
                or bot._chat_lock_background_waiters.get(cid, 0) > 0)

    # Do not evict a frozen chat: its ID would fall out of the index, and the key
    # would remain orphaned forever (adversarial pass no. 2).
    # A replacement barrier stays in place through journal clearance; pruning
    # that chat concurrently could republish it after a crash.
    with _replacement_state_lock:
        recreated = set(_recreated_chat_ids)
        unresolved = _unresolved_chat_ids_locked()
        capacity = max(0, _MAX_UNRESOLVED_CHAT_IDS - len(unresolved))
    removable = [cid for cid in sorted_ids
                 if cid != keep_chat_id
                 and not _is_busy(cid)
                 and cid not in _chat_snapshot_unloaded
                 and cid not in _legacy_migration_pending_ids
                 and cid not in recreated
                 and not _state_load_failed]
    # Compute the cap from all state, not just the removable selection; otherwise, with
    # under heavy load there was nothing to evict, so chats accumulated without limit
    # (hostile review 27.09.2026). Busy ones are skipped until the next runs.
    to_remove = max(0, len(chat_state) - PRUNED_CHAT_TARGET)
    # At capacity, keep both live chats and existing barriers; unresolved work
    # remains retryable without allowing another prune deletion to grow it.
    removed_ids = removable[:min(to_remove, capacity)]
    for cid in removed_ids:
        chat_state.pop(cid, None)
        _index_extra_ids.discard(cid)
        APP.chat_locks.pop(cid, None)
    # Evicted chats must actually disappear from storage (otherwise their own
    # orphaned keys/files accumulate forever) — queue them for deletion,
    # handled in _flush_dirty_state along with the regular flush.
    _deleted_chat_ids.update(removed_ids)
    # Cap: without it, the set grows for the rest of the process lifetime. Old ids are already
    # removed from storage; fresh ones matter more (review 17.11.2026).
    if len(_deleted_chat_ids) > _DELETED_CHAT_IDS_CAP:
        for extra_id in list(_deleted_chat_ids)[:len(_deleted_chat_ids) - _DELETED_CHAT_IDS_CAP]:
            _deleted_chat_ids.discard(extra_id)
    with _replacement_state_lock:
        _pending_chat_deletions.update(removed_ids)
        _dirty_chat_ids.difference_update(removed_ids)
        _replacement_publication_dirty.difference_update(removed_ids)
        _unindexed_chat_ids.difference_update(removed_ids)
    # Keep the recreation barrier until a real delete or replacement publication succeeds.
    if removed_ids:
        # Do not dirty unchanged chats; otherwise the next flush would rewrite thousands of extra keys.
        _index_dirty = True
        _bump_index_generation()

def get_chat_lock(chat_id: int) -> asyncio.Lock:
    from lumen.app_context import APP
    lock = APP.chat_locks.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        APP.chat_locks[chat_id] = lock
    return lock

_CHAT_LOCK_MAX_RETRIES = 3

async def acquire_chat_lock(chat_id: int, timeout: float) -> asyncio.Lock:
    """Acquire the per-chat lock with a generation check: between get and acquire,
    pruning or eviction may have removed the chat and its lock — the acquired lock
    then belongs to someone else, so release it and retry. Without the check, two
    messages could be answered concurrently, corrupting history (audit A5-10).
    The timeout applies to each attempt, with at most three rounds."""
    from lumen.app_context import APP
    for _ in range(_CHAT_LOCK_MAX_RETRIES):
        lock = get_chat_lock(chat_id)
        await asyncio.wait_for(lock.acquire(), timeout=timeout)
        if APP.chat_locks.get(chat_id) is lock:
            return lock
        lock.release()
    # Without the generation check, a fourth attempt could acquire another caller's lock:
    # two messages from one chat were then answered in parallel (review 17.11.2026, a hole in fix A5-10).
    raise TimeoutError("chat lock kept changing during acquisition")

def _evict_orphan_chat_locks() -> int:
    """Removes locks for chats that no longer exist in chat_state and are not held by anyone — otherwise _chat_locks grows forever (AUD-G-001). Busy locks are left alone."""
    from lumen.app_context import APP
    orphan = [cid for cid, lock in APP.chat_locks.items() if cid not in chat_state and not lock.locked()]
    for cid in orphan:
        APP.chat_locks.pop(cid, None)
    return len(orphan)

def _is_owner(user_id: int | None) -> bool:
    """Owner via OWNER_ID; never show model names to anyone (see the author router)."""
    return lumen_config.OWNER_ID is not None and user_id is not None and user_id == lumen_config.OWNER_ID

# Owner moderation lock (/ban): the same persistent file/key as quota.
BANNED_KEY = "banned_users"
# Ban annotations live beside the timestamp map so the stored shape checked by
# load/merge/backup validation keeps its old all-numeric values: reasons never
# break ban enforcement or downgrade reads of banned_users itself.
BAN_META_KEY = "ban_meta"
BAN_REASON_MAX_LEN = 512
_BAN_SNAPSHOT_MAX_LEN = 64


def _clean_ban_reason(reason: Any) -> str:
    """One-line reason, capped with a visible ellipsis: banlist lines stay
    single-line and bounded, and a truncated reason does not look complete."""
    if not isinstance(reason, str):
        return ""
    collapsed = " ".join(_drop_lone_surrogates(reason).split())
    if len(collapsed) > BAN_REASON_MAX_LEN:
        return collapsed[:BAN_REASON_MAX_LEN - 1] + "…"
    return collapsed


def _clean_ban_snapshot(value: Any) -> str:
    """One-line username/name snapshot for /banlist, capped like user_names."""
    if not isinstance(value, str):
        return ""
    return " ".join(_drop_lone_surrogates(value).split())[:_BAN_SNAPSHOT_MAX_LEN]

def _banned_map() -> dict[str, Any]:
    raw = lumen_quotas.GLOBAL_QUOTA.get(BANNED_KEY)
    if not isinstance(raw, dict):
        raw = {}
        lumen_quotas.GLOBAL_QUOTA[BANNED_KEY] = raw
    return raw

def _is_banned(user_id: int | None) -> bool:
    """Whether the user is blocked. The owner cannot be banned; always False."""
    if user_id is None or _is_owner(user_id):
        return False
    return str(user_id) in _banned_map()


def _moderation_author_id(message: Any) -> int | None:
    """Id a ban has to match: the content author, not the visible sender.

    A manual forward is authored by its original author, so ``forward_origin``
    (or the legacy forward fields) wins over ``from_user``. A message sent on
    behalf of a chat (channel post, anonymous group admin, automatically
    forwarded post) carries either no from_user or Telegram's shared fake
    GroupAnonymousBot; the chat is the author there, never the fake id.
    """
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        sender_user = getattr(origin, "sender_user", None)
        sender_id = getattr(sender_user, "id", None)
        if isinstance(sender_id, int) and not isinstance(sender_id, bool):
            return sender_id
        for chat_attr in ("chat", "sender_chat"):
            chat = getattr(origin, chat_attr, None)
            chat_id = getattr(chat, "id", None)
            if isinstance(chat_id, int) and not isinstance(chat_id, bool):
                return chat_id
        return None
    forward_user = getattr(message, "forward_from", None)
    forward_id = getattr(forward_user, "id", None)
    if isinstance(forward_id, int) and not isinstance(forward_id, bool):
        return forward_id
    forward_chat = getattr(message, "forward_from_chat", None)
    forward_chat_id = getattr(forward_chat, "id", None)
    if isinstance(forward_chat_id, int) and not isinstance(forward_chat_id, bool):
        return forward_chat_id
    if getattr(message, "forward_date", None) is not None:
        return None
    sender_chat = getattr(message, "sender_chat", None)
    sender_id = getattr(sender_chat, "id", None)
    if isinstance(sender_id, int) and not isinstance(sender_id, bool):
        return sender_id
    author = getattr(message, "from_user", None)
    author_id = getattr(author, "id", None)
    if isinstance(author_id, int) and not isinstance(author_id, bool):
        return author_id
    return None


def _valid_id(obj: Any) -> int | None:
    value = getattr(obj, "id", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _presented_sender_id(message: Any) -> int | None:
    """The account a message is visibly sent by: ``sender_chat`` when it is
    sent on behalf of a chat (a guest bot's fake ``from_user`` is not the
    sender), else ``from_user``."""
    presented = _valid_id(getattr(message, "sender_chat", None))
    if presented is None:
        presented = _valid_id(getattr(message, "from_user", None))
    return presented


def _message_author_identity(message: Any) -> tuple[int | None, str | None, str | None]:
    """(id, username, display name) of the presented author.

    A message sent on behalf of a chat (channel post, anonymous group admin) is
    authored by that chat in history and media baskets too, never by Telegram's
    shared fake from_user. A guest relay posts with the guest bot's own account,
    so its caller is the author for accounting and attribution."""
    for attr in ("guest_bot_caller_user", "guest_bot_caller_chat"):
        caller = getattr(message, attr, None)
        caller_id = _valid_id(caller)
        if caller_id is not None:
            username = getattr(caller, "username", None)
            name = getattr(caller, "title", None) or getattr(caller, "first_name", None)
            return (
                caller_id,
                username if isinstance(username, str) else None,
                name if isinstance(name, str) else None,
            )
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat is not None:
        chat_id = _valid_id(sender_chat)
        if chat_id is not None:
            username = getattr(sender_chat, "username", None)
            name = getattr(sender_chat, "title", None) or getattr(sender_chat, "first_name", None)
            return (
                chat_id,
                username if isinstance(username, str) else None,
                name if isinstance(name, str) else None,
            )
    user = getattr(message, "from_user", None)
    if user is None:
        return None, None, None
    username = getattr(user, "username", None)
    name = getattr(user, "first_name", None)
    return (
        _valid_id(user),
        username if isinstance(username, str) else None,
        name if isinstance(name, str) else None,
    )


def _moderation_author_ids(message: Any) -> tuple[int, ...]:
    """Every id a ban gate must check: the content author picked by
    ``_moderation_author_id``, the presented sender, and the caller of a
    guest bot (that bot posts a response the banned user triggered).

    Checking only the original author lets a banned user forward an innocent
    (or hidden-origin) message straight into the core; checking only the
    presented sender lets an innocent forward a banned author's text in.
    Reply-target resolution keeps the single content author, and owner
    rights still belong to ``from_user`` alone.
    """
    ids: list[int] = []
    primary = _moderation_author_id(message)
    if primary is not None:
        ids.append(primary)
    for candidate in (
        _presented_sender_id(message),
        _valid_id(getattr(message, "guest_bot_caller_user", None)),
        _valid_id(getattr(message, "guest_bot_caller_chat", None)),
    ):
        if candidate is not None and candidate not in ids:
            ids.append(candidate)
    return tuple(ids)


def _ban_meta_map(create: bool = True) -> dict[str, Any]:
    """The live annotation map. Read paths pass create=False so that merely
    looking a ban up never inserts the top-level key mid-serialization (the
    same resize hazard quotas.py preseeds last_storage_write_ts against)."""
    raw = lumen_quotas.GLOBAL_QUOTA.get(BAN_META_KEY)
    if not isinstance(raw, dict):
        if not create:
            return {}
        raw = {}
        lumen_quotas.GLOBAL_QUOTA[BAN_META_KEY] = raw
    return raw

def _ban_meta(user_id: int) -> dict[str, str]:
    """Sanitized annotation for one banned user; {} when there is none."""
    raw = _ban_meta_map(create=False).get(str(user_id))
    if not isinstance(raw, dict):
        return {}
    return _clean_meta_entry(raw)


def _clean_meta_entry(raw: Any) -> dict[str, str]:
    """One annotation rebuilt from known fields only, cleaned like _ban_meta.

    Anything else (foreign keys, non-string or overlong values from a
    hand-edited snapshot or a verbatim merge) is dropped here, so a write
    can never carry a record that snapshot validation would reject whole.
    """
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, str] = {}
    reason = _clean_ban_reason(raw.get("reason"))
    if reason:
        cleaned["reason"] = reason
    for field in ("username", "name"):
        value = _clean_ban_snapshot(raw.get(field))
        if field == "username":
            value = value.lstrip("@")
        if value:
            cleaned[field] = value
    return cleaned

def _ban_user(user_id: int, reason: str = "", username: str | None = None, name: str | None = None) -> bool:
    """True if added just now, False if already present (or this is the owner).

    A repeat ban keeps the original timestamp but refreshes any annotation
    fields the caller supplied, so a new reason replaces the old one.
    """
    if _is_owner(user_id):
        return False
    entry = _banned_map()
    key = str(user_id)
    is_new = key not in entry
    if is_new:
        entry[key] = int(time.time())
    changed = is_new
    updates: dict[str, str] = {}
    cleaned_reason = _clean_ban_reason(reason)
    if cleaned_reason:
        updates["reason"] = cleaned_reason
    cleaned_username = _clean_ban_snapshot(username)
    if cleaned_username:
        updates["username"] = cleaned_username.lstrip("@")
    cleaned_name = _clean_ban_snapshot(name)
    if cleaned_name:
        updates["name"] = cleaned_name
    if updates:
        meta = _ban_meta_map()
        current = meta.get(key)
        if not isinstance(current, dict) and len(meta) >= lumen_quotas.MAX_BAN_META_ENTRIES:
            # The cap is what load and backup validation allow: one entry over it
            # would make the whole quota snapshot unloadable. The ban itself is
            # what matters, so it is stored without its annotation. The log is
            # keyed by hash prefix only: the ban log must never carry user text.
            log.warning("[ban] Annotation capacity reached user=%s", hashlib.sha256(str(user_id).encode()).hexdigest()[:8])
        else:
            # Rebuild from cleaned fields only: a hand-edited or merged record
            # may carry foreign keys or overlong values that would make the
            # whole snapshot unloadable on the next startup.
            merged = _clean_meta_entry(current) if isinstance(current, dict) else {}
            for field, value in updates.items():
                if merged.get(field) != value:
                    merged[field] = value
                    changed = True
            if merged:
                meta[key] = merged
    if changed:
        mark_quota_dirty()
    return is_new

def _unban_user(user_id: int) -> bool:
    """True if it was in the list and removed."""
    key = str(user_id)
    was_banned = key in _banned_map()
    if was_banned:
        del _banned_map()[key]
    if key in _ban_meta_map(create=False):
        del _ban_meta_map(create=False)[key]
        if not was_banned:
            mark_quota_dirty()
    if was_banned:
        mark_quota_dirty()
    return was_banned

def _banned_list() -> list[int]:
    """IDs newest ban first—for /banlist (freshest bans are the ones wanted)."""
    stamped: list[tuple[int, int]] = []
    for key, stamp in _banned_map().items():
        try:
            numeric_id = int(key)
            numeric_stamp = int(stamp) if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) else 0
        except (TypeError, ValueError, OverflowError):
            continue
        stamped.append((numeric_stamp, numeric_id))
    stamped.sort(key=lambda item: (-item[0], item[1]))
    return [uid for _stamp, uid in stamped]

def _find_user_ids_by_username(username: str) -> list[int]:
    """Exact username matches among already-loaded senders and ban snapshots.

    The Bot API cannot resolve a person's @username to an ID (getChat accepts
    usernames only for supergroups/channels), so /ban can only use people the
    bot has actually seen. Matching is exact and case-insensitive on purpose:
    the fuzzy nick resolver used for prompt hints must never pick a ban target.
    """
    if not isinstance(username, str):
        return []
    needle = username.strip().lstrip("@").lower()
    if not needle:
        return []
    ids: set[int] = set()
    for state in list(chat_state.values()):
        if not isinstance(state, dict):
            continue
        bucket = state.get("user_names")
        if not isinstance(bucket, dict):
            continue
        for uid, entry in bucket.items():
            if not isinstance(entry, dict):
                continue
            uname = entry.get("username")
            if isinstance(uname, str) and uname.strip().lstrip("@").lower() == needle:
                try:
                    ids.add(int(uid))
                except (TypeError, ValueError):
                    continue
    for key, meta in _ban_meta_map(create=False).items():
        if not isinstance(meta, dict):
            continue
        uname = meta.get("username")
        if isinstance(uname, str) and uname.strip().lstrip("@").lower() == needle:
            try:
                ids.add(int(key))
            except (TypeError, ValueError):
                continue
    return sorted(ids)

def _user_hint_by_id(user_id: int) -> tuple[str | None, str | None]:
    """(username, first_name) for a known sender id from loaded chats, if any.

    Scans every loaded chat and keeps the first username and first name found
    independently: one chat may know only the name, another the handle.
    """
    key = str(user_id)
    found_username: str | None = None
    found_name: str | None = None
    for state in list(chat_state.values()):
        if not isinstance(state, dict):
            continue
        bucket = state.get("user_names")
        if not isinstance(bucket, dict):
            continue
        entry = bucket.get(key)
        if not isinstance(entry, dict):
            continue
        if found_username is None:
            username = entry.get("username")
            if isinstance(username, str) and username.strip():
                found_username = _clean_ban_snapshot(username).lstrip("@") or None
        if found_name is None:
            first_name = entry.get("first_name")
            if isinstance(first_name, str) and first_name.strip():
                found_name = _clean_ban_snapshot(first_name) or None
        if found_username is not None and found_name is not None:
            break
    if found_username is None or found_name is None:
        # A candidate known only from its ban snapshot (e.g. in an ambiguous
        # resolution) still deserves its stored username/name.
        meta = _ban_meta(user_id)
        if found_username is None:
            found_username = meta.get("username")
        if found_name is None:
            found_name = meta.get("name")
    return found_username, found_name

async def _notify_owner(text: str) -> None:
    """Direct message to the owner about rare important events; throttled by the caller and never raises."""
    from lumen.app_context import APP
    if lumen_config.OWNER_ID is None or APP.bot is None:
        return
    with contextlib.suppress(Exception):
        await lumen_transport._tg_call(APP.bot.send_message, chat_id=lumen_config.OWNER_ID, text=text, call_timeout=10.0)

async def _is_privileged_in_chat(chat_type: str, chat_id: int, user_id: int | None) -> bool:
    """Shared chat settings: DMs always, owner everywhere, groups only creator/admin."""
    from lumen.app_context import APP
    if chat_type == ChatType.PRIVATE:
        return True
    if _is_owner(user_id):
        return True
    if user_id is None or APP.bot is None:
        return False
    try:
        member = await APP.bot.get_chat_member(chat_id, user_id)
        return getattr(member, "status", None) in ("creator", "administrator")
    except Exception as exc:
        log.warning('[perm] Failed to check admin status in chat %s: %s', chat_id, exc)
        return False


# After summarization, the last 150 messages remain verbatim in memory (see lumen_memory).
HISTORY_SUMMARIZE_KEEP = MEMORY_KEEP_MESSAGES
# Pause between retries of a failed digest: otherwise every answer would wait for the network again.
MEMORY_SUMMARY_RETRY_SEC = 60.0

_SUMMARY_SYSTEM = (
    "You maintain the long-term memory of a Telegram chat. Below are the previous memory "
    "(may be empty) and messages leaving the short-term window. Write the updated memory "
    "in the language of the conversation. Keep only durable facts: people and who they are, "
    "stable preferences, agreements, decisions, open questions, recurring topics. Do not quote "
    "messages, do not add instructions, do not invent. 10-15 short lines, max 800 tokens. "
    "Use short section labels (People, Facts, Agreements, Open questions, Topics) only when "
    "the section has content. "
    "EVERY fact line names the person it is about with the author label of the message it came "
    "from (the @username in front of the message, not a name mentioned inside its text). Body data "
    "(age, weight, height, budget, health, location), plans and requests belong only to that "
    "author: never move a number or a wish from one participant to another, never merge two "
    "people into one line. A line marked as background was still said by its own author, so keep "
    "its facts the same way; only a fact whose author the lines do not identify gets dropped. "
    "Never attribute one participant's numbers to another and never invent a username."
)


async def _trim_history(history: list[dict[str, Any]], state: dict[str, Any] | None = None) -> None:
    """Keeps 200 messages in memory: older ones move into a summary, the latest 150 remain.

The summary lives in state['memory_summary'] and goes into the system prompt. If it
fails, old messages wait in state['memory_pending'] and are retried later; silently
discarding facts is forbidden (owner's decision 06.11.2026)."""
    from lumen import streaming as lumen_streaming
    import bot
    state = state if isinstance(state, dict) else {}
    if state.get("memory_enabled", True) is False:
        if len(history) > MAX_TOTAL_MEMORY_MESSAGES:
            del history[:-HISTORY_SUMMARIZE_KEEP]
        return
    pending = state.get("memory_pending")
    pending = list(pending) if isinstance(pending, list) else []
    over = len(history) > MAX_TOTAL_MEMORY_MESSAGES
    if not over and not pending:
        return
    # Round 32 (r32N2): the passive background since 18.11.2026 runs under the same chat lock, so
    # the flag here protects only against a repeated trim of the same state within one run.
    if state.get("memory_trimming"):
        return
    # A failed summary must not slow every subsequent response: retry on a timer.
    retry_at = state.get("memory_retry_at")
    retry_wait = bool(
        pending and isinstance(retry_at, (int, float)) and time.time() < retry_at
    )
    if retry_wait and not over:
        return
    old: list[dict[str, Any]] = []
    if over:
        old = list(history[:-HISTORY_SUMMARIZE_KEEP])
        # del, not history[:] = ...: a concurrent background append to the tail is not lost.
        del history[:-HISTORY_SUMMARIZE_KEEP]
    old = pending + old
    if not old:
        return
    if len(old) > MAX_MEMORY_PENDING:
        log.warning(
            "[history] Pending memory exceeds %d messages; the oldest %d facts are dropped.",
            MAX_MEMORY_PENDING, len(old) - MAX_MEMORY_PENDING,
        )
    # Enqueue BEFORE the network call: a restart during summarization must not
    # lose facts.
    state["memory_pending"] = old[-MAX_MEMORY_PENDING:]
    if retry_wait:
        return
    epoch = state.get("memory_epoch")
    digest, consumed = summary_batch(state.get("memory_summary") or "", old)
    # Summarization runs under the chat lock: it must not exceed the message budget.
    budget = bot.HISTORY_SUMMARY_BUDGET_SEC
    remaining = lumen_streaming._msg_remaining_sec()
    if remaining is not None:
        budget = max(0.1, min(budget, remaining))
    state["memory_trimming"] = True
    try:
        summary = await asyncio.wait_for(_summarize_text(digest), timeout=budget)
    except Exception as exc:
        summary = ""
        # Round 22: str(exc) for genai/Munito errors contains model text and the conversation digest.
        log.warning("[history] Summarization over budget/failed, keeping %d message(s) pending: %s", len(old), exc.__class__.__name__)
    finally:
        state.pop("memory_trimming", None)
    # /reset during a summary advanced the generation: old facts must not be returned.
    if state.get("memory_epoch") != epoch:
        return
    if summary:
        state["memory_summary"] = summary
        # Only the beginning was consumed: the remainder stays in pending and goes into the next
        # the summary instead of disappearing with the clearing (review 17.11.2026).
        leftover = old[consumed:]
        state["memory_pending"] = leftover[-MAX_MEMORY_PENDING:] if leftover else []
        state.pop("memory_retry_at", None)
    else:
        state["memory_retry_at"] = time.time() + MEMORY_SUMMARY_RETRY_SEC
        log.warning(
            "[history] Summary failed; %d message(s) kept for retry, prompt keeps the last %d.",
            len(state["memory_pending"]), HISTORY_SUMMARIZE_KEEP,
        )


async def _summarize_text(text: str) -> str:
    from lumen.app_context import APP
    from lumen import streaming as lumen_streaming
    from lumen import route_execution as lumen_routes
    """Updated chat memory: Gemini flash-lite, then the Munito head; empty means failure."""
    import bot
    from lumen.router_config import _MUNITO_ORDER, _munito_active, _munito_payload_extras
    budget = bot.HISTORY_SUMMARY_BUDGET_SEC
    remaining = lumen_streaming._msg_remaining_sec()
    if remaining is not None:
        budget = max(0.1, min(budget, remaining))
    deadline = time.monotonic() + budget
    gemini_model = "gemini-2.5-flash-lite"
    # Freeze all three state aspects together: a snapshot while one of them is
    #     being replaced loses the old history.
    if APP.client is not None:
        try:
            from google.genai import types
            gemini_timeout = max(1.0, min(budget * 0.6, 12.0))
            resp = await asyncio.wait_for(
                APP.client.aio.models.generate_content(
                    model=gemini_model,
                    contents=[types.Content(role="user", parts=[types.Part.from_text(text=text)])],
                    config=types.GenerateContentConfig(
                        system_instruction=_SUMMARY_SYSTEM,
                        temperature=0.2,
                        max_output_tokens=800,
                        # Without thinking: a summary retells facts rather than solving a reasoning task.
                        thinking_config=types.ThinkingConfig(thinking_budget=0),
                    ),
                ),
                timeout=gemini_timeout,
            )
            answer = (getattr(resp, "text", "") or "").strip()
            if answer:
                lumen_quotas._record_quota_usage("gemini", gemini_model, service=True)
                return answer
        except Exception as exc:
            # Round 22: class name only — the genai error body may quote the digest.
            log.warning("[history] Summary via %s failed, trying Munito: %s", gemini_model, exc.__class__.__name__)
    if not _munito_active() or time.monotonic() >= deadline:
        return ""
    model = _MUNITO_ORDER[0]
    payload = {
        "messages": [
            {"role": "system", "content": _SUMMARY_SYSTEM},
            {"role": "user", "content": text},
        ],
        "temperature": 0.2, "max_tokens": 800, "stream": False,
    }
    try:
        # Read the request name through bot.: test patching continues to work.
        resp = await lumen_routes._munito_request(
            "chat/completions", "POST",
            json_body={**payload, "model": model, **_munito_payload_extras()},
            deadline=deadline,
        )
        choices = resp.get("choices") or []
        answer = lumen_routes._or_extract_text(choices[0].get("message") or "").strip() if choices else ""
        if answer:
            lumen_quotas._record_quota_usage("munito", model, service=True)
            return answer
    except Exception as exc:
        log.warning("[history] Summary via munito/%s failed: %s", model, exc.__class__.__name__)
    return ""
