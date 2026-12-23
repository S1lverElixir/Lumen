"""lumen/media_flow.py — downloads Telegram attachments and tracks media history.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Any

from lumen.chat_state import MAX_MEDIA_BUCKETS_PER_CHAT, MAX_MEDIA_RECENT_IDS
from lumen.media import (
    TGSTICKER_MIME,
    _sanitize_mime_type,
    _media_file_id_and_mime,
    _mime_suffix,
)
from lumen import limits as lumen_limits
from lumen import config as lumen_config
from lumen import errors as lumen_errors

log = logging.getLogger("bot")

class _MediaTooLargeError(RuntimeError):
    """The file exceeds the download cap: the caller responds to the user
    with clear text instead of blindly analyzing it (audit D1, 30.09.2026)."""
    def __init__(self, size_bytes: int, cap_bytes: int):
        self.size_bytes = size_bytes
        self.cap_bytes = cap_bytes
        super().__init__(f"file size {size_bytes} exceeds the {cap_bytes} byte download cap")

class _MediaPathError(RuntimeError):
    """getFile returned an empty file_path: neither size nor network; the class name is the diagnosis,
    and no text is needed in the log (round 26, critic C3)."""

async def _download_telegram_file_bytes(file_id: str, *, timeout: float | None = None, retries: int = 1) -> tuple[bytes, str]:
    # One getFile/download retry: a single proxy failure otherwise blinded the bot ("NOT_FOUND" in logs).
    from lumen.app_context import APP
    from lumen import transport_calls as lumen_transport_calls
    import bot
    last_exc: Exception | None = None
    min_stage_sec = 0.05
    for attempt in range(retries + 1):
        remaining = lumen_transport_calls._tg_message_budget_remaining()
        if remaining is not None and remaining <= min_stage_sec:
            last_exc = TimeoutError("message budget exhausted")
            break
        get_timeout = bot.TELEGRAM_GET_FILE_TIMEOUT
        if remaining is not None:
            get_timeout = max(min_stage_sec, min(get_timeout, remaining))
        try:
            file = await asyncio.wait_for(APP.bot.get_file(file_id), timeout=get_timeout)
            file_path = getattr(file, "file_path", None) or getattr(file, "path", None)
            if not file_path:
                raise _MediaPathError("File path is empty")
            declared_size = getattr(file, "file_size", None)
            if isinstance(declared_size, int) and declared_size > lumen_limits.TELEGRAM_DOWNLOAD_MAX_BYTES:
                # An up-front large size: no download, with an honest refusal above.
                raise _MediaTooLargeError(declared_size, lumen_limits.TELEGRAM_DOWNLOAD_MAX_BYTES)
            remaining = lumen_transport_calls._tg_message_budget_remaining()
            if remaining is not None and remaining <= min_stage_sec:
                raise TimeoutError("message budget exhausted")
            session = await lumen_transport_calls._get_telegram_session()
            url = f"{lumen_transport_calls.TELEGRAM_API_BASE_URL}/file/bot{lumen_config.BOT_TOKEN}/{file_path}"
            download_timeout = timeout or lumen_limits.TELEGRAM_MEDIA_TIMEOUT
            if remaining is not None:
                download_timeout = max(min_stage_sec, min(download_timeout, remaining))
            async with bot._media_download_slot(
                lumen_transport_calls._tg_message_budget_remaining()
            ):
                remaining = lumen_transport_calls._tg_message_budget_remaining()
                if remaining is not None and remaining <= min_stage_sec:
                    raise TimeoutError("message budget exhausted")
                if remaining is not None:
                    download_timeout = max(min_stage_sec, min(download_timeout, remaining))
                async with session.get(url, timeout=download_timeout) as resp:
                    resp.raise_for_status()
                    data = await _read_capped_telegram_body(resp, url)
                    mime = resp.headers.get("Content-Type", "application/octet-stream").split(";", 1)[0].strip()
            real_mime = _sanitize_mime_type(file_path, mime)
            return data, real_mime
        except _MediaTooLargeError:
            # A cap is not a network error: retrying is pointless, so re-raise immediately.
            raise
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                remaining_after = lumen_transport_calls._tg_message_budget_remaining()
                if remaining_after is not None and remaining_after <= min_stage_sec:
                    break
                # Round 25 (P-series panel): str/repr carried the node's Reason and URL with file_path into the log;
                # aiogram puts the node description in message. Status remains distinguishable by the name
                # of the class (in aiogram 3.34 it is TelegramNotFound, not TelegramNotFoundError),
                # and the pause - by retry_after=N (round 26, panel PB).
                retry_msg = lumen_errors._exc_struct_label(exc)
                log.warning('[media] Attempt %d/%d to download file_id %s failed, retrying in 0.5s: %s', attempt + 1, retries + 1, file_id, retry_msg)
                pause = 0.5
                if remaining_after is not None:
                    pause = min(pause, max(0.0, remaining_after - min_stage_sec))
                await asyncio.sleep(pause)
    # RuntimeError propagates up the stack to _exc_for_log, which prints str():
    # text must not be put into it, only the class and number.
    exc_str = lumen_errors._exc_struct_label(last_exc) if last_exc is not None else "unknown"
    # Round 26 (critic C3): the "Network error" prefix lied when the cause was not the network (empty
    # file_path). The class of the actual cause remains in the structural label.
    raise RuntimeError(f"Download failed in download_telegram_file_bytes: {exc_str}") from None

async def _read_capped_telegram_body(resp: Any, url: str) -> bytes:
    """Telegram response body with a cap: Content-Length lies or is absent —
    perform the same check while streaming (see the TikWM download cap)."""
    # Identify which file did not fit; otherwise an album of 10 files gives no
    # way to explain the refusal. A Telegram link contains the token in its path,
    # so replace the token as in the error texts above.
    safe_url = url.replace(lumen_config.BOT_TOKEN, "<TOKEN>") if lumen_config.BOT_TOKEN else url
    content_length = resp.headers.get("Content-Length")
    if content_length is not None:
        try:
            if int(content_length) > lumen_limits.TELEGRAM_DOWNLOAD_MAX_BYTES:
                log.warning("[media] Telegram file over the cap by Content-Length: %s", safe_url)
                raise _MediaTooLargeError(int(content_length), lumen_limits.TELEGRAM_DOWNLOAD_MAX_BYTES)
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.content.iter_chunked(65536):
        total += len(chunk)
        if total > lumen_limits.TELEGRAM_DOWNLOAD_MAX_BYTES:
            log.warning("[media] Telegram file over the cap mid-stream: %s", safe_url)
            raise _MediaTooLargeError(total, lumen_limits.TELEGRAM_DOWNLOAD_MAX_BYTES)
        chunks.append(chunk)
    return b"".join(chunks)

def _save_media_to_history(source: Any, state: dict[str, Any], user_id: int | None) -> None:
    file_id, mime, _ = _media_file_id_and_mime(source)
    if not file_id or user_id is None:
        return
    buckets: dict[str, deque] = state.setdefault("recent_media_ids", {})
    if not isinstance(buckets, dict):
        buckets = {}
        state["recent_media_ids"] = buckets
    key = str(user_id)
    if key in buckets:
        # Move the active bucket to the tail: eviction below then targets long-inactive buckets.
        buckets[key] = buckets.pop(key)
    elif len(buckets) >= MAX_MEDIA_BUCKETS_PER_CHAT:
        buckets.pop(next(iter(buckets)))
    recent = buckets.get(key)
    if not isinstance(recent, deque):
        recent = deque(maxlen=MAX_MEDIA_RECENT_IDS)
        buckets[key] = recent
    if not recent or recent[-1][0] != file_id:
        recent.append((file_id, mime or "application/octet-stream"))

def _fresh_generation_ref(state: dict[str, Any], sender_id: int | None) -> bool:
    """Own generation is no older than the window: only then is a weak verb ("add") an
    edit; otherwise "make me coffee" would draw over an ancient photo."""
    import bot
    if not isinstance(state, dict):
        return False
    drawn_at = state.get("last_drawn_at")
    drawn_user = state.get("last_drawn_user")
    if not isinstance(drawn_at, (int, float)) or isinstance(drawn_at, bool):
        return False
    if drawn_user is not None and sender_id is not None and drawn_user != sender_id:
        return False
    return time.time() - float(drawn_at) <= bot.DRAW_EDIT_CONTEXT_TTL_SEC


async def _resolve_edit_references(
    message: Any, state: dict[str, Any], *, is_private: bool, implicit: bool,
) -> list[tuple[bytes, str]]:
    """Edit references: an attachment, then a reply, then (if there are no others) a recent
    own generation; for strong edit verbs, a recent photo from the author. Up to two images:
    "combine this with this" works with klein as multi-image (measurement 10.11.2026)."""
    import bot
    from lumen import chat_state as lumen_chat_state
    from lumen import memory as lumen_memory
    from lumen.media import _media_file_id_and_mime, _msg_media_source

    def _is_image(src: Any) -> bool:
        _, mime, _ = _media_file_id_and_mime(src)
        return (mime or "").startswith("image/")

    sender_id = lumen_chat_state._message_author_identity(message)[0]
    collected: list[tuple[bytes, str]] = []
    seen_ids: set[str] = set()

    src = _msg_media_source(message)
    if src is not None and _is_image(src):
        res = await _download_message_attachment(src)
        if res:
            data, mime, _ = res
            if (mime or "").startswith("image/"):
                collected.append((data, mime))
                fid, _mime, _ = _media_file_id_and_mime(src)
                if fid:
                    seen_ids.add(fid)
                # A ban landing during the download leaves no media ref
                # behind for the banned author.
                if not any(
                    lumen_chat_state._is_banned(_uid)
                    for _uid in lumen_chat_state._moderation_author_ids(message)
                ):
                    _save_media_to_history(src, state, sender_id)

    reply = getattr(message, "reply_to_message", None)
    if len(collected) < 2 and reply is not None:
        reply_src = _msg_media_source(reply)
        if reply_src is not None and _is_image(reply_src):
            fid, mime, _ = _media_file_id_and_mime(reply_src)
            if fid and fid not in seen_ids:
                try:
                    fetched = await _fetch_media(fid, mime)
                except _MediaTooLargeError:
                    # The second reference did not fit — edit using the first one already assembled,
                    # rather than canceling the entire edit (review 10.11.2026).
                    fetched = None
                if fetched:
                    collected.append(fetched)
                    # The photo owner's basket, not the responder's: otherwise a later "add
                    # star" without a reply edits someone else's snapshot (review 10.11.2026).
                    # sender_chat wins over the shared fake GroupAnonymousBot
                    # from_user, exactly like the moderation identity rules.
                    _reply_owner = (
                        getattr(reply, "sender_chat", None)
                        or getattr(reply, "from_user", None)
                    )
                    _owner_id = _reply_owner.id if _reply_owner is not None else sender_id
                    if not lumen_chat_state._is_banned(_owner_id) and not any(
                        lumen_chat_state._is_banned(_uid)
                        for _uid in lumen_chat_state._moderation_author_ids(message)
                    ):
                        _save_media_to_history(reply_src, state, _owner_id)

    # Include implicit context only when there are no explicit references: otherwise
    # 'combine these two' would also pull an old picture from history.
    if not collected and _fresh_generation_ref(state, sender_id):
        from lumen.message_parse import _find_recent_media_by_category

        own_fid = state.get("last_drawn_file_id") if isinstance(state, dict) else None
        own_mime = state.get("last_drawn_file_mime") if isinstance(state, dict) else None
        if isinstance(own_fid, str) and own_fid:
            fetched = await _fetch_media(own_fid, own_mime if isinstance(own_mime, str) else "image/jpeg")
            if fetched:
                collected.append(fetched)
        if not collected:
            buckets = state.get("recent_media_ids") if isinstance(state, dict) else None
            if isinstance(buckets, dict):
                own_bucket = buckets.get(str(sender_id)) if sender_id is not None else None
                candidates = [own_bucket] if own_bucket else (list(buckets.values()) if is_private else [])
                for bucket in candidates:
                    fid_mime = _find_recent_media_by_category(bucket, "photo")
                    if not fid_mime:
                        continue
                    fetched = await _fetch_media(fid_mime[0], fid_mime[1])
                    if fetched:
                        collected.append(fetched)
                        break

    if not collected and implicit:
        if not is_private and sender_id is None:
            return []
        found = lumen_memory.recent_media(
            state, "photo", window=6, max_items=1,
            sender_id=sender_id, any_sender=is_private,
        )
        if found:
            entry, ref = found[0]
            ts = entry.get("ts")
            fresh = (
                isinstance(ts, (int, float)) and not isinstance(ts, bool)
                and time.time() - float(ts) <= bot.DRAW_EDIT_CONTEXT_TTL_SEC
            )
            if fresh:
                fetched = await _fetch_media(ref["file_id"], ref["mime"])
                if fetched:
                    collected.append(fetched)

    return collected[:2]


async def _download_message_attachment(source: Any) -> tuple[bytes, str, str] | None:
    """Return attachment bytes directly from memory.

    A temporary disk file (writing and reading back up to 20 MB) was an
    unnecessary round trip for every attachment.
    """
    file_id, mime, filename = _media_file_id_and_mime(source)
    if not file_id or mime == TGSTICKER_MIME:
        # A Lottie sticker is animation data, not analyzable media: attaching it
        # would end the turn with an "unsupported attachment" reply (audit 16.12.2026).
        return None
    data, real_mime = await _download_telegram_file_bytes(file_id)
    final_mime = _sanitize_mime_type(filename or "", mime)
    if final_mime == "application/octet-stream" or not final_mime:
        final_mime = _sanitize_mime_type(None, real_mime)
    if final_mime == "application/octet-stream" or not final_mime:
        final_mime = mime or "application/octet-stream"
    if final_mime == TGSTICKER_MIME:
        return None
    return data, final_mime, filename or f"attachment{_mime_suffix(mime, filename)}"

async def _fetch_media(file_id: str, mime: str) -> tuple[bytes, str] | None:
    if not file_id:
        return None
    try:
        data, real_mime = await _download_telegram_file_bytes(file_id)
        final_mime = _sanitize_mime_type(None, mime)
        if final_mime == "application/octet-stream":
            final_mime = _sanitize_mime_type(None, real_mime)
        if final_mime == TGSTICKER_MIME:
            # Same rule as _download_message_attachment: a Lottie sticker is not
            # analyzable media (audit 16.12.2026).
            return None
        return data, final_mime
    except _MediaTooLargeError:
        # An honest refusal higher up the stack, not a silent None.
        raise
    except Exception as exc:
        log.warning("[media] Download media failed for file_id %s: %s", file_id, lumen_errors._exc_struct_label(exc))
        return None
