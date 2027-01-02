"""lumen/streaming.py — provider-agnostic streaming (placeholder, dots, edit throttling, per-chunk leak scrubbing, catch-up). The only connection to bot.py is a deferred `import bot`; test seams are read through `bot.` at call time.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import contextvars
import logging
import re
import secrets
import time
from typing import Any
import aiohttp
from aiogram.enums import ChatType, ParseMode
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from lumen.errors import _error_status, _is_empty_like
from lumen.formatting import (
    _hold_back_open_tool_span,
    _md_to_html,
    _sanitize_text,
    _split_text_chunks,
    _strip_provider_artifacts,
    _tg_len,
    _truncate_html_to_fit,
    filter_links_to_evidence,
)
from lumen.lang import t as _lang_t
from lumen.message_parse import _history_user_text
from lumen import memory as lumen_memory
from lumen.model_speed import (
    speed_key as _model_speed_key,
    record_response as _record_model_latency,
    first_chunk_limit_sec as _model_first_chunk_limit,
)
from lumen.router_config import GEMINI_MODELS
from lumen.search import (
    _SearchRequested,
    search_marker_state,
    strip_search_marker,
)
from lumen.security import (
    _LeakScanState,
    _IDENTITY_LEAK_FALLBACK,
    _INJECTED_PAYLOAD_ECHO_FALLBACK,
    _detect_injected_payload_echo,
    _detect_garbled_mix,
    _is_garbled_echo,
    _detect_identity_leak,
    _polish_answer,
    _polished_prefix_len,
)
from lumen.typing_pace import (
    speed_key as _typing_speed_key,
    record_observed_speed as _record_typing_speed,
    catchup_reveal_steps as _typing_catchup_steps,
    catchup_tick_budget as _catchup_tick_budget,
    blend_arrival_speed as _typing_arrival_update,
    display_speed_for as _typing_display_speed,
    arm_edit_gate as _pace_arm_edit_gate,
    clear_edit_gate as _pace_clear_edit_gate,
    take_edit_slot as _pace_take_edit_slot,
)
from lumen.status import _spinner_glyph
from lumen.sending import NO_LINK_PREVIEW, _rich_html_with_limit
from lumen import limits as lumen_limits
from lumen import config as lumen_config
from lumen import errors as lumen_errors
from lumen import route_execution as lumen_routes
from lumen import router_config as lumen_router_config
from lumen import transport_calls as lumen_transport
from lumen import sending as lumen_rich
from lumen import quotas as lumen_quotas
from lumen import chat_state as lumen_chat_state

log = logging.getLogger("bot")


def _filter_stream_evidence(
    text: str, provider: str, model_id: str, provenance: dict | None,
) -> str:
    """Drop non-evidence links from the streamed answer; a grounded Gemini search keeps its own citations."""
    if not text or not provenance or "allowed_urls" not in provenance:
        return text
    if provider == "gemini" and GEMINI_MODELS.get(model_id or "", {}).get("search_grounding"):
        return text
    return filter_links_to_evidence(text, provenance.get("allowed_urls") or [])


def _finalize_filtered_stream_text(
    raw_text: str, *, provider: str, model_id: str, provenance: dict | None,
    covered_len: int, source: str,
) -> tuple[str, int]:
    """Polish and evidence-filter final stream text, mapping the covered prefix into filtered coordinates."""
    polished = _polish_answer(raw_text, source=source)
    filtered = _filter_stream_evidence(polished, provider, model_id, provenance)
    shown_len = covered_len
    if len(filtered) != len(raw_text):
        if filtered == polished:
            shown_len = _polished_prefix_len(raw_text, min(covered_len, len(raw_text)), source=source)
        else:
            raw_prefix = raw_text[:min(covered_len, len(raw_text))]
            shown_prefix = _filter_stream_evidence(
                _polish_answer(raw_prefix, source=source), provider, model_id, provenance,
            )
            common = min(len(shown_prefix), len(filtered))
            shown_len = 0
            while shown_len < common and shown_prefix[shown_len] == filtered[shown_len]:
                shown_len += 1
    return filtered, shown_len


def _append_note_fit(md_text: str, note: str, limit: int) -> str:
    """An HTML chunk already trimmed to Telegram's limit, plus a note: trim the BODY,
    not the concatenation — otherwise the line exceeds 4096, Telegram returns 400, and the
    note itself (\"truncated\" / \"without live search\") is lost."""
    note_html = _md_to_html(note)
    return _truncate_html_to_fit(md_text, limit - len(note_html) - 1) + "\n" + note_html


# The first stream edit shows at least this many characters: at Claude, the indicator
# lives until the first letter, then text starts immediately; a zero first frame caught
# frozen “Thinking…” for an entire painter interval.
FIRST_PAINT_MIN_CHARS = 36
# partial-safe markup for intermediate edits
# Bare markdown showed users "**" and "```" in the bubble, while the final version changed
# formatting again and caused double reflow. On each frame, close markup that may remain
# unclosed and cut dangling markers or a broken link back to a safe boundary, keeping HTML
# edits stable from frame to frame.
_PARTIAL_LINK_URL_RE = re.compile(r"\[([^\[\]\n]+)\]\([^)\n]*\Z")
_PARTIAL_LINK_LABEL_RE = re.compile(r"\[([^\[\]\n]*)\Z")
_PARTIAL_TRAILING_MARKERS_RE = re.compile(r"(?:[*_~]+|(?<!`)`(?!`))\s*\Z")


def _close_partial_markdown(text: str) -> str:
    fence_markers = list(re.finditer(r"(?m)^[ \t]*```", text))
    if len(fence_markers) % 2:
        # Unclosed code block: if the language/body has not arrived yet, cut the marker
        # itself,
        # otherwise, close them afterward: hanging ``` would be visible raw.
        last = fence_markers[-1]
        head = text[:last.start()]
        tail = text[last.end():]
        if "\n" not in tail:
            return head.rstrip("` \n")
        return (text + "```") if text.endswith("\n") else (text + "\n```")
    # A dangling lone backtick: show the content of unclosed inline code
    # without a marker (the marker is OPENING, the last of those remaining).
    single_ticks = [m.start() for m in re.finditer(r"(?<!`)`(?!`)", text)]
    if len(single_ticks) % 2:
        i = single_ticks[-1]
        text = text[:i] + text[i + 1:]
    text = _PARTIAL_LINK_URL_RE.sub(r"\1", text)
    text = _PARTIAL_LINK_LABEL_RE.sub(r"\1", text)
    trailing = _PARTIAL_TRAILING_MARKERS_RE.search(text)
    if trailing:
        run = trailing.group(0).rstrip()
        before = text[:trailing.start()]
        # A marker that closes an earlier one is complete, not dangling.
        if not run or run[0] not in before:
            text = before
    # Close unclosed bold by appending a marker below it: the text beneath it remains bold,
    # as during live typing.
    if len(re.findall(r"\*\*", text)) % 2:
        text += "**"
    return text


def _stream_reveal_html(md_text: str, limit: int) -> str:
    """HTML for the displayed slice: closed constructs are converted, while an incomplete
    trailing markup fragment remains hidden. If extra closing tags make the frame
    exceed the limit, cut at a source boundary that keeps partial-safe markdown
    (never converting a raw prefix with dangling markers)."""
    if not md_text:
        return ""
    closed = _close_partial_markdown(md_text)
    html_text = _md_to_html(closed)
    if _tg_len(html_text) > limit:
        if limit < 1:
            return ""
        lo, hi = 0, len(closed)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _tg_len(_md_to_html(_close_partial_markdown(closed[:mid]))) <= limit - 1:
                lo = mid
            else:
                hi = mid - 1
        return _md_to_html(_close_partial_markdown(closed[:lo])) + "…"
    return html_text


def _first_paint_frame(tail_chunk: str) -> tuple[str, str]:
    """(markdown slice, HTML) of a continuation bubble's first frame.

    The HTML is never empty because Telegram rejects empty text: a markup-only head
    ("****") closes to an empty string, so more of the chunk is taken until something
    visible remains; the placeholder is only for a chunk that is markup all the way
    through.
    """
    chunk = tail_chunk or ""
    size = FIRST_PAINT_MIN_CHARS
    while True:
        open_md = chunk[:size]
        if open_md:
            html_text = _stream_reveal_html(open_md, lumen_limits.TG_MAX_LEN)
            if html_text.strip():
                return open_md, html_text
        if size >= len(chunk):
            return open_md, "…"
        size = min(len(chunk), size * 2)


def _stream_editor(message: Message, *, reply_markup=None):
    """edit_text for messages already shown by streaming. _tg_call returns bare None
both for a network failure and for \"message is not modified\" — a valid API response
where the content is already on screen. We leave transport alone (someone else's scope) and catch the difference
here, before swallowing the exception: not-modified is a semantic success.
Otherwise a series of \"failures\" treated the message as dead and the entire answer was sent as a duplicate
over what was already shown. None after
_tg_call's internal retries (the real network) remains unverified and, as before, counts as
a stream-series failure."""
    async def edit_text(text, **kwargs):
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        try:
            return await message.edit_text(text, **kwargs)
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return message
            raise
    return edit_text


async def _tick_waiting_dots(placeholder: Message, *, started: float | None = None, reply_markup=None) -> None:
    """Waiting phrase before the first chunk (as in Claude): \"Thinking...\" with an
    animation, not bare dots. The first frame appears after a pause (fast models
    never show the animation), then one frame per tick. Edits go through _tg_call
    with errors swallowed; cancellation is a normal stop."""
    import bot
    # started is the common start of route waiting: after one model fails, the timer
    # continues instead of rolling back to zero.
    started = started if started is not None else time.monotonic()
    try:
        await bot._dots_sleep(bot._DOTS_START_AFTER_SEC)
        chat = getattr(placeholder, "chat", None)
        lang = lumen_chat_state._chat_lang(getattr(chat, "id", None))
        # The first frame (∴) is already in the sent placeholder: start with
        # the second one, otherwise 0.5 s later the indicator "freezes" on the same symbol.
        frame_idx = 1
        markup_kwargs = {"reply_markup": reply_markup} if reply_markup is not None else {}
        while True:
            elapsed = max(0, int(time.monotonic() - started))
            glyph = _spinner_glyph(frame_idx)
            # The ticker and stream share one per-chat edit budget;
            # before the first letter, the indicator must remain alive (item 2).
            if _pace_take_edit_slot(getattr(chat, "id", None)):
                with contextlib.suppress(Exception):
                    await lumen_transport._tg_call(
                        placeholder.edit_text, glyph + " " + _lang_t(lang, "progress_thinking", sec=elapsed),
                        parse_mode=None, call_timeout=15.0, link_preview_options=NO_LINK_PREVIEW,
                        **markup_kwargs,
                    )
            frame_idx += 1
            await bot._dots_sleep(bot._DOTS_TICK_SEC)
    except asyncio.CancelledError:
        raise


async def _pieces_with_waiting_feedback(piece_agen, placeholder: Message, *, first_chunk_limit: float, first_task=None, status=None, wait_started: float | None = None, reply_markup=None):
    """Generator plus first-chunk wait: an adaptive limit (a stuck attempt raises TimeoutError, and the placeholder is handed to the next model), with a live status strictly until the first yield. An empty stream simply ends.

    status is a live lumen_status.StatusMessage: its ticker already shows “Thinking… N s”, so no separate dots are started. Without a status (groups), the same ticker runs with a phrase instead of bare dots.

    first_task is the already-started first-chunk request (see _run_streaming_reply); it starts in parallel with sending the placeholder."""
    dots_task = None if status is not None else asyncio.create_task(
        _tick_waiting_dots(placeholder, started=wait_started, reply_markup=reply_markup)
    )
    try:
        try:
            pending = first_task if first_task is not None else piece_agen.__anext__()
            first = await asyncio.wait_for(pending, timeout=first_chunk_limit)
        except StopAsyncIteration:
            return
        finally:
            if dots_task is not None:
                dots_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dots_task
        if status is not None:
            # The first chunk arrived: record "Thought Ns" and stop the animation,
            # text will now replace the status.
            await status.finish()
        yield first
        async for piece in piece_agen:
            yield piece
    finally:
        aclose = getattr(piece_agen, "aclose", None)
        if aclose is not None:
            with contextlib.suppress(Exception):
                await aclose()

def _remaining_budget(deadline: float | None) -> float:
    """Seconds remaining until the route budget (float('inf') — no cap)."""
    if deadline is None:
        return float("inf")
    return max(0.0, deadline - time.monotonic())

def _consumed_source_len(source: str, chunk: str) -> int:
    """How many raw source characters a displayed (transformed) chunk covers.

    The chunker rewrites inline lists and moves dangling headings, so len(chunk) is not
    a valid raw offset; comparing the non-whitespace sequence gives the source boundary.
    """
    if not source:
        return 0
    i = j = 0
    consumed = 0
    n = len(source)
    m = len(chunk)
    while j < m:
        c = chunk[j]
        if c.isspace():
            j += 1
            if i < n and source[i].isspace():
                i += 1
                consumed = i
            continue
        k = i
        while k < n and (source[k].isspace() or 0xD800 <= ord(source[k]) <= 0xDFFF):
            k += 1
        if k < n and (source[k] == c or (c in "•·" and source[k] in "•·")):
            i = k + 1
            consumed = i
            j += 1
            continue
        if c == "`" and chunk[j:].strip() == "```":
            # Synthetic closing fence reopened by the chunker.
            break
        # A mismatch means the chunk contains transformation text not present in source;
        # stop at the last confirmed source boundary.
        break
    if consumed <= 0:
        return min(len(chunk), n)
    return min(consumed, n)


def _stream_deadline(overall_start_ts: float, now_piece: float) -> float:
    """Live-stream deadline: allows extra time for a long answer, but never beyond
    the message ceiling."""
    import bot

    deadline = min(overall_start_ts + bot.STREAM_ROUTE_MAX_SEC,
                   now_piece + bot.STREAM_ROUTE_STALL_GRACE_SEC)
    msg_deadline = _MSG_DEADLINE.get()
    if msg_deadline is not None:
        deadline = min(deadline, msg_deadline)
    return deadline


def _deadline_now(deadline: float | list[float] | None) -> float | None:
    """Resolve a deadline that the stream loop may extend while chunks keep arriving.

    The loop extends a live stream past the route budget. The chunk generator is created before that loop and used to
    capture the original float, so after the route budget expired every chunk was awaited with
    the 0.1 s floor and any normal pause between tokens ended the answer. Passing one box makes
    the extension visible to the generator."""
    if isinstance(deadline, list):
        return deadline[0] if deadline else None
    return deadline


def _note_stream_finish(stream_meta: dict | None, value: Any) -> None:
    """Remember how the provider ended the stream. Without it a reply cut by the output cap
    reached the chat as a finished answer: no truncation note, no auto-continuation, and the
    trace marked it complete (the non-streaming path has always recorded finish_reason)."""
    if stream_meta is None or value is None or value == "":
        return
    text = str(value)
    if "MAX_TOKENS" in text:
        text = "length"
    stream_meta["finish_reason"] = text


def _note_stream_usage(stream_meta: dict | None, prompt: Any, completion: Any, total: Any) -> None:
    if stream_meta is None:
        return
    if prompt is None and completion is None and total is None:
        return
    stream_meta["usage"] = (prompt, completion, total)


def _stream_wait(bot: Any, deadline: float | list[float] | None) -> float:
    """Timeout for ONE streaming operation: no longer than the inter-chunk gap and no longer than
the remaining route budget. Previously the wait bypassed the budget, so a chunk could wait
STREAM_CHUNK_TIMEOUT_SEC after it had already been exhausted. We do not lower
the value below 0.1s: that would still be an immediate TimeoutError."""
    return max(0.1, min(bot.STREAM_CHUNK_TIMEOUT_SEC, _remaining_budget(_deadline_now(deadline))))

async def _gemini_stream_pieces(
    model_id: str, call_contents: list, gconfig, *,
    deadline: float | list[float] | None = None, stream_meta: dict | None = None,
):
    """Chunks from Gemini (a thin wrapper over generate_content_stream).

    In google-genai 2.27.0 this is an async def: the call must be awaited (SDK example:
    `async for chunk in await client.aio.models.generate_content_stream(...)`).
    The actual network wait is handled below: the first chunk goes through __anext__
    under the same _stream_wait."""
    from lumen.app_context import APP
    import bot
    stream = await APP.client.aio.models.generate_content_stream(model=model_id, contents=call_contents, config=gconfig)
    stream_iter = stream.__aiter__()
    try:
        while True:
            try:
                chunk = await asyncio.wait_for(stream_iter.__anext__(), timeout=_stream_wait(bot, deadline))
            except StopAsyncIteration:
                break
            candidates = getattr(chunk, "candidates", None)
            if isinstance(candidates, list) and candidates:
                _note_stream_finish(stream_meta, getattr(candidates[0], "finish_reason", None))
            usage_meta = getattr(chunk, "usage_metadata", None)
            if usage_meta is not None:
                _note_stream_usage(
                    stream_meta,
                    getattr(usage_meta, "prompt_token_count", None),
                    getattr(usage_meta, "candidates_token_count", None),
                    getattr(usage_meta, "total_token_count", None),
                )
            try:
                piece = getattr(chunk, "text", "") or ""
            except Exception:
                piece = ""
            if piece:
                yield piece
    finally:
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            with contextlib.suppress(Exception):
                await aclose()

async def _sse_pieces(
    session, url: str, headers: dict[str, str], payload: dict, *, err_cls, provider_label: str,
    deadline: float | list[float] | None = None, stream_meta: dict | None = None,
):
    """Shared parsing of OpenAI-compatible SSE (Munito returns
    `data: {\"choices\":[{\"delta\":{\"content\":...}}]}` and a final `data: [DONE]`).

    Previously there were several 45-line copies that differed in details: one
    lacked checks for an HTTP error and an error inside a chunk.
    An error inside a chunk (HTTP 200, stream already open) is raised: an early
    failure falls back to the next model; a late one marks \"connection interrupted\"."""
    import bot
    post_cm = session.post(url, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=None, connect=12.0))
    try:
        # Headers without a total hung forever and held the chat lock until restart.
        # Bound admission by the route attempt while still consuming the stream body chunk by chunk.
        resp = await asyncio.wait_for(
            post_cm.__aenter__(), timeout=lumen_routes._attempt_timeout(bot, _deadline_now(deadline)),
        )
    except BaseException:
        with contextlib.suppress(Exception):
            await post_cm.__aexit__(None, None, None)
        raise
    try:
        if resp.status >= 400:
            # Read the error body with a cap: the 200-OK path limits each read, while
            # here the provider could return multi-megabyte HTML.
            body = await resp.content.read(65536)
            raise err_cls(f"HTTP {resp.status}: {body[:300]!r}", status_code=resp.status)
        line_iter = resp.content.__aiter__()
        while True:
            try:
                raw_line = await asyncio.wait_for(line_iter.__anext__(), timeout=_stream_wait(bot, deadline))
            except StopAsyncIteration:
                break
            line = raw_line.decode("utf-8", errors="ignore").strip()
            if not line or not line.startswith("data:"):
                continue
            data_str = line[len("data:"):].strip()
            if data_str == "[DONE]":
                break
            try:
                obj = json.loads(data_str)
            except Exception:
                continue
            # A gateway can send valid JSON of the wrong shape ("data: null", a list, a
            # null element or an array delta). That used to raise halfway through a shown
            # answer, which was then closed as interrupted even though the stream was fine.
            if not isinstance(obj, dict):
                continue
            err_obj = obj.get("error")
            if err_obj:
                err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                err_code = err_obj.get("code") if isinstance(err_obj, dict) else None
                raise err_cls(err_msg or f"{provider_label} returned an error in the stream body", status_code=err_code)
            usage_obj = obj.get("usage")
            if isinstance(usage_obj, dict):
                _note_stream_usage(
                    stream_meta, usage_obj.get("prompt_tokens"),
                    usage_obj.get("completion_tokens"), usage_obj.get("total_tokens"),
                )
            choices = obj.get("choices") or []
            if not isinstance(choices, list) or not choices:
                continue
            first_choice = choices[0]
            if not isinstance(first_choice, dict):
                continue
            _note_stream_finish(stream_meta, first_choice.get("finish_reason"))
            delta = first_choice.get("delta") or {}
            if not isinstance(delta, dict):
                continue
            piece = delta.get("content")
            if isinstance(piece, str) and piece:
                yield piece
    finally:
        with contextlib.suppress(Exception):
            await post_cm.__aexit__(None, None, None)

