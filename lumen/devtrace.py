"""Always-on JSONL trace of requests and responses for debugging, with a per-chat opt-out."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("bot")

# Schema version. v2 adds hashed identities, an event id and inbound events;
# readers must keep accepting v1 records without these fields.
_TRACE_VERSION = 2
_DEFAULT_MAX_BYTES = 20 * 1024 * 1024
_BACKUPS = 3
TAIL_HARD_CAP = 1000
_USER_CLIP = 2000
_REPLY_CLIP = 4000
_CTX_TAIL_LINES = 3
_CTX_CLIP = 500
_ERROR_CLIP = 500
_WRITE_ERROR_LOG_INTERVAL_SEC = 60.0
_last_write_error_log_ts = 0.0

# Real usernames are not stored. Handles inside chat text are folded into
# "@user"; the numeric ids are kept only as salted hashes for correlation.
_HANDLE_RE = re.compile(r"(?<![\w@])@[A-Za-z0-9_]{4,64}")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def _trace_salt() -> str:
    explicit = (os.getenv("DEV_TRACE_SALT", "") or "").strip()
    if explicit:
        return explicit
    try:
        from lumen import config as lumen_config
        # config.py keeps the derived value in the private name; the public
        # ADMIN_SECRET_SEED is not exported, so the previous lookup always fell
        # back to a constant salt and made the hashes brute-forceable.
        return (getattr(lumen_config, "_ADMIN_SECRET_SEED", "") or "").strip()
    except Exception:
        return ""


def _hash_id(value: object) -> str:
    if value is None or value == "":
        return ""
    salt = _trace_salt()
    if not salt:
        # Without a salt the hash is reversible for numeric ids; do not pretend
        # otherwise. Production requires ADMIN_SECRET_SEED and config derives one.
        return ""
    return hmac.new(salt.encode("utf-8"), str(value).encode("utf-8"),
                    hashlib.sha256).hexdigest()[:16]


def _scrub_pii(text: str) -> str:
    return _EMAIL_RE.sub("<email>", _HANDLE_RE.sub("@user", text or ""))


def _make_private(path: Path) -> None:
    """The trace holds chat text; owner-only on POSIX. Cheap enough to run after every write."""
    if os.name != "posix":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def enabled() -> bool:
    """Global gate for /devtrace: per-chat consent is checked per record; a quota outage fails closed."""
    try:
        from lumen.chat_state import _collection_settings_available
        return _collection_settings_available()
    except Exception:
        return False


def _collection_allowed(chat_id: object) -> bool:
    """False when the chat opted out or its setting is unknown: never guess in favour of writing."""
    if not isinstance(chat_id, int) or isinstance(chat_id, bool):
        return False
    try:
        from lumen.chat_state import _collection_enabled
        return _collection_enabled(chat_id)
    except Exception:
        return False


def trace_path() -> Path:
    explicit = os.getenv("DEV_TRACE_PATH", "").strip()
    if explicit:
        return Path(explicit)
    # Next to bot.log: in tests, BOT_LOG_PATH already points to a temporary directory.
    base = os.path.dirname(os.getenv("BOT_LOG_PATH", "/app/bot.log")) or "/app"
    return Path(base) / "devtrace.jsonl"


def max_bytes() -> int:
    try:
        value = int(os.getenv("DEV_TRACE_MAX_BYTES", str(_DEFAULT_MAX_BYTES)).strip())
    except (TypeError, ValueError):
        return _DEFAULT_MAX_BYTES
    # Junk and zeros in env would cause rotation on every line.
    return value if value >= 1024 else _DEFAULT_MAX_BYTES


def _clip(text: str, limit: int) -> str:
    if not isinstance(text, str):
        text = str(text)
    return text if len(text) <= limit else text[:limit]


def _current_secrets() -> tuple[str, ...]:
    # Lazy import: bot imports this module, and the top level would create a cycle.
    try:
        import bot as _bot
        getter = getattr(_bot, "_current_log_secrets", None)
        if callable(getter):
            return tuple(getter())
    except Exception:
        pass
    return ()


def _scrub(text: str) -> str:
    for secret in _current_secrets():
        if secret:
            text = text.replace(secret, "<REDACTED>")
    return _scrub_pii(text)


def _append(kind: str, payload: dict) -> bool:
    if not _collection_allowed(payload.get("chat_id")):
        return False
    # The numeric id is needed only for the consent lookup above. It is not
    # written: in a private chat it equals the user's Telegram id, so keeping it
    # would defeat the salted hash that is stored instead.
    payload.pop("chat_id", None)
    try:
        payload["ts"] = datetime.now(timezone.utc).isoformat()
        payload["kind"] = kind
        payload["v"] = _TRACE_VERSION
        payload["event_id"] = uuid.uuid4().hex
        path = trace_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size >= max_bytes():
            # Shift a small fixed number of backups instead of accumulating
            # files on the Space disk. The oldest copy is discarded.
            for index in range(_BACKUPS, 0, -1):
                older = Path(str(path) + f".{index}")
                newer = Path(str(path) + f".{index - 1}") if index > 1 else path
                try:
                    if older.exists():
                        older.unlink()
                    if newer.exists():
                        newer.rename(older)
                        _make_private(older)
                except OSError:
                    pass
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        _make_private(path)
        return True
    except Exception as exc:
        global _last_write_error_log_ts
        now = time.monotonic()
        if now - _last_write_error_log_ts >= _WRITE_ERROR_LOG_INTERVAL_SEC:
            _last_write_error_log_ts = now
            log.warning("[devtrace] Failed to append trace entry: %s", exc.__class__.__name__, exc_info=True)
        return False


def _route_names(route: list | None) -> list[str]:
    names = []
    for item in route or []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            names.append(f"{item[0]}:{item[1]}")
        else:
            names.append(str(item))
    return names


def _identity_fields(chat_id: int, user_id: int | None = None, *,
                     message_id: int | None = None, is_group: bool | None = None) -> dict:
    return {
        "chat_id": chat_id,
        "chat_hash": _hash_id(chat_id),
        "user_hash": _hash_id(user_id),
        "message_id": message_id,
        "is_group": is_group,
    }


def record_inbound(
    chat_id: int, user_id: int | None, text: str, *, message_id: int | None = None,
    is_group: bool | None = None, command: bool = False, media: str = "",
) -> bool:
    """Every incoming message or command, before routing: the single ingress event."""
    return _append("inbound", {
        **_identity_fields(chat_id, user_id, message_id=message_id, is_group=is_group),
        "text": _clip(_scrub(text or ""), _USER_CLIP),
        "command": bool(command),
        "media": (media or "")[:40],
    })


def record_passive(chat_id: int, text: str, *, is_private: bool = False, mentioned: bool = False,
                   user_id: int | None = None, message_id: int | None = None) -> bool:
    # Scrub first, then truncate: otherwise a secret in the tail would be silently cut off.
    return _append("passive", {
        **_identity_fields(chat_id, user_id, message_id=message_id, is_group=not is_private),
        "text": _clip(_scrub(text or ""), _USER_CLIP),
        "private": bool(is_private),
        "mentioned": bool(mentioned),
    })


def record_blocked(chat_id: int, *, reason: str, prompt_len: int = 0,
                   user_id: int | None = None) -> bool:
    # Do not log the text, only its length: the same prohibition as for the injection warning in logs.
    return _append("blocked", {
        **_identity_fields(chat_id, user_id),
        "reason": reason, "prompt_len": int(prompt_len),
    })


def record_answer(
    chat_id: int,
    *,
    user_text: str,
    route: list | None = None,
    provider: str = "",
    model: str = "",
    latency_ms: int = 0,
    reply: str = "",
    ctx_tail: list | None = None,
    flags: dict | None = None,
    user_id: int | None = None,
    message_id: int | None = None,
    is_group: bool | None = None,
) -> bool:
    tail = [_clip(_scrub(line), _CTX_CLIP) for line in (ctx_tail or []) if isinstance(line, str)]
    return _append("answer", {
        **_identity_fields(chat_id, user_id, message_id=message_id, is_group=is_group),
        "user": _clip(_scrub(user_text or ""), _USER_CLIP),
        "route": _route_names(route),
        "provider": provider or "",
        "model": model or "",
        "latency_ms": int(latency_ms),
        "ctx_tail": tail[-_CTX_TAIL_LINES:],
        "flags": dict(flags or {}),
        "reply": _clip(_scrub(reply or ""), _REPLY_CLIP),
    })


def record_failure(
    chat_id: int, *, user_text: str, route: list | None = None, error: str = "",
    latency_ms: int = 0, user_id: int | None = None, message_id: int | None = None,
    is_group: bool | None = None,
) -> bool:
    return _append("failure", {
        **_identity_fields(chat_id, user_id, message_id=message_id, is_group=is_group),
        "user": _clip(_scrub(user_text or ""), _USER_CLIP),
        "route": _route_names(route),
        "error": _clip(_scrub(error or ""), _ERROR_CLIP),
        "latency_ms": int(latency_ms),
    })


def _export_copy(item: dict) -> dict:
    """A v2 record with text fields scrubbed again, so a legacy raw line can never ship."""
    safe = dict(item)
    for field in ("text", "user", "reply", "error"):
        value = safe.get(field)
        if isinstance(value, str):
            safe[field] = _scrub_pii(value)
    tail = safe.get("ctx_tail")
    if isinstance(tail, list):
        safe["ctx_tail"] = [_scrub_pii(line) if isinstance(line, str) else line for line in tail]
    return safe


def read_since(since_ts: str = "", limit: int = 5000) -> list[dict]:
    """Events newer than since_ts, oldest first, across the current file and backups.

    Only schema v2 records are exported: v1 lines were written before id hashing
    and handle folding, so the archive refuses them rather than uploading raw
    handles on the first run. A malformed line is skipped.
    """
    try:
        cap = max(1, min(int(limit), 20000))
    except (TypeError, ValueError):
        cap = 5000
    path = trace_path()
    paths = [Path(str(path) + f".{index}") for index in range(_BACKUPS, 0, -1)] + [path]
    out: list[dict] = []
    for candidate in paths:
        if not candidate.exists():
            continue
        try:
            with open(candidate, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(item, dict):
                        continue
                    try:
                        version = int(item.get("v") or 1)
                    except (TypeError, ValueError):
                        version = 1
                    if version < 2:
                        continue
                    stamp = item.get("ts") or ""
                    if since_ts and stamp <= since_ts:
                        continue
                    out.append(_export_copy(item))
        except OSError:
            continue
    out.sort(key=lambda item: str(item.get("ts") or ""))
    return out[:cap]


def read_tail(n: int = 200) -> list[dict]:
    try:
        count = max(1, min(int(n), TAIL_HARD_CAP))
    except (TypeError, ValueError):
        count = 200
    try:
        path = trace_path()
        paths = [path] + [Path(str(path) + f".{index}") for index in range(1, _BACKUPS + 1)]
        out: list[dict] = []
        for candidate in paths:
            if len(out) >= count:
                break
            if not candidate.exists():
                continue
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    lines = f.readlines()
            except OSError:
                continue
            # From the end up to N valid entries: otherwise a broken line at the tail would consume the limit.
            for line in reversed(lines):
                if len(out) >= count:
                    break
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    out.append(item)
        return out[::-1]
    except OSError:
        return []