def _history_safe_answer(text: str) -> str:
    """Use the same scrubber as on the successful path: disconnects and /stop previously
    put raw text with provider labels into history."""
    if not text:
        return text
    try:
        return _polish_answer(_strip_provider_artifacts(text), source="stream_history")
    except Exception:
        return _strip_provider_artifacts(text)


async def _remember_turn(
    state: dict, history_text, user_text: str, answer: str, history_meta: dict | None,
    chat_id: int | None = None,
) -> None:
    """Writes the question-answer pair to the shared log and starts a summary when it overflows.

    The dirty mark sits here, next to the write: the handler marks the chat at its
    end, and a cancellation or an error between the append and that mark left the
    pair in memory only — the restart then lost an answer the person had already seen.
    """
    hist_text = _history_user_text(history_text if history_text is not None else user_text)
    lumen_memory.append_user_from_meta(state, hist_text, history_meta)
    # Stop before the first chunk: the question stays in history, but the empty
    # response does not
    # (otherwise the model sees the reply "the bot stayed silent" on the next turn).
    if (answer or "").strip():
        lumen_memory.append_assistant(state, answer, replied_to=lumen_memory.assistant_replied_to(history_meta))
    if chat_id is not None:
        lumen_chat_state.mark_state_dirty(chat_id)
    await lumen_chat_state._trim_history(state["history"], state)


async def _munito_stream_pieces(
    model_id: str, messages: list[dict], *,
    deadline: float | list[float] | None = None, effort: str | None = None,
    stream_meta: dict | None = None,
):
    """Chunks from Munito AI: the same OpenAI-SSE through the shared _sse_pieces."""
    if not lumen_config.MUNITO_API_KEY:
        raise lumen_routes.MunitoAPIError("MUNITO_API_KEY is not set")
    headers = {
        "Authorization": f"Bearer {lumen_config.MUNITO_API_KEY}",
        "Content-Type": "application/json",
    }
    session = await lumen_transport._get_http_session()
    from lumen.router_config import _munito_payload_extras
    async for piece in _sse_pieces(
        session, f"{lumen_config.MUNITO_BASE_URL}/chat/completions", headers,
        {"model": model_id, "messages": messages, "stream": True,
         "stream_options": {"include_usage": True}, **_munito_payload_extras(effort, model_id)},
        err_cls=lumen_routes.MunitoAPIError, provider_label="Munito", deadline=deadline,
        stream_meta=stream_meta,
    ):
        yield piece

class _StoppedByUser(Exception):
    """Explicit stop via /stop: not a model failure, and not an error for history or quota."""


# Claude web keeps the stop control near the composer and the chat free of persistent service bubbles.
# A reply keyboard sends its label as a normal message, so the icon is caught before the lock.
STOP_KEYBOARD_ICON = "■"


def _is_stop_icon_text(text: str | None) -> bool:
    return (text or "").strip().rstrip("\ufe0f") == STOP_KEYBOARD_ICON


def _stop_controls_enabled() -> bool:
    import bot
    return bool(getattr(bot, "STOP_BUTTON_ENABLED", False))


# Telegram's shared fake user for anonymous group admins and channel posts.
_FAKE_ANON_USER_ID = 1087968824


def _stop_button_markup(chat_id: int):
    """Inline square for groups, attached to the live bubble; callbacks arrive in any group."""
    if not _stop_controls_enabled():
        return None
    token = _stream_stop_token(chat_id)
    callback = f"stop:{chat_id}:{token}" if token else f"stop:{chat_id}"
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=STOP_KEYBOARD_ICON, callback_data=callback),
    ]])


def _stop_reply_keyboard(chat_id: int):
    """DM square in the persistent keyboard above the composer."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=STOP_KEYBOARD_ICON)]],
        resize_keyboard=True,
        is_persistent=True,
    )


def _stop_keyboard(message: Message):
    """Reply keyboard for private chats only; groups use the inline square on the bubble."""
    if not _stop_controls_enabled():
        return None
    chat = getattr(message, "chat", None)
    if getattr(chat, "type", None) != ChatType.PRIVATE:
        return None
    return _stop_reply_keyboard(getattr(chat, "id", 0))


def _initial_stop_markup(message: Message):
    """First-bubble markup: DM reply keyboard, group inline square on the same bubble."""
    chat = getattr(message, "chat", None)
    chat_id = getattr(chat, "id", 0)
    if getattr(chat, "type", None) == ChatType.PRIVATE:
        return _stop_keyboard(message)
    return _stop_button_markup(chat_id)


def _stream_stop_owner(chat_id: int) -> int | None:
    """Real stored stop owner; anonymous/fake owners are treated as unknown."""
    entry = _STREAM_STOPS.get(chat_id)
    owner = entry.get("user_id") if entry else None
    if isinstance(owner, int) and not isinstance(owner, bool) and owner != _FAKE_ANON_USER_ID:
        return owner
    return None


def _stop_sender_allowed(chat_id: int, user_id: int | None) -> bool:
    """Production stop gate: a real author or the real owner; anonymous/fake ids never pass."""
    if isinstance(user_id, int) and not isinstance(user_id, bool) and user_id == lumen_config.OWNER_ID:
        return True
    owner = _stream_stop_owner(chat_id)
    return owner is not None and user_id == owner


async def _clear_stop_keyboard(reply_to: Message | None) -> None:
    """Remove the DM reply keyboard and delete the short service message carrying it."""
    if reply_to is None:
        return
    chat = getattr(reply_to, "chat", None)
    if getattr(chat, "type", None) != ChatType.PRIVATE or not _stop_controls_enabled():
        return
    with contextlib.suppress(Exception):
        # Telegram rejects zero-width-only text as empty, leaving the keyboard stuck. The visible
        # carrier is deleted at once; if deletion fails, the keyboard is still removed.
        # A cancellation is NOT suppressed here: the caller decides whether the
        # cleanup may finish first (see _run_streaming_reply). Swallowing it here
        # kept a cancelled stream alive, and it kept the shutdown waiting for
        # more Telegram calls.
        remove = await lumen_transport._tg_call(
            lumen_rich._answer_sender(reply_to), ".", parse_mode=None,
            reply_markup=ReplyKeyboardRemove(), disable_notification=True,
            call_timeout=lumen_limits.TELEGRAM_REQUEST_TIMEOUT, retries=1,
        )
        if remove is not None and not lumen_transport._tg_outcome_unknown(remove):
            await lumen_transport._tg_call(remove.delete, call_timeout=lumen_limits.TELEGRAM_REQUEST_TIMEOUT)


async def _run_streaming_reply(
    chat_id: int, user_text: str, message: Message, *, provider: str, model_id: str, piece_agen,
    deadline: float | list[float] | None = None, status=None, history_text=None,
    reuse_placeholder: Message | None = None, wait_started: float | None = None,
    history_meta: dict | None = None, provenance: dict | None = None,
    stream_meta: dict | None = None,
) -> tuple[str | None, Message | None]:
    """Streaming: a chunk generator plus placeholder, chunking, throttling, interruption on
    a leak/injection, HTML finalization, and history recording. Returns (answer, placeholder):
    success -> (text, None); failure before display -> (None, placeholder for the next model);
    failure after display -> (displayed text plus marker, None)."""
    # A box, not a bare float: the chunk generator created by the caller reads this same
    # deadline on every wait, and a live stream extends it past the route budget below.
    deadline_box = deadline if isinstance(deadline, list) else None
    deadline = _deadline_now(deadline)
    from lumen.app_context import APP
    from lumen import route_execution as lumen_routes
    from lumen import chat_state as lumen_chat_state
    import bot

    def _log_stream_usage() -> None:
        _usage = (stream_meta or {}).get("usage")
        if isinstance(_usage, tuple) and len(_usage) == 3:
            lumen_routes._log_llm_usage(
                chat_id=chat_id, provider=provider, model_id=model_id,
                prompt=_usage[0], completion=_usage[1], total=_usage[2],
            )

    state = lumen_chat_state.get_state(chat_id)
    # The stop flag lives on the chat: /stop sets it, and the loop reads it on every chunk.
    _begin_stream_stop_scope(
        chat_id, getattr(getattr(message, "from_user", None), "id", None), stream=True)
    # Initialize BEFORE try: an early return (the placeholder was not sent) must see
    # these names in finally.
    keep_placeholder_live = False

    sent_messages: list[Message] = []
    full_text = ""
    leak_scan = _LeakScanState()
    # Finalized chunk boundaries are frozen once:
    # _split_text_chunks is recalculated only for the tail full_text[covered_len:].
    # The previous full recalculation shifted the boundaries of chunks already shown; text flowed
    # between bubbles, while editing fixed it —
    # resync was removed along with the recalculation. covered_len is computed from chunk lengths,
    # spaces at chunk boundaries are trimmed from both sides by the chunker — coverage is not lost.
    frozen: list[str] = []
    covered_len = 0
    tail_chunks: list[str] = []
    tail_basis_len = 0
    tail_updated_len = 0
    edit_fail_streak = 0
    edits_dead = False
    # Index of the last chunk whose finalization edit was confirmed: the dead-edits
    # fallback re-sends from the first unconfirmed chunk, never from the head of
    # an answer whose earlier bubbles are already complete.
    last_finalized_idx = -1
    delivery_unknown = False
    # last_painted_plain is the markdown slice actually visible in the growing
    # message; last_painted_html is the sent HTML for the same frame: equality
    # Render only the largest step (coalescing), avoiding "message is not modified".
    last_painted_plain = ""
    last_painted_html = ""
    # Production smoothness counters: how many frames actually arrived and what the
    # the largest step. They show whether the output resembles Claude or comes in jerks
    # (Telegram collapses getUpdates frames into one, so this cannot be measured
    # locally).
    paint_frames = 0
    paint_max_step = 0
    paint_html_broken = False
    first_piece_ts: float | None = None
    # The first frame where text appears on screen: the human wait ends here, not at the first chunk.
    first_paint_ts: float | None = None
    # header_md — a short activity line "Thought for N s" above the first bubble with
    # the first edit, while at Claude it does not disappear;
    # empty when sec < 1 (item 11). Calculated once on the first chunk.
    header_md = ""
    # Speed/latency measurements — see lumen/typing_pace.py (overall is measured once for the whole answer, arrival anew for each new message).
    pace_key = _typing_speed_key(provider, model_id)
    overall_start_ts = time.monotonic()
    # reveal_base_ts is the time of the FIRST chunk, not the stream start: otherwise,
    #     after a long silence, the formula would immediately allow all buffered text to
    #     appear at once. last_piece_ts/arrival_ewma measure the actual arrival rate.
    reveal_base_ts: float | None = None
    last_piece_ts: float | None = None
    arrival_ewma: float | None = None
    is_group = getattr(getattr(message, "chat", None), "type", None) != ChatType.PRIVATE
    # Painter frame: in a group, the edit budget is shared among all participants (item 12).
    paint_interval = bot.STREAM_PAINT_TICK_GROUP_SEC if is_group else bot.STREAM_PAINT_TICK_SEC
    gate_interval = bot.STREAM_EDIT_MIN_INTERVAL_GROUP_SEC if is_group else bot.STREAM_EDIT_MIN_INTERVAL_SEC

    group_stop_markup = _stop_button_markup(chat_id) if is_group else None

    def _active_markup(msg: Message):
        # Groups ride the inline square on the newest bubble; DMs use the reply keyboard,
        # which edits must not pass as an inline markup.
        if group_stop_markup is not None and sent_messages and msg is sent_messages[-1]:
            return group_stop_markup
        return None

    async def _clear_group_markup(msg: Message) -> None:
        if group_stop_markup is None:
            return
        with contextlib.suppress(Exception):
            await lumen_transport._tg_call(
                msg.edit_reply_markup, reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
                call_timeout=lumen_limits.TELEGRAM_REQUEST_TIMEOUT,
            )
        if status is not None and msg is getattr(status, "message", None):
            status.reply_markup = None

    def _markup_kwargs(msg: Message) -> dict:
        markup = _active_markup(msg)
        return {"reply_markup": markup} if markup is not None else {}

    def _header_html() -> str:
        return _md_to_html(header_md) if header_md else ""

    def _final_chunk_html(chunk_text: str, idx: int) -> str:
        # The header lives on the first bubble and must survive its finalization,
        # otherwise it will disappear along with the last edit of chunk 0 (item 8).
        head = _header_html()
        body = _md_to_html(chunk_text)
        if idx != 0 or not head:
            return body
        # The header must fit: a chunk that already fills the 4096 limit plus the
        # header was rejected by Telegram with 400, and the tail of the first chunk
        # was lost with it. The header is dropped at the boundary, the answer is not
        # the chunk
        # alone always fits, because the splitter guarantees it.
        if _tg_len(head) + 2 + _tg_len(body) > lumen_limits.TG_MAX_LEN:
            return body
        return head + "\n\n" + body

    async def _refilter_frozen_bubbles() -> None:
        nonlocal edits_dead, last_finalized_idx
        if not frozen or not provenance or "allowed_urls" not in provenance:
            return
        for idx, chunk_text in enumerate(frozen):
            filtered_chunk = _filter_stream_evidence(chunk_text, provider, model_id, provenance)
            if filtered_chunk == chunk_text:
                continue
            # Keep the filtered text in the frozen list: the dead-edits fallback below
            # resends final_chunks, and it must never bring a dropped link back.
            frozen[idx] = filtered_chunk
            if edits_dead or idx >= len(sent_messages):
                continue
            _pace_take_edit_slot(chat_id, force=True)
            edit_ok = None
            try:
                edit_ok = await lumen_transport._tg_call(
                    _stream_editor(sent_messages[idx], reply_markup=_active_markup(sent_messages[idx])),
                    _final_chunk_html(filtered_chunk, idx),
                    parse_mode=ParseMode.HTML, call_timeout=15.0,
                    link_preview_options=NO_LINK_PREVIEW,
                )
                if edit_ok is None:
                    from lumen.sending import _strip_markdown
                    edit_ok = await lumen_transport._tg_call(
                        _stream_editor(sent_messages[idx], reply_markup=_active_markup(sent_messages[idx])),
                        _strip_markdown(filtered_chunk),
                        parse_mode=None, call_timeout=15.0,
                        link_preview_options=NO_LINK_PREVIEW,
                    )
            except Exception:
                edit_ok = None
            if edit_ok is None:
                log.warning("[stream] Refiltering frozen bubble %d failed; resending from filtered text.", idx)
                edits_dead = True
                last_finalized_idx = min(last_finalized_idx, idx - 1)

    def _reveal_len(target: str, min_reveal: int) -> int:
        now = time.monotonic()
        typing_speed = _typing_display_speed(arrival_ewma, pace_key)
        reveal = min(len(target), max(0, int((now - (reveal_base_ts or now)) * typing_speed)))
        # Displaying does not move backward if the tail boundary shifts during recalculation.
        shown = len(last_painted_plain) if target.startswith(last_painted_plain) and last_painted_plain else 0
        return max(reveal, min_reveal, shown)

    async def _paint(*, force: bool = False, min_reveal: int = 0) -> None:
        """Painter’s frame: draw on a timer from the shared buffer, not when a chunk arrives
        (item 1). Edits are sequential in this loop: while one is in flight, no new one
        starts, and the next frame takes the latest state — coalescing, which also
        prevents flickering and unnecessary 429s."""
        nonlocal edit_fail_streak, edits_dead, last_painted_plain, last_painted_html, paint_html_broken, paint_frames, paint_max_step, first_paint_ts
        if edits_dead or not tail_chunks:
            return
        target = tail_chunks[-1]
        if not target:
            return
        slice_md = target[:_reveal_len(target, min_reveal)]
        if slice_md == last_painted_plain:
            return
        head = _header_html() if len(sent_messages) == 1 else ""
        body_html = _stream_reveal_html(slice_md, lumen_limits.TG_MAX_LEN - (len(head) + 2))
        html_out = head + "\n\n" + body_html if head else body_html
        if html_out == last_painted_html:
            return
        if not _pace_take_edit_slot(chat_id, force=force):
            return
        if paint_html_broken:
            parse_mode, payload = None, slice_md
        else:
            parse_mode, payload = ParseMode.HTML, html_out
        edit_ok = await lumen_transport._tg_call(
            _stream_editor(sent_messages[-1], reply_markup=_active_markup(sent_messages[-1])),
            payload, parse_mode=parse_mode, call_timeout=15.0, link_preview_options=NO_LINK_PREVIEW,
        )
        if edit_ok is not None:
            edit_fail_streak = 0
            paint_frames += 1
            paint_max_step = max(paint_max_step, len(slice_md) - len(last_painted_plain))
            last_painted_plain = slice_md
            last_painted_html = html_out
            if first_paint_ts is None and slice_md.strip():
                first_paint_ts = time.monotonic()
            return
        if parse_mode is ParseMode.HTML:
            # Telegram's HTML parser rejected partial markup — this is not dead
            # the message: try the next frame as plain text (point 7).
            paint_html_broken = True
            return
        edit_fail_streak += 1
        edits_dead = edit_fail_streak >= 3

    # Request the first chunk BEFORE the placeholder: sending "…" is a separate round
    # to Telegram through the proxy, and the model request would sit idle for that whole round trip.
    # Keep the painter frame in transit here, not inside try: finally must always
    # see it.
    paint_task: asyncio.Future | None = None
    first_task = asyncio.ensure_future(piece_agen.__anext__())
    read_task: asyncio.Future | None = None
    # the turn is recorded synchronously inside _remember_turn - after that
    # it must not be appended again in the cancellation branch.
    turn_committed = False
    try:
        if reuse_placeholder is not None:
            # Fallback model after an early stream failure: the same bubble,
            # a second “Thinking…” in the chat is unnecessary.
            placeholder = reuse_placeholder
        elif status is not None:
            # The status bubble is already in the chat: reuse it, do not send a second one.
            placeholder = status.message
        else:
            initial_markup = _stop_keyboard(message) or group_stop_markup
            send_kwargs = {
                "parse_mode": None, "call_timeout": lumen_limits.TELEGRAM_REQUEST_TIMEOUT,
            }
            if initial_markup is not None:
                send_kwargs["reply_markup"] = initial_markup
            placeholder = await lumen_transport._tg_call(
                lumen_rich._answer_sender(message), _spinner_glyph(0) + " " + lumen_chat_state._t(message.chat.id, "progress_thinking", sec=0),
                **send_kwargs,
            )
        if lumen_transport._tg_outcome_unknown(placeholder):
            # The bubble continues to live as a Message and is edited/deleted through
            # it. With an unknown outcome this would be AttributeError on the sentinel,
            # so collapse to None (as before): a repeated bubble is cheaper than a
            # stream failure, and duplicate bubbles are harmless to the text.
            placeholder = None
        if placeholder is None:
            return None, None
        sent_messages.append(placeholder)
        if reuse_placeholder is not None and status is not None:
            resume = getattr(status, "resume", None)
            if resume is not None:
                resume()
        if group_stop_markup is not None and status is not None:
            # The stream scope rotated the stop token after the status bubble was minted;
            # refresh its inline button so a press during the first-chunk wait is not stale.
            replace_markup = getattr(status, "replace_reply_markup", None)
            if replace_markup is not None:
                await replace_markup(group_stop_markup)
        elif group_stop_markup is not None and reuse_placeholder is not None:
            # A reused bubble without a status wrapper still carries the previous token.
            with contextlib.suppress(Exception):
                await lumen_transport._tg_call(
                    placeholder.edit_reply_markup, reply_markup=group_stop_markup,
                    call_timeout=lumen_limits.TELEGRAM_REQUEST_TIMEOUT,
                )
        # A model attempt occurred (the request already went to the chunk generator);
        # an empty result is counted only for an early cutoff before display — a partial response was shown.
        lumen_quotas._record_stats_event("model_attempts")

        first_chunk_limit = _model_first_chunk_limit(_model_speed_key(provider, model_id), bot.FIRST_CHUNK_TIMEOUT_SEC)
        if deadline is not None:
            # The first chunk must not wait longer than the overall message budget: before it
            # the deadline was not checked and the wait could exceed the budget.
            first_chunk_limit = min(first_chunk_limit, max(0.5, deadline - time.monotonic()))
        piece_agen = _pieces_with_waiting_feedback(
            piece_agen, placeholder,
            first_chunk_limit=first_chunk_limit,
            first_task=first_task,
            status=status,
            wait_started=wait_started,
            reply_markup=group_stop_markup,
        )
        # The loop advances read_task with a timeout to the next frame: a chunk arrived —
        # we process it; if the timer has expired, render from the buffer. One sequential
        # task instead of a parallel painter: edits do not race with finalization,
        # between awaits, only text already scanned by the leak check is visible
        # (it runs to the first await after full_text +=).
        iterator = piece_agen.__aiter__()
        next_paint_ts = 0.0
        # The painter frame runs as a separate task: an edit is a round trip to Telegram through
        # the proxy (0.5-0.7 seconds), and while it was in flight, the loop would read chunks without
        # while showing it. Production on 11.11.2026 measured exactly 1 frame per second instead of a tick every
        # 0.55s; keep at most one edit in flight, and the next takes the earliest
        # fresh state (coalescing); we must always wait for it before finalization.
        def _schedule_paint(**kwargs) -> None:
            nonlocal paint_task
            if paint_task is not None and not paint_task.done():
                return
            paint_task = asyncio.ensure_future(_paint(**kwargs))

        async def _await_paint() -> None:
            nonlocal paint_task
            if paint_task is not None and not paint_task.done():
                await paint_task
            paint_task = None
        while True:
            if _stream_stop_requested(chat_id):
                raise _StoppedByUser()
            if read_task is None:
                read_task = asyncio.ensure_future(iterator.__anext__())
            if first_piece_ts is None:
                # Wake once every half second: otherwise /stop before the first chunk
                # waits for the first-chunk timeout and is treated as a model failure

                wait_left = 0.5
                if deadline is not None:
                    wait_left = min(wait_left, max(0.0, deadline - time.monotonic()))
            else:
                wait_left = max(0.0, next_paint_ts - time.monotonic())
            done, _pending = await asyncio.wait({read_task}, timeout=wait_left)
            if read_task not in done:
                if _stream_stop_requested(chat_id):
                    raise _StoppedByUser()
                if first_piece_ts is None:
                    # Wait for the first letter: the route deadline does not cut it off (that is
                    # done by
                    # a first-chunk timeout), and the stop was already checked above.
                    continue
                now_tick = time.monotonic()
                if deadline is not None and now_tick > deadline:
                    raise lumen_routes.RouteBudgetExceededError([f"{provider}:{model_id}"])
                if first_piece_ts is not None:
                    # Before the first letter, the frame renders a ticker; a second painter is unnecessary.
                    _schedule_paint()
                    next_paint_ts = now_tick + paint_interval
                continue
            try:
                piece = read_task.result()
            except StopAsyncIteration:
                break
            read_task = None
            if not piece:
                continue
            # Second stop check: the generator could set the flag between yields,
            # and the chunk arriving immediately after must be discarded, not shown.
            if _stream_stop_requested(chat_id):
                raise _StoppedByUser()
            now_piece = time.monotonic()
            # The overall route budget also applies to streaming, but a live stream is not cut by
            # 40-second cap: prod 11.11.2026 cut off a 5,700-character answer
            # at the 35th second, and the person saw “Connection interrupted”. While chunks
            # arrive, the budget is extended by a grace window with a cap below 60s,
            # which the relay cuts off; the chat lock is still held for MESSAGE_TOTAL_BUDGET_SEC.
            if deadline is not None:
                deadline = _stream_deadline(overall_start_ts, now_piece)
                if deadline_box is not None:
                    deadline_box[0] = deadline
                if now_piece >= deadline:
                    raise lumen_routes.RouteBudgetExceededError([f"{provider}:{model_id}"])
            first_piece = first_piece_ts is None
            if first_piece:
                first_piece_ts = now_piece
                reveal_base_ts = now_piece
                _pace_arm_edit_gate(chat_id, gate_interval)
                # The Activity line is set once on the first chunk: sec < 1 —
                # empty, as in Claude.
                if status is not None:
                    header_md = status.paint_header_md()
            else:
                arrival_ewma = _typing_arrival_update(arrival_ewma, len(piece), now_piece - (last_piece_ts or now_piece))
            last_piece_ts = now_piece
            full_text += piece

            marker_state = search_marker_state(full_text)
            if marker_state == "pending":
                continue
            if marker_state == "requested":
                # The model requests search: exit BEFORE the first edit, so no frame
                # with the marker, the bubble stays alive for the snippet pass.
                log.info('[stream] %s/%s asked for a web search instead of answering', provider, model_id)
                raise _SearchRequested(sent_messages[-1] if sent_messages else None, provider=provider, model_id=model_id)
            # Marker plus text: do not show the service line; keep the answer.
            # (A bare marker was handled above; without a marker this is a no-op.)
            # The old guard on search_marker_requested was already false here, so the
            # marker was painted and saved to history, unlike the non-streaming path.
            full_text = strip_search_marker(full_text)

            leak_kind = leak_scan.feed(piece)

            if leak_kind:
                # Check BEFORE edit_text so the leak does not have time to "flash" on screen.
                tag = "identity-leak" if leak_kind == "identity" else "injection-echo"
                log.warning(
                    '[%s] Stream %s/%s started leaking internal details/echoing an injected instruction — aborting the stream and showing a neutral reply instead (accumulated_len=%d)', tag, provider, model_id, len(full_text),
                )
                aclose = getattr(piece_agen, "aclose", None)
                if aclose is not None:
                    with contextlib.suppress(Exception):
                        await aclose()
                final_answer = _IDENTITY_LEAK_FALLBACK if leak_kind == "identity" else _INJECTED_PAYLOAD_ECHO_FALLBACK
                await _await_paint()
                _pace_take_edit_slot(chat_id, force=True)
                await lumen_transport._tg_call(
                    _stream_editor(sent_messages[-1], reply_markup=_active_markup(sent_messages[-1])),
                    final_answer, parse_mode=None, call_timeout=15.0, link_preview_options=NO_LINK_PREVIEW,
                )
                turn_committed = True
                await _remember_turn(state, history_text, user_text, final_answer, history_meta, chat_id)
                lumen_quotas._record_quota_usage(provider, model_id)
                _log_stream_usage()
                return final_answer, None

            # Trim provider artifacts and outer whitespace in the same coordinates
            # the finalizer uses: freezing raw text shifts the covered offset once
            # the final scrub drops leading lines/spaces.
            visible_text = _strip_provider_artifacts(
                _hold_back_open_tool_span(full_text[:leak_scan.safe_length(len(full_text))])
            )
            visible_tail = visible_text[covered_len:]
            if (
                not tail_chunks or len(tail_chunks) != 1
                or len(visible_tail) - tail_basis_len >= 1000
                or _tg_len(visible_tail) > lumen_limits.TG_MAX_LEN
            ):
                tail_chunks = _split_text_chunks(visible_tail, lumen_limits.TG_MAX_LEN)
                tail_basis_len = len(visible_tail)
                tail_updated_len = len(visible_tail)
            elif len(visible_tail) > tail_updated_len:
                # Keep the growing last bubble live between full re-splits (the
                # 1000-character threshold only bounds the O(n^2) chunker cost).
                tail_chunks[0] += _sanitize_text(visible_tail[tail_updated_len:])
                tail_updated_len = len(visible_tail)
            # The painter edits the same bubble on the way that finalization is about to
            # it: a late frame overwrote the final slice. The order of edits
            # Telegram server does not guarantee it.
            await _await_paint()
            # The collapsed “Thought for N s” block counts before the first text appears on screen:
            # Otherwise the status froze at “2 s” while the answer kept crawling for another twenty seconds.
            if status is not None and first_paint_ts is not None:
                status.note_extra_thought(first_paint_ts - overall_start_ts)
                # The line above the body is rebuilt too: otherwise, until the end of the answer
                # 'Thought for 2s' remained visible while the text was still being completed.
                header_md = status.paint_header_md()
            # Finalize all chunks except the last (growing) one using the same splitting as non-streamed replies.
            while len(frozen) + len(tail_chunks) > len(sent_messages):
                idx = len(sent_messages) - 1
                chunk_text = tail_chunks[0]
                if not chunk_text.strip():
                    # The boundary consumed the entire remainder (a tail of spaces only):
                    # continuation is unnecessary; the finalizer will append the tail.
                    break
                frozen.append(chunk_text)
                covered_len += _consumed_source_len(visible_text[covered_len:], chunk_text)
                tail_chunks = _split_text_chunks(visible_text[covered_len:], lumen_limits.TG_MAX_LEN)
                tail_basis_len = len(visible_text) - covered_len
                tail_updated_len = tail_basis_len
                # Continuation is opened by the FIRST real slice, not by "...":
                # a placeholder line followed immediately by an edit causes visible flicker
                # (item 6).
                open_md, open_html = _first_paint_frame(tail_chunks[0] if tail_chunks else "")
                # APP.bot — an aiogram Bot instance (the name bot is taken by the module).
                new_msg = await lumen_transport._tg_call(
                    APP.bot.send_message, chat_id=message.chat.id, text=open_html,
                    parse_mode=ParseMode.HTML, call_timeout=lumen_limits.TELEGRAM_REQUEST_TIMEOUT,
                    link_preview_options=NO_LINK_PREVIEW,
                    **({"reply_markup": group_stop_markup} if group_stop_markup is not None else {}),
                    **lumen_transport._reply_context(message),
                )
                if lumen_transport._tg_outcome_unknown(new_msg):
                    # The continuation bubble is edited
                    # as Message; unknown outcome = "not created", then follow the None path.
                    new_msg = None
                if new_msg is None:
                    # idx is NOT finalized yet — do not let the common except overwrite the displayed text with someone else's (the invariant "sent[-1] == chunks[-1]" no longer holds there).
                    note = lumen_chat_state._t(message.chat.id, "stream_note_send_fail")
                    with contextlib.suppress(Exception):
                        # The mark is more important than the chunk's tail (see _append_note_fit).
                        await lumen_transport._tg_call(
                            _stream_editor(sent_messages[idx], reply_markup=_active_markup(sent_messages[idx])),
                            _append_note_fit(chunk_text, note, lumen_limits.TG_MAX_LEN),
                            parse_mode=ParseMode.HTML, call_timeout=15.0, link_preview_options=NO_LINK_PREVIEW,
                        )
                    final_answer = _history_safe_answer(full_text.strip())
                    turn_committed = True
                    await _remember_turn(state, history_text, user_text, final_answer, history_meta, chat_id)
                    lumen_quotas._record_quota_usage(provider, model_id)
                    _log_stream_usage()
                    return final_answer, None
                if not edits_dead:
                    # Finalization requires an edit: the boundary was frozen, but the text
                    # must catch up with it immediately (force takes the slot).
                    _pace_take_edit_slot(chat_id, force=True)
                    edit_ok = await lumen_transport._tg_call(
                        _stream_editor(sent_messages[idx], reply_markup=_active_markup(sent_messages[idx])),
                        _final_chunk_html(chunk_text, idx),
                        parse_mode=ParseMode.HTML, call_timeout=15.0,
                        link_preview_options=NO_LINK_PREVIEW,
                    )
                    # A series of failed edits in a row — the message was deleted mid-stream:
                    # stop editing after this point; send the remaining answer as a new message at the end.
                    edit_fail_streak = 0 if edit_ok is not None else edit_fail_streak + 1
                    edits_dead = edit_fail_streak >= 3
                    if edit_ok is not None and idx == last_finalized_idx + 1:
                        # Only a contiguous confirmed prefix counts: a later success
                        # must not hide an earlier chunk that only got its preview.
                        last_finalized_idx = idx
                sent_messages.append(new_msg)
                if len(sent_messages) > 1:
                    await _clear_group_markup(sent_messages[-2])
                # The new message is already open in the first slice: no second edit is needed.
                last_painted_plain = open_md
                last_painted_html = open_html
                # A new message is a new "page"; display in it starts at this slice.
                reveal_base_ts = time.monotonic()
                next_paint_ts = reveal_base_ts + paint_interval

            # First frame immediately, from FIRST_PAINT_MIN_CHARS characters: a frozen
            # "Thinking..." for a full interval is no longer caught (item 2). The rest —
            # on the timer; if a chunk arrives before the tick, no extra edit is made.
            if first_piece:
                await _paint(force=True, min_reveal=FIRST_PAINT_MIN_CHARS)
                next_paint_ts = time.monotonic() + paint_interval
            elif time.monotonic() >= next_paint_ts:
                _schedule_paint()
                next_paint_ts = time.monotonic() + paint_interval

        # An in-flight edit must not outlive the final state: two edits to one bubble
        # simultaneously — a content race, not coalescing.
        await _await_paint()
        # Classifier labels and tool markup are not a response: the chat must
        # see the next model, not 39 characters of "User Safety: safe".
        full_text = _strip_provider_artifacts(full_text)
        if _is_empty_like(full_text):
            # An empty stream is a failure, but the placeholder is returned to the caller (see the docstring).
            keep_placeholder_live = True
            return None, sent_messages[-1]

        # Measurements exclude catch-up (the pause must not skew the estimate); catch-up pauses in the model's total are deliberate (visible latency matters).
        _record_typing_speed(pace_key, time.monotonic() - overall_start_ts, len(full_text))
        _record_model_latency(
            _model_speed_key(provider, model_id),
            total_sec=time.monotonic() - overall_start_ts,
            ttf_sec=(first_piece_ts - overall_start_ts) if first_piece_ts is not None else None,
        )

        # Final scrub BEFORE the last edit: otherwise the user saw the answer,
        # which had already entered history cleaned.
        raw_full = full_text.strip()
        _polish_src = f"{provider}_stream_final:{model_id}"
        full_text, shown_len = _finalize_filtered_stream_text(
            raw_full, provider=provider, model_id=model_id, provenance=provenance,
            covered_len=covered_len, source=_polish_src,
        )
        await _refilter_frozen_bubbles()
        final_tail = _split_text_chunks(full_text[shown_len:], lumen_limits.TG_MAX_LEN)
        final_chunks = frozen + final_tail
        # The painter and the remainder must see the FINAL tail (after scrubbing), not
        # pre-final: otherwise catch-up frames render a stale buffer.
        tail_chunks = final_tail
        tail_already_final = False
        if not edits_dead and len(final_chunks) > len(sent_messages):
            # Incremental splitting lags by 1000 characters: by the final
            # a new chunk could arrive, and the last edit erased the answer
            # the tail. Send the missing messages.
            while len(final_chunks) > len(sent_messages):
                idx = len(sent_messages) - 1
                _pace_take_edit_slot(chat_id, force=True)
                edit_ok = await lumen_transport._tg_call(
                    _stream_editor(sent_messages[idx], reply_markup=_active_markup(sent_messages[idx])),
                    _final_chunk_html(final_chunks[idx], idx),
                    parse_mode=ParseMode.HTML, call_timeout=15.0,
                    link_preview_options=NO_LINK_PREVIEW,
                )
                if APP.bot is None:
                    edits_dead = True
                    break
                # None from _tg_call meant both flood-429 and "message is not modified"—
                # a semantic no-op is now intercepted in _stream_editor as
                # a success, it does not join the failure streak.
                edit_fail_streak = 0 if edit_ok is not None else edit_fail_streak + 1
                edits_dead = edit_fail_streak >= 3
                if edit_ok is not None and idx == last_finalized_idx + 1:
                    last_finalized_idx = idx
                if edits_dead:
                    break
                next_chunk = final_chunks[idx + 1]
                new_msg = await lumen_transport._tg_call(
                    APP.bot.send_message, chat_id=message.chat.id,
                    text=_md_to_html(next_chunk),
                    parse_mode=ParseMode.HTML, call_timeout=lumen_limits.TELEGRAM_REQUEST_TIMEOUT,
                    link_preview_options=NO_LINK_PREVIEW,
                    **({"reply_markup": group_stop_markup} if group_stop_markup is not None else {}),
                    **lumen_transport._reply_context(message),
                )
                if lumen_transport._tg_outcome_unknown(new_msg):
                    # The continuation may already be delivered. Stop without the definite-failure
                    # fallback, which would send the complete answer a second time.
                    delivery_unknown = True
                    edits_dead = True
                    break
                if new_msg is None:
                    edits_dead = True
                    break
                sent_messages.append(new_msg)
                if len(sent_messages) > 1:
                    await _clear_group_markup(sent_messages[-2])
                # The new message already contains the full chunk: no catch-up is needed for it.
                last_painted_plain = next_chunk
                last_painted_html = _md_to_html(next_chunk)
                reveal_base_ts = time.monotonic()
            tail_already_final = not edits_dead and last_painted_plain == final_chunks[-1]
        target_full = final_chunks[-1]
        already_shown_len = len(last_painted_plain) if last_painted_plain and target_full.startswith(last_painted_plain) else 0
        remaining_len = len(target_full) - already_shown_len
        if remaining_len > 0 and not edits_dead:
            typing_speed = _typing_display_speed(arrival_ewma, pace_key)
            # Calculate the output-tail budget in ticks from seconds, not from a gesticulation
            # groups of eight: otherwise a long tail is displayed in several jumps.
            # At the same time, do not exceed the remaining message budget.
            catchup_sec = (bot.STREAM_TYPING_MAX_CATCHUP_GROUP_SEC if is_group
                             else bot.STREAM_TYPING_MAX_CATCHUP_SEC)
            if deadline is not None:
                catchup_sec = min(catchup_sec, max(0.0, deadline - time.monotonic()))
            # A tick is a pause + edit: an edit through the relay costs 0.5–0.7 s, and without
            # of this step, the budget counted only sleep.
            step_sec = bot.STREAM_TYPING_TICK_SEC + bot.STREAM_TYPING_STEP_RTT_SEC
            max_ticks = _catchup_tick_budget(catchup_sec, step_sec)
            # When the tail cannot be shown at <=60-char frames within max_ticks, the
            # helper returns no steps and the final edit below shows it at once.
            for step_len in _typing_catchup_steps(remaining_len, typing_speed, bot.STREAM_TYPING_TICK_SEC, max_ticks):
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if _stream_stop_requested(chat_id):
                    # /stop during completion: stop appending and the flag
                    # consume it; otherwise it leaks into the next update

                    _consume_stream_stop(chat_id)
                    raise _StoppedByUser()
                await bot._typing_sleep(bot.STREAM_TYPING_TICK_SEC)
                # The remainder is rendered by the same painter: the same coalescing, partial-safe
                # markup and the overall per-chat edit budget (items 1 and 12).
                await _paint(min_reveal=already_shown_len + step_len)

        # Final — with full HTML conversion (partial frames before this had
        # closed tail markup; here it is real).
        final_text = final_chunks[-1]
        if edits_dead and not delivery_unknown:
            # Edits died to a series of network failures: the message was removed in the middle of
            # stream: send the remainder as a new message (_send_text inside splits it into parts
            # itself), otherwise the user will not see it. The remainder starts at the last
            # bubble's chunk, not at the first character: earlier bubbles stay visible, and
            # re-sending the whole answer duplicated it.
            if frozen:
                # Re-send from the first chunk whose finalization was not confirmed:
                # a chunk whose edit succeeded is fully on screen, while a chunk that
                # only got its preview would be lost.
                start = min(last_finalized_idx + 1, len(final_chunks) - 1)
                remainder = "".join(final_chunks[start:])
            else:
                remainder = full_text.strip()
            await lumen_rich._safe_reply(message, remainder)
        elif len(final_chunks) == 1 and status is not None:
            # The final composition is a mandatory edit: it takes the shared per-chat
            # slot so a concurrent status tick does not race it into a 429.
            _pace_take_edit_slot(chat_id, force=True)
            # The activity block remains only where there were real stages
            # (search/media/link). Claude currently shows a simple answer without it.
            compose_with_reason = getattr(status, "compose_answer_with_reason", None)
            if compose_with_reason is not None:
                html_text, plain_text, compose_reason = compose_with_reason(final_text)
            else:
                html_text, plain_text = status.compose_answer(final_text)
                compose_reason = "composed" if html_text is not None else "table"
            if html_text is None:
                # Table/rich goes without a quote, but the saved stream header remains,
                # if both final forms fit. Overflow/no_prefix gets no header.
                body = final_text
                if compose_reason == "table" and header_md:
                    candidate = header_md + "\n\n" + final_text
                    if (_tg_len(candidate) <= lumen_limits.TG_MAX_LEN
                            and _tg_len(_md_to_html(candidate)) <= lumen_limits.TG_MAX_LEN
                            and (not lumen_limits.RICH_MESSAGES_ENABLED
                                 or _tg_len(_rich_html_with_limit(candidate)) <= lumen_limits.TG_MAX_LEN)):
                        body = candidate
                await lumen_rich._edit_message_quietly(
                    sent_messages[-1], body, call_timeout=15.0,
                    link_preview_options=NO_LINK_PREVIEW, **_markup_kwargs(sent_messages[-1]),
                )
            else:
                edited = await lumen_transport._tg_call(
                    _stream_editor(sent_messages[-1], reply_markup=_active_markup(sent_messages[-1])), html_text,
                    parse_mode=ParseMode.HTML, call_timeout=15.0, retries=2,
                    link_preview_options=NO_LINK_PREVIEW,
                )
                if edited is None and not edits_dead:
                    # One HTML retry after a pause: a one-off 429 must not cost
                    # markup to the entire response.
                    await asyncio.sleep(0.7)
                    edited = await lumen_transport._tg_call(
                        _stream_editor(sent_messages[-1], reply_markup=_active_markup(sent_messages[-1])), html_text,
                        parse_mode=ParseMode.HTML, call_timeout=15.0, retries=2,
                        link_preview_options=NO_LINK_PREVIEW,
                    )
                if edited is None:
                    # The last line of defense is plain text without markdown syntax.
                    from lumen.sending import _strip_markdown
                    # Emergency plain fallback carries only the answer body: dumping
                    # the activity lines as plain text looked like a broken expandable block.
                    await lumen_transport._tg_call(
                        _stream_editor(sent_messages[-1], reply_markup=_active_markup(sent_messages[-1])),
                        _strip_markdown(final_text, keep_link_urls=True), parse_mode=None, call_timeout=15.0,
                        link_preview_options=NO_LINK_PREVIEW,
                    )
        else:
            if not tail_already_final and not delivery_unknown:
                # HTML->plain fallback — inside _edit_message_quietly (previously duplicated manually here).
                # The sent tail already contains the final HTML: another edit
                # would receive "not modified" and strip links/markup.
                # An unknown continuation is not in sent_messages; editing its predecessor
                # with final_text would overwrite the first chunk with the tail.
                _pace_take_edit_slot(chat_id, force=True)
                body = final_text
                if header_md and len(final_chunks) == 1:
                    body = header_md + "\n\n" + final_text
                await lumen_rich._edit_message_quietly(
                    sent_messages[-1], body, call_timeout=15.0,
                    link_preview_options=NO_LINK_PREVIEW, **_markup_kwargs(sent_messages[-1]),
                )

    except _StoppedByUser:
        # Intentional stop: the partial text stays on screen and is saved to
        # history below. Do NOT set stream_interrupted — automatic continuation after
        # an intentional stop does not trigger; “continue” works through interrupted.
        # The provider request was already started (first_task runs before the loop),
        # so stopping before the first chunk must not refund the daily slot.
        if not _ANSWER_COUNTED.get():
            lumen_quotas._mark_user_daily_attempted(gemini=(provider == "gemini"))
        state["interrupted"] = True
        state["stopped_by_user"] = True
        _consume_stream_stop(chat_id)
        log.info("[stop] chat=%s provider=%s model=%s shown=%d",
                 chat_id, provider, model_id, len(full_text or ""))
        lumen_chat_state.mark_state_dirty(chat_id)
        if sent_messages:
            with contextlib.suppress(Exception):
                # Stop can arrive before a sentence boundary, so the incremental
                # gate has not scanned the tail yet. Never paint it unsanitized.
                stop_source = f"{provider}_stream_stop:{model_id}"
                raw_stopped = _strip_provider_artifacts(full_text)
                full_text, stop_covered_len = _finalize_filtered_stream_text(
                    raw_stopped, provider=provider, model_id=model_id, provenance=provenance,
                    covered_len=covered_len, source=stop_source,
                )
                tail_text = full_text[stop_covered_len:] if frozen or covered_len else full_text
                note = lumen_chat_state._t(message.chat.id, "stream_note_stopped")
                await _await_paint()
                await _refilter_frozen_bubbles()
                _pace_take_edit_slot(chat_id, force=True)
                await lumen_transport._tg_call(
                    _stream_editor(sent_messages[-1], reply_markup=_active_markup(sent_messages[-1])),
                    _append_note_fit(tail_text, note, lumen_limits.TG_MAX_LEN),
                    parse_mode=ParseMode.HTML, call_timeout=15.0,
                    link_preview_options=NO_LINK_PREVIEW,
                )
    except _SearchRequested:
        # The next search pass reuses the bubble and status.
        keep_placeholder_live = True
        # Not a model failure: cooldown, quarantine, and model_failures have nothing to do with it.
        # But the provider call already cost the provider money: record the spend; the limit
        # for the person — no.
        lumen_quotas._record_quota_usage(provider, model_id)
        raise
    except Exception as exc:
        if _is_empty_like(full_text):
            # 429 before the first chunk — into /stats and briefly out of routing. The daily limit
            # until morning, a one-minute spike — a short cooldown.
            try:
                _txt = lumen_errors._error_text(exc).strip() or exc.__class__.__name__
                if lumen_errors._classify_model_error(lumen_errors._error_status(exc, _txt), _txt) == "rate_limit":
                    # Only Gemini recognizes a daily quota: Munito has windowed limits
                    # (200 requests in 30 seconds); there is no reason to keep it at 429 until morning.
                    _daily = provider == "gemini" and lumen_routes._is_gemini_daily_quota(_txt)
                    if _daily:
                        lumen_chat_state._mark_quota_exhausted(provider, model_id)
                    else:
                        lumen_quotas._mark_rate_limited(provider, model_id)
                else:
                    # 503/404 and other "unavailable" errors get a cooldown on the same terms
                    from lumen.route_execution import _mark_model_unavailable
                    _mark_model_unavailable(provider, model_id, exc)
            except Exception:
                pass
            # Do NOT remove the placeholder — return it for reuse (see the docstring).
            log.warning('[stream] Stream %s/%s failed before showing any content, falling back to a regular call (error=%s, status=%s)', provider, model_id, type(exc).__name__, _error_status(exc, ""))
            lumen_quotas._record_stats_event("model_failures")
            keep_placeholder_live = True
            return None, (sent_messages[-1] if sent_messages else None)
        log.warning('[stream] Stream %s/%s failed after partially showing the response, finishing as-is (error=%s, status=%s)', provider, model_id, type(exc).__name__, _error_status(exc, ""))
        if _detect_identity_leak(full_text):
            # The last safeguard (the main check runs on every chunk above).
            log.warning('[identity-leak] Leak caught by the fallback guard (provider=%s, model=%s, accumulated_len=%d)', provider, model_id, len(full_text))
            full_text = _IDENTITY_LEAK_FALLBACK
            with contextlib.suppress(Exception):
                await _await_paint()
                _pace_take_edit_slot(chat_id, force=True)
                await lumen_transport._tg_call(
                    _stream_editor(sent_messages[-1], reply_markup=_active_markup(sent_messages[-1])),
                    _IDENTITY_LEAK_FALLBACK, parse_mode=None, call_timeout=15.0,
                    link_preview_options=NO_LINK_PREVIEW,
                )
        elif _detect_injected_payload_echo(full_text):
            log.warning('[injection-echo] Injected-instruction echo caught by the fallback guard (provider=%s, model=%s, accumulated_len=%d)', provider, model_id, len(full_text))
            full_text = _INJECTED_PAYLOAD_ECHO_FALLBACK
            with contextlib.suppress(Exception):
                await _await_paint()
                _pace_take_edit_slot(chat_id, force=True)
                await lumen_transport._tg_call(
                    _stream_editor(sent_messages[-1], reply_markup=_active_markup(sent_messages[-1])),
                    _INJECTED_PAYLOAD_ECHO_FALLBACK, parse_mode=None, call_timeout=15.0,
                    link_preview_options=NO_LINK_PREVIEW,
                )
        # if the turn was already recorded by an earlier branch (identity leak or
        # unsent continuation bubble), the answer is whole both in history and on screen. The edit
        # below would target someone else's already-shown bubble (line 811 invariant) and would mark
        # a complete answer as interrupted, so the branch is skipped entirely.
        elif not turn_committed:
            with contextlib.suppress(Exception):
                # Set the marker on the TAIL from the frozen boundary: a full recalculation
                # shift boundaries and move displayed text between bubbles
                # (item 5; previously the tail of the recomputed split overwrote what was
                # displayed).
                raw_visible = _strip_provider_artifacts(full_text)
                _interrupted_source = f"{provider}_stream_interrupted:{model_id}"
                tail_visible, tail_covered_len = _finalize_filtered_stream_text(
                    raw_visible, provider=provider, model_id=model_id, provenance=provenance,
                    covered_len=covered_len, source=_interrupted_source,
                )
                tail_text = tail_visible[tail_covered_len:] if frozen or covered_len else tail_visible
                full_text = tail_visible
                note = lumen_chat_state._t(message.chat.id, "stream_note_interrupted")
                await _await_paint()
                await _refilter_frozen_bubbles()
                _pace_take_edit_slot(chat_id, force=True)
                await lumen_transport._tg_call(
                    _stream_editor(sent_messages[-1], reply_markup=_active_markup(sent_messages[-1])),
                    _append_note_fit(tail_text, note, lumen_limits.TG_MAX_LEN),
                    parse_mode=ParseMode.HTML, call_timeout=15.0, link_preview_options=NO_LINK_PREVIEW,
                )
            # The partial answer is already displayed and will be saved to history below; remember that
            # it was cut off: the word “continue” will resume from the interruption point (_continue_after_interrupt).
            # stream_interrupted survives a successful return: otherwise _handle_message_core
            # cleared the shared flag and 'continue' stopped working.
            state["interrupted"] = True
            state["stream_interrupted"] = True
            lumen_chat_state.mark_state_dirty(chat_id)
    except asyncio.CancelledError:
        # The route-level cancellation cleanup is outside the streaming branch; an empty
        # "Thinking..." placeholder would otherwise stay in the chat after a graceful drain.
        if not full_text.strip() and sent_messages and not keep_placeholder_live:
            with contextlib.suppress(BaseException):
                await lumen_rich._delete_message_quietly(sent_messages[0])
        # hard task cancellation on graceful
        # shutdown (bot._drain_inflight_tasks) bypassed the Exception branch, and the turn
        # vanished from history entirely: the user saw half the response on screen, and
        # after restart a continuation request denied it. We write only synchronously — await
        # here is interrupted by re-cancellation, and the snapshot goes out via the final
        # _flush_state_now after task draining.
        # A cancellation arriving inside await
        # _remember_turn reached here with the pair of utterances already recorded; a repeated
        # append duplicated the turn, flags marked the full response as interrupted, and a continuation request
        # re-read what was already complete.
        if not turn_committed:
            state["interrupted"] = True
            try:
                lumen_memory.append_user_from_meta(
                    state,
                    _history_user_text(history_text if history_text is not None else user_text),
                    history_meta,
                )
                if not _is_empty_like(full_text):
                    state["stream_interrupted"] = True
                    lumen_memory.append_assistant(state, _history_safe_answer(full_text.strip()),
                                                  replied_to=lumen_memory.assistant_replied_to(history_meta))
            except Exception:  # noqa: BLE001 - cancellation must not drown in a side error
                pass
        lumen_chat_state.mark_state_dirty(chat_id)
        raise
    finally:
        if not keep_placeholder_live:
            _consume_stream_stop(chat_id)
        _end_stream_stop_scope(chat_id)
        # First stop everyone who can still edit the bubble. Button cleanup must
        # be the last Telegram edit, otherwise a late frame would restore it.
        if read_task is not None and not read_task.done():
            read_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await read_task
        if paint_task is not None and not paint_task.done():
            paint_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await paint_task
        if not first_task.done():
            first_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await first_task
        aclose = getattr(piece_agen, "aclose", None)
        if aclose is not None:
            with contextlib.suppress(Exception):
                await aclose()
        status_cleared_markup = False
        # A cancellation must not skip the rest of the cleanup: the Stop square
        # stayed in the composer and the per-chat edit gate leaked, so the chat
        # stayed throttled. Every cleanup await is guarded
        # separately and the cancellation is re-raised at the very end.
        pending_cancel: asyncio.CancelledError | None = None

        async def _cleanup(coro) -> None:
            nonlocal pending_cancel
            try:
                await coro
            except asyncio.CancelledError as exc:
                pending_cancel = exc
            except Exception:
                pass

        if not keep_placeholder_live and status is not None:
            stop = getattr(status, "stop", None)
            if stop is not None:
                await _cleanup(stop())
            if getattr(status, "reply_markup", None) is not None:
                clear = getattr(status, "clear_reply_markup", None)
                if clear is not None:
                    await _cleanup(clear())
                status_cleared_markup = True
        # Keep the Stop square while the bubble is handed to the next stream attempt or
        # search pass; remove it once the turn leaves streaming.
        if not keep_placeholder_live:
            if status is not None:
                status.has_stop_keyboard = False
            await _cleanup(_clear_stop_keyboard(message))
            if sent_messages and not (
                status_cleared_markup and status is not None
                and sent_messages[-1] is status.message
            ):
                await _cleanup(_clear_group_markup(sent_messages[-1]))
        # The gate dicts are process-lifetime state: a finished stream must not leave
        # stale throttle entries behind. A live placeholder hands
        # over to the next pass, which re-arms the gate on its first chunk.
        if not keep_placeholder_live:
            _pace_clear_edit_gate(chat_id)
        if pending_cancel is not None:
            raise pending_cancel

    # Empty full_text never reaches here — there is no "Empty response" branch.
    # The scrub has already been applied before the final edit (see above).
    final_answer = full_text
    lumen_router_config._record_model_outcome(provider, model_id,
                              bad=_detect_garbled_mix(full_text.strip()) and not _is_garbled_echo(full_text.strip(), user_text))
    final_answer = _history_safe_answer(final_answer)
    # the identity-leak and send-fail branches record the turn themselves and only
    # then return control; if a non-cancellation
    # exception occurred between the write and return, the common handler reached here and the same pair was written to history again.
    # The flag is already set in both early branches; the check is the same as in the cancellation branch.
    if not turn_committed:
        await _remember_turn(state, history_text, user_text, final_answer, history_meta, chat_id)
    lumen_quotas._record_quota_usage(provider, model_id)
    if provenance is not None:
        finish_reason = (stream_meta or {}).get("finish_reason")
        if finish_reason:
            # How the answer ended, for the truncation note, auto-continuation and the trace.
            # Only a successful return reaches here; a failed stream keeps its own markers.
            provenance["finish_reason"] = str(finish_reason)
            if str(finish_reason) == "length":
                log.info("[stream] %s/%s hit the output cap", provider, model_id)
    # Judge smoothness over the typing window, not the whole answer: the first chunk might
    # arrive at second 15, yielding frames=4 — not jumps, but a short tail after
    # of a long wait.
    _now_end = time.monotonic()
    _ttft = (first_piece_ts - overall_start_ts) if first_piece_ts is not None else -1.0
    _paint_span = (_now_end - first_piece_ts) if first_piece_ts is not None else 0.0
    log.info("[stream] smoothness frames=%d max_step=%d chars=%d sec=%.1f ttft=%.1f paint_span=%.1f",
             paint_frames, paint_max_step, len(final_answer), _now_end - overall_start_ts, _ttft, _paint_span)
    _log_stream_usage()
    return final_answer, None

async def _try_gemini_streaming(chat_id: int, user_text: str, message: Message, model_id: str, *, deadline: float | None = None, status=None, history_text=None, reuse_placeholder=None, wait_started=None, history_meta=None, effort=None, provenance: dict | None = None) -> tuple[str | None, Message | None]:
    """The _run_streaming_reply wrapper for Gemini (builds contents/config)."""
    from lumen import chat_state as lumen_chat_state
    conf = GEMINI_MODELS.get(model_id, {})
    if not conf.get("stream", True):
        return None, None
    state = lumen_chat_state.get_state(chat_id)
    contents = await lumen_routes._build_gemini_turn_contents(chat_id, user_text, history_meta=history_meta)
    call_contents, gconfig = lumen_routes._build_gemini_call_config(
        model_id, contents, memory_summary=lumen_chat_state._prompt_memory_summary(state), effort=effort,
    )
    deadline_box = deadline if isinstance(deadline, list) else (
        [deadline] if deadline is not None else None
    )
    stream_meta: dict = {}
    piece_agen = _gemini_stream_pieces(
        model_id, call_contents, gconfig, deadline=deadline_box, stream_meta=stream_meta,
    )
    return await _run_streaming_reply(chat_id, user_text, message, provider="gemini", model_id=model_id, piece_agen=piece_agen, deadline=deadline_box, status=status, history_text=history_text, reuse_placeholder=reuse_placeholder, wait_started=wait_started, history_meta=history_meta, provenance=provenance, stream_meta=stream_meta)

async def _try_munito_streaming(chat_id: int, user_text: str, message: Message, model_id: str, *, deadline: float | None = None, status=None, history_text=None, reuse_placeholder=None, wait_started=None, history_meta=None, effort=None, provenance: dict | None = None) -> tuple[str | None, Message | None]:
    """_run_streaming_reply wrapper for Munito (SSE via chat/completions), with untrimmed memory; see ask_munito_text."""
    messages = await lumen_routes._build_openai_turn_messages(
        chat_id, user_text, model_id, history_meta=history_meta,
    )
    # The generator goes through bot.: tests replace _munito_stream_pieces with a fake.
    deadline_box = deadline if isinstance(deadline, list) else (
        [deadline] if deadline is not None else None
    )
    stream_meta: dict = {}
    piece_agen = _munito_stream_pieces(
        model_id, messages, deadline=deadline_box, effort=effort, stream_meta=stream_meta,
    )
    return await _run_streaming_reply(chat_id, user_text, message, provider="munito", model_id=model_id, piece_agen=piece_agen, deadline=deadline_box, status=status, history_text=history_text, reuse_placeholder=reuse_placeholder, wait_started=wait_started, history_meta=history_meta, provenance=provenance, stream_meta=stream_meta)

# Stream-stop flags and per-update deadline (B2.3 from bot.py).
# Overall message deadline: every stage takes min(its timeout, remaining time), or
# lock + search + route + summary together took up to two minutes.
_MSG_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("msg_deadline", default=None)

# One update = one daily-limit charge. The second and third route passes
# (retry after [[SEARCH]], a freshness retry, auto-continuation) — this is the same
# a response to the person, not a new one: without the flag, 30 messages were consumed in 15.
_ANSWER_COUNTED: contextvars.ContextVar[bool] = contextvars.ContextVar("answer_counted", default=False)

# Stopping an answer: /stop sets the flag; the stream loop exits at
# next chunk; partial text stays on screen and is saved to history. One
# active stream per chat; the user is the question's author, and refusal is silent.
_STREAM_STOPS: dict[int, dict[str, object]] = {}


def _begin_stream_stop_scope(chat_id: int, user_id: int | None, *, stream: bool = False) -> None:
    """Scope with depth: the outer one covers the entire update (so /stop works
    during the search phase too), the inner one covers streaming. The flag survives a nested scope."""
    entry = _STREAM_STOPS.get(chat_id)
    if entry is None:
        entry = {"event": asyncio.Event(), "user_id": user_id, "depth": 0,
                 "token": secrets.token_hex(4)}
        _STREAM_STOPS[chat_id] = entry
    if user_id is not None and entry.get("user_id") is None:
        entry["user_id"] = user_id
    depth = int(entry.get("depth") or 0)
    # The queue may open the external area of the next message before completion
    # the current one. Change the token only when entering a new stream, so the button
    # of the previous answer did not clear the next one.
    if stream and depth == 1:
        entry["token"] = secrets.token_hex(4)
        entry["user_id"] = user_id
    entry["depth"] = depth + 1


def _end_stream_stop_scope(chat_id: int) -> None:
    entry = _STREAM_STOPS.get(chat_id)
    if not entry:
        return
    entry["depth"] = int(entry.get("depth") or 0) - 1
    if entry["depth"] <= 0:
        _STREAM_STOPS.pop(chat_id, None)


def _stream_stop_token(chat_id: int) -> str | None:
    entry = _STREAM_STOPS.get(chat_id)
    return str(entry.get("token")) if entry and entry.get("token") else None


def _stream_stop_requested(chat_id: int) -> bool:
    entry = _STREAM_STOPS.get(chat_id)
    event = entry.get("event") if entry else None
    return bool(event is not None and event.is_set())


def _consume_stream_stop(chat_id: int) -> None:
    """Stop completed: the flag and author are reset, otherwise the next queued update in the same chat silently turns off."""
    entry = _STREAM_STOPS.get(chat_id)
    if not entry:
        return
    event = entry.get("event")
    if event is not None:
        event.clear()
    entry["user_id"] = None


def _request_stream_stop(chat_id: int, user_id: int | None = None, *, token: str | None = None) -> bool:
    """True means the flag is set. Another person in a group cannot stop the answer. The token protects against a late press of a button from a previous answer."""
    entry = _STREAM_STOPS.get(chat_id)
    if not entry:
        return False
    if token is not None and entry.get("token") != token:
        return False
    owner = entry.get("user_id")
    if owner is not None and user_id is not None and user_id != owner and user_id != lumen_config.OWNER_ID:
        return False
    event = entry.get("event")
    if event is None or event.is_set():
        return False
    event.set()
    return True


def _msg_remaining_sec() -> float | None:
    """Time remaining before the message ceiling; None means processing outside handle_message."""
    deadline = _MSG_DEADLINE.get()
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def _deadline_within_message(seconds: float) -> float:
    """Stage deadline that does not exceed the message's overall cap."""
    now = time.monotonic()
    remaining = _msg_remaining_sec()
    return now + seconds if remaining is None else now + min(seconds, remaining)
