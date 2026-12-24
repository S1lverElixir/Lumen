"""lumen/transport_calls.py — Telegram API calls: proxy rotation, retries, _tg_call/telegram_api_call; the breaker class and sessions are defined in lumen_telegram_transport and imported here; this module only uses them."""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import math
import os
import re
import socket
import sys
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp.http_exceptions import HttpProcessingError
from aiogram.client.telegram import TelegramAPIServer
from aiogram.types import EphemeralMessageParameters
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramConflictError,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)

from lumen.errors import _error_status
from lumen.telegram_transport import (
    PROXY_AUTH_HEADER,
    IPv4AiohttpSession,
    _TelegramProxyCircuitBreaker,
    _looks_like_proxy_garbage,
    close_telegram_session as _lumen_close_telegram_session,
    get_telegram_session as _lumen_get_telegram_session,
    proxy_auth_middlewares,
)
from lumen import limits as lumen_limits
from lumen import config as lumen_config
from lumen import errors as lumen_errors
from lumen import proxy_url as lumen_proxy_url

log = logging.getLogger("bot")


def _reply_context(message: Any) -> dict[str, Any]:
    """Send fields that Message.answer()/reply() copy from the incoming message and a bare
    chat_id call silently drops.

    A forum topic is the visible case: the first chunk is sent as a reply inside the topic, while
    every following chunk, TTS part or slideshow lands in General. A business connection is the
    same class of bug for Business chats."""
    context: dict[str, Any] = {}
    if getattr(message, "is_topic_message", False):
        thread_id = getattr(message, "message_thread_id", None)
        if isinstance(thread_id, int) and not isinstance(thread_id, bool):
            context["message_thread_id"] = thread_id
    business_connection_id = getattr(message, "business_connection_id", None)
    if isinstance(business_connection_id, str) and business_connection_id:
        context["business_connection_id"] = business_connection_id
    topic = getattr(message, "direct_messages_topic", None)
    topic_id = getattr(topic, "topic_id", None) if topic is not None else None
    if isinstance(topic_id, int) and not isinstance(topic_id, bool):
        context["direct_messages_topic_id"] = topic_id
    if getattr(message, "ephemeral_message_id", None):
        from_user = getattr(message, "from_user", None)
        receiver_id = getattr(from_user, "id", None) if from_user is not None else None
        if isinstance(receiver_id, int) and not isinstance(receiver_id, bool):
            context["ephemeral_message_parameters"] = EphemeralMessageParameters(
                receiver_user_id=receiver_id,
            )
    return context

# Deferred closures of old aiogram sessions: keep references so garbage collection
# does not kill the task prematurely.
_deferred_session_closes: set[asyncio.Task] = set()


async def _close_session_later(session) -> None:
    """Let live requests finish: closing the session underneath them caused
    \"Session is closed\" and lost edits from other chats (review 17.11.2026)."""
    try:
        await asyncio.sleep(max(5.0, float(lumen_limits.TELEGRAM_REQUEST_TIMEOUT) + 5.0))
        with contextlib.suppress(Exception):
            await session.close()
    except asyncio.CancelledError:
        raise


async def _get_telegram_session() -> aiohttp.ClientSession:
    return await _lumen_get_telegram_session(
        lumen_limits.TELEGRAM_REQUEST_TIMEOUT,
        proxy_secret=lumen_config.LUMEN_PROXY_SECRET,
        proxy_base_urls=_valid_proxy_scopes(_TELEGRAM_PROXY_CANDIDATES),
    )

async def _rotate_telegram_proxy() -> bool:
    """The next candidate in _TELEGRAM_PROXY_CANDIDATES, in rotation. True means the cycle
    has not closed, so we can try immediately without pausing; False means there are
    no candidates or all have been tried, and the caller pauses for the breaker. The
    aiogram session is recreated (the server is baked into it); the aiohttp session
    is not (the URL is assembled on the fly)."""
    from lumen.app_context import APP
    global TELEGRAM_API_BASE_URL
    async with _proxy_rotation_lock:
        candidates = _valid_proxy_scopes(_TELEGRAM_PROXY_CANDIDATES)
        if len(candidates) < 2:
            return False
        try:
            current_idx = candidates.index(TELEGRAM_API_BASE_URL)
        except ValueError:
            current_idx = -1
        new_idx = (current_idx + 1) % len(candidates)
        new_url = candidates[new_idx]
        old_url = TELEGRAM_API_BASE_URL
        # The session is built BEFORE modifying globals (review 30.11.2026, three critics): the previous order
        # left TELEGRAM_API_BASE_URL already switched to an address that no session
        # uses, - rotation was half-applied.
        new_session = None
        if APP.bot is not None:
            new_session = IPv4AiohttpSession(
                api=TelegramAPIServer.from_base(new_url),
                proxy_secret=lumen_config.LUMEN_PROXY_SECRET, proxy_base_urls=candidates,
            )
        TELEGRAM_API_BASE_URL = new_url
        # Session replacement and closure also happen under the lock: otherwise, two concurrent failures
        # read the same old_session and leave the new one unclosed (audit 16.11.2026).
        if new_session is not None:
            old_session = APP.bot.session
            APP.bot.session = new_session
            # Do not close under live requests: defer and keep a reference.
            task = asyncio.create_task(_close_session_later(old_session))
            _deferred_session_closes.add(task)
            task.add_done_callback(_deferred_session_closes.discard)
    log.warning('[telegram] Switching to fallback proxy: %s -> %s',
                _safe_proxy_host(old_url), _safe_proxy_host(new_url))
    return new_idx != 0

def _valid_proxy_scopes(urls: list[str]) -> list[str]:
    """Keep only bases the auth middleware accepts.

    A single bad TikWM value (http, credentials, a query) made proxy_auth_middlewares raise
    while creating the shared session, so every feature that uses it failed, not just TikTok.
    An invalid entry is dropped: the request then goes out without the proxy secret."""
    valid: list[str] = []
    for base in urls:
        if not base or not lumen_proxy_url.scope_valid(base):
            if base:
                host = _safe_proxy_host(base) if "://" not in base else _proxy_host(base) or "?"
                log.warning(
                    "[transport] Ignoring invalid proxy base (host=%s): needs https, a host, "
                    "no credentials, query or fragment", host,
                )
            continue
        valid.append(base)
    return valid


async def _get_http_session() -> aiohttp.ClientSession:
    from lumen.app_context import APP
    import bot
    if APP.http_session is None or APP.http_session.closed:
        from lumen.tiktok import _PublicOnlyResolver
        APP.http_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=60),
            # limit 40 (24.07.2026): TikTok slideshows of up to 35 slides download concurrently via gather; with the old 16, some would wait in the queue. Other consumers use an order of magnitude fewer connections.
            connector=aiohttp.TCPConnector(
                family=socket.AF_INET, limit=40, ttl_dns_cache=300,
                # The resolver cuts non-public IPs on every resolution: this closes
                # DNS rebinding for all external requests made by this session.
                resolver=_PublicOnlyResolver(),
            ),
            middlewares=proxy_auth_middlewares(
                proxy_secret=lumen_config.LUMEN_PROXY_SECRET,
                proxy_base_urls=(
                    *_valid_proxy_scopes(_TELEGRAM_PROXY_CANDIDATES),
                    *_valid_proxy_scopes(bot._tikwm_proxy_candidates()),
                    *_valid_proxy_scopes(bot._cloudflare_proxy_candidates()),
                ),
            ),
        )
    return APP.http_session

async def _close_sessions() -> None:
    from lumen.app_context import APP
    await _lumen_close_telegram_session()
    if APP.http_session is not None and not APP.http_session.closed:
        await APP.http_session.close()
    if APP.bot is not None and hasattr(APP.bot, "session") and APP.bot.session:
        await APP.bot.session.close()

# safe wrappers around Telegram calls

# _handle_proxy_failure can reenter itself: owner notification uses _tg_call before trip(),
# so another failure of the same proxy calls the handler again in the same task.
# A context-local flag, rather than a global one, lets parallel tasks handle failures independently.
# The nested branch is disabled only within that task.
_proxy_failure_nested: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "proxy_failure_nested", default=False,
)
_proxy_trip_handling = False


async def _handle_proxy_failure(context: str) -> None:
    """Handles \"proxy returned non-JSON/is unavailable\" (previously duplicated in _tg_call and telegram_api_call). It only updates the breaker and logs; the caller decides whether to abort the attempt."""
    from lumen import chat_state as lumen_chat_state
    global _proxy_trip_handling
    if _proxy_failure_nested.get():
        # Nested failure from _notify_owner below: the counter still grows, but a second
        # call does not start the notification branch, or the chain would repeat.
        _tg_proxy_breaker.note_failure()
        return
    tripped = _tg_proxy_breaker.note_failure()
    if not tripped:
        log.warning(
            '[telegram] Proxy unavailable during %s (%d/%d in a row, circuit breaker not tripped yet).',
            context, _tg_proxy_breaker.consecutive_failures, _tg_proxy_breaker.trip_threshold,
        )
        return
    if _proxy_trip_handling:
        # Another task is already rotating/tripping the breaker; a second
        # rotation would step past the fallback and report a reset counter.
        return
    _proxy_trip_handling = True
    failures_at_trip = _tg_proxy_breaker.consecutive_failures
    try:
        # Totality (review 30.11.2026): an exception from here escaped directly from the except block
        # of _tg_call, that is, the caller lost the tri-state None/_TG_UNKNOWN, and trip() was not
        # executed and the dead address kept hammering all chats with the full timeout.
        try:
            lap_not_done = await _rotate_telegram_proxy()
        except asyncio.CancelledError:
            _tg_proxy_breaker.trip()
            raise
        except Exception as exc:
            # We do not write the text: it contains the proxy address; class name + pause below is enough.
            log.warning("[telegram] Ротация не удалась (%s) - пауза без смены адреса.", type(exc).__name__)
            lap_not_done = False
        if lap_not_done:
            # There is another candidate not yet tried in this run; switch to
            # it and reset the counter to give it a fair chance without an immediate
            # pause (see _rotate_telegram_proxy).
            _tg_proxy_breaker.consecutive_failures = 0
            log.warning(
                '[telegram] Proxy unavailable during %s %d time(s) in a row — switching to fallback address %s without a pause.',
                context, _tg_proxy_breaker.trip_threshold, _safe_proxy_host(TELEGRAM_API_BASE_URL),
            )
            return
        # Either there are no reserve proxies at all, or we have already cycled through all of them during
        # this pass — now it is a real pause. Notify BEFORE trip(), otherwise
        # its own is_down gate for _tg_call/telegram_api_call would block the notification itself.
        _nested_token = _proxy_failure_nested.set(True)
        try:
            await lumen_chat_state._notify_owner(
                f"⚠️ Telegram-прокси недоступен при {context} ({failures_at_trip} сбоев "
                f"подряд, резервные адреса тоже не помогли). Пауза {_tg_proxy_breaker.cooldown_sec:.0f}с. "
                f"Активный адрес: {_safe_proxy_host(TELEGRAM_API_BASE_URL)}"
            )
        except Exception as exc:
            # A notification must not crash transport handling (review 30.11.2026).
            log.warning("[telegram] Не удалось уведомить владельца (%s).", type(exc).__name__)
        finally:
            # trip() in finally: without the pause, the next request goes to the dead address again.
            _proxy_failure_nested.reset(_nested_token)
            _tg_proxy_breaker.trip()
        log.warning(
            '[telegram] Proxy unavailable during %s %d time(s) in a row (threshold %d) — pausing for %.0fs. Check availability of %s.',
            context, failures_at_trip, _tg_proxy_breaker.trip_threshold, _tg_proxy_breaker.cooldown_sec,
            _safe_proxy_host(TELEGRAM_API_BASE_URL),
        )
    finally:
        _proxy_trip_handling = False

# 4xx (except 429 flooding): a retry will not help, so do not retry such a call.
_TG_CLIENT_ERRORS = (
    TelegramBadRequest,
    TelegramUnauthorizedError,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramConflictError,
    TelegramEntityTooLarge,
    TelegramMigrateToChat,
)


def _tg_retry_after_sec(exc: Exception) -> float | None:
    # Direct aiogram TelegramRetryAfter attribute; fallback: textual
    # templates "retry after N"/"retry in N" (flooding without waiting extended the ban).
    val = _tg_quiet_attr(exc, "retry_after")
    try:
        if val is not None and float(val) > 0:
            return float(val)
    except (TypeError, ValueError):
        pass
    # str() on a partially constructed aiohttp exception throws from __str__ (Round 11):
    # matching retry_after must not crash the call.
    m = re.search(r"(?i)retry[_ ]after\D{0,8}(\d+)|retry in (\d+)", _tg_failure_text(exc))
    if m:
        with contextlib.suppress(TypeError, ValueError):
            return float(m.group(1) or m.group(2))
    return None


def _tg_quiet_attr(obj: BaseException | None, name: str) -> object | None:
    """Reading a field of a hostile exception. A property can throw anything,
    even CancelledError, and we deliberately swallow cancellation here: a raise from the except block
    _tg_call deprives the call of three states, and readers treat such
    CancelledError as «точно не доставлено» (there is no _lumen_tg_unknown mark on it) —
    refunding the slot and retrying accepted media. The real /stop arrives in an await
    inside _tg_call and is marked by its separate handler and
    _tg_proxy_failure_marked (round 15, transport panel; round 17, panel E proposed
    re-raise; the same technique in _tg_failure_text and lumen_errors._error_status)."""
    try:
        return getattr(obj, name, None)
    except BaseException:
        return None


def _tg_relay_original(exc: BaseException) -> BaseException | None:
    """Network root cause: aiogram keeps it in .original TelegramNetworkError, relay-middleware —
    in .original of its own RuntimeError (review 30.11.2026, round 9)."""
    original = _tg_quiet_attr(exc, "original")
    if isinstance(original, (aiohttp.ClientError, asyncio.TimeoutError, OSError)):
        return original
    return None


def _tg_failure_text(exc: BaseException) -> str:
    """Lowercase text of the wrapper AND the root cause: relay-middleware leaves in str(exc)
    only the class name, while disconnect words («reset», «aborted», «cannot connect to host») live in
    the .original message, so without concatenation a body disconnect after headers was treated as a normal
    retry (review 30.11.2026, round 10). The string is only suitable for matching and never
    goes to logs or Sentry: .original may contain a token from aiogram."""
    original = _tg_relay_original(exc)
    # Totality: in aiohttp exceptions, __str__ reads derived properties (_conn_key),
    # and a partially constructed object threw AttributeError from here directly from the except block
    # of _tg_call — the caller lost the tri-state (Round 10).
    with contextlib.suppress(BaseException):
        if original is None:
            return str(exc).lower()
        return f"{exc} {original}".lower()
    return type(exc).__name__.lower()


def _tg_log_text(exc: BaseException | None) -> str:
    """One-liner for logging: str() on a partially assembled aiohttp exception raises right from
    __str__, and the logger calls it already outside our except block. .original is not read here:
    it may contain a token from aiogram (round 10), so only the wrapper and only with redaction."""
    if exc is None:
        return "none"
    name = type(exc).__name__
    if isinstance(exc, ClientDecodeError):
        # The response body belongs to the node: it contains a token piece (pydantic truncates repr, so
        # the whole BOT_TOKEN replacement below does not trigger), the message text, and the group name
        # (Round 17, critic K3). For node diagnostics, the class name and aiogram service are enough.
        msg = _tg_quiet_attr(exc, "message")
        return f"{name}: {msg}"[:300] if isinstance(msg, str) else name
    if isinstance(
        exc,
        (
            aiohttp.ClientPayloadError,
            aiohttp.ContentTypeError,
            UnicodeDecodeError,
            asyncio.IncompleteReadError,
            HttpProcessingError,
        ),
    ):
        return name
    if isinstance(exc, TelegramNetworkError):
        try:
            original = _tg_quiet_attr(exc, "original")
            if _tg_is_post_response_garbage(exc) or isinstance(
                original,
                (
                    aiohttp.ClientPayloadError,
                    aiohttp.ContentTypeError,
                    UnicodeDecodeError,
                    asyncio.IncompleteReadError,
                    HttpProcessingError,
                ),
            ):
                status = lumen_errors._exc_struct_status(original) if original is not None else None
                return f"{name} HTTP {status}" if status else name
        except BaseException:
            return name
    if isinstance(exc, TelegramAPIError) and (
        not isinstance(exc, TelegramNetworkError) or isinstance(exc, TelegramEntityTooLarge)
    ):
        # aiogram puts the description from the response body into .message (check_response), and the node writes
        # whatever into it: a URL-encoded token piece, the group name, the message text
        # (Round 18, panels U/X1). The class name already encodes the status (400/403/429/5xx); it is enough to
        # identify the node. TelegramNetworkError remains with text: its message is assembled by aiohttp from
        # its own connection error, not from the node body; TelegramEntityTooLarge, despite
        # inheritance, comes from check_response with the node's description.
        return name
    # Round 25 (panel P1, critics): a structured HTTP status exists for classes whose str() is entirely
    # owned by the node or provider — aiohttp ClientResponseError (Reason + URL with bearer
    # file token), MunitoAPIError (provider response body), genai APIError (f'{code}
    # {status}. {details}'). For these, names + number are enough; text does not go to the log. Priority
    # of fields comes from lumen_errors._exc_struct_status: status_code before code, otherwise under aiohttp
    # 3.14.5 the deprecated alias is read and DeprecationWarning occurs in production.
    struct_status = lumen_errors._exc_struct_status(exc)
    if name == "APIError" and (type(exc).__module__ or "").startswith("google.genai"):
        # Round 23 (panel W-B, critics Y1/Y2): genai returns a string code instead of a status
        # when the status is falsy, so without a number only the class name remains.
        return f"{name} HTTP {struct_status}" if struct_status else name
    if struct_status is not None:
        return f"{name} HTTP {struct_status}"
    try:
        # Round 26 (critic C2): newlines inside the text turned one record into
        # multiple bot.log lines; we collapse it to one before truncation.
        detail = " ".join(str(exc).split())
    except BaseException:
        detail = ""
    # Round 25 (F7): for an exception without arguments, the colon hung at the end of the log line.
    text = f"{name}: {detail}" if detail else name
    if lumen_config.BOT_TOKEN:
        text = text.replace(lumen_config.BOT_TOKEN, "<TOKEN>")
    return text[:300]


def _tg_is_client_error(exc: Exception) -> bool:
    # aiogram types cover real 4xx; status parsed from text is a fallback
    # for untyped errors (after A8-04, it no longer has false positives).
    if isinstance(exc, _TG_CLIENT_ERRORS):
        return True
    if isinstance(exc, (TelegramAPIError, aiohttp.ClientError, ClientDecodeError)) or _tg_relay_original(exc):
        # Network layer — not a Telegram response: both on a corrupted chunk from the relay and on
        # aiohttp.ClientPayloadError, repr contains a single number ("…Error: 400" /
        # "…<TransferEncodingError: 400>"). Without excluding it, a truncated body was treated as
        # a client error: the slot was returned, duplicate media became likely,
        # the proxy counter was reset, and a node corrupting bodies was not switched
        # (review 30.11.2026, panel 4).
        # ClientDecodeError and the entire TelegramAPIError family — same here: aiogram prints the raw
        # node body both in «Content: {data}» and in «Telegram server says - {description}», while the class is already
        # chosen by HTTP status. A number like «error 403» was scraped from node bytes as text, and
        # an unparsed body or 5xx from a foreign node became definite None: slot return and
        # retry of accepted media plus note_success() on a broken relay (Round 16 critic 3, Round 17
        # panel A). Real 4xx are covered by types from _TG_CLIENT_ERRORS; text is not needed for them.
        return False
    # _tg_failure_text instead of str(exc): __str__ of a hostile class throws right here, and raise
    # from the except block of _tg_call deprives the call of its three states (Round 15, panel F).
    try:
        status = _error_status(exc, _tg_failure_text(exc))
    except BaseException:
        return False
    return status in (400, 401, 403, 404, 409, 413, 422)


def _tg_proxy_garbage(exc: BaseException) -> bool:
    """Proxy garbage is looked for both in the wrapper and in the root cause: a relay error has only
    the class name in the text, and «Cannot connect to host» remains in .original, so the node it
    failed to connect to did not get into the counter and was not rotated (review 30.11.2026, round 10)."""
    if _looks_like_proxy_garbage(exc):
        return True
    original = _tg_relay_original(exc)
    return original is not None and _looks_like_proxy_garbage(original)


def _tg_is_connect_timeout(exc: BaseException) -> bool:
    """aiogram keeps the aiohttp error in .original: ConnectionTimeoutError means the socket
    never opened, so the request could not reach Telegram and the outcome is definite."""
    original = _tg_relay_original(exc)
    if not isinstance(original, aiohttp.ClientError):
        return False
    # ServerTimeoutError (we waited for a response) remains unknown: the request could already have been processed.
    return type(original).__name__ == "ConnectionTimeoutError"


def _tg_is_body_write_aborted(original: BaseException) -> bool:
    """Body write aborted: Telegram could not parse the request, so delivery is excluded,
    not «неизвестна» (round 12, panel C)."""
    if isinstance(original, aiohttp.UploadAbortedError):
        # «The request body was not fully sent» (client_reqrep.py:443). It lives only in
        # response.upload_complete, which aiogram does not read, so below is the main path.
        return True
    if not isinstance(original, aiohttp.ClientConnectionError):
        return False
    # A real aiohttp abort is reassembled into ClientOSError(errno, "Can not write request body
    # for <url>") (client_reqrep.py:1603) or ClientConnectionError("Failed to send bytes into
    # the underlying connection ...") (:1612).
    text = _tg_failure_text(original).lower()
    return "can not write request body" in text or "failed to send bytes into the underlying connection" in text


def _tg_is_body_not_sent(exc: BaseException) -> bool:
    """The body did not fully go out or the socket did not open: retry and slot refund are allowed.
    Connection loss AFTER sending the body remains unknown (round 11)."""
    original = _tg_relay_original(exc) or exc
    return isinstance(original, aiohttp.ClientConnectorError) or _tg_is_body_write_aborted(original)


def _tg_is_response_parse_garbage(exc: BaseException) -> bool:
    """aiohttp reassembles a malformed status or header into ClientResponseError and puts
    the root cause (HttpProcessingError) in __cause__. This is a parsed response, not a connection
    loss: the request may already have been processed by Telegram, so a retry produces duplicate media.
    The sign is structural, not a status number: an honest relay 502 has no such cause and
    must remain retryable, otherwise failover breaks (round 15, panel F)."""
    return isinstance(exc, aiohttp.ClientResponseError) and isinstance(
        _tg_quiet_attr(exc, "__cause__"), HttpProcessingError
    )


def _tg_is_post_response_garbage(exc: Exception) -> bool:
    # The response may already have been accepted; retrying a mutation creates a duplicate.
    # Connection failures are excluded: the request was not sent, so they remain definite None.
    # Round 14 (transport panel): we check the root cause BEFORE substitution, otherwise the wrapper's text is lost
    # («Response payload is not completed» lives in it), while UnicodeDecodeError and IncompleteReadError are
    # ValueError and EOFError; they are not in the _tg_relay_original whitelist, and a failure on an already sent
    # request was read as «точно не доставлен» with a duplicate retry (review 30.11.2026).
    if isinstance(exc, ClientDecodeError):
        # Both forms prove the response arrived: «Failed to decode object» — the body was not parsed,
        # «Failed to deserialize object» — the body is valid JSON of a foreign shape (no ok, different fields).
        # Matching on the word «decode» did not see the second form, and the mutation went into a blind retry: two
        # POSTs for one message and the broken-node counter untouched (round 17, panel C and critics K1/K3).
        return True
    nested = _tg_quiet_attr(exc, "original")
    if isinstance(nested, (UnicodeDecodeError, asyncio.IncompleteReadError)):
        return True
    exc = _tg_relay_original(exc) or exc
    if isinstance(exc, asyncio.TimeoutError):
        return False
    if isinstance(exc, (UnicodeDecodeError, aiohttp.ContentTypeError, aiohttp.ClientPayloadError)):
        return True
    if _tg_is_response_parse_garbage(exc):
        # Non-HTTP from a node that accepted the POST: outcome unknown, slot is not returned.
        return True
    if isinstance(exc, aiohttp.ClientConnectorError):
        return False
    try:
        text = str(exc).lower()
    except BaseException:
        # Same hostile __str__ on the root-cause pair: matching must not throw.
        text = ""
    if "payload is not completed" in text:
        # Response body cut off after headers: the request may have happened, retry = duplicate media
        # (review 30.11.2026, panel 4).
        return True
    return _tg_proxy_garbage(exc) and "cannot connect to host" not in text


class _TgUnknownOutcome:
    # R4-03 (audit 26.11.2026): timeout/disconnect after sending the request — Telegram
    # could accept the mutation. None means "definitely not delivered": the caller
    # code returns the slot or retries sending, while an unknown outcome caused duplicates
    # media and free retries. False used to have the same outcome as None, so an
    # is-check matters wherever a retry has a real cost.
    __slots__ = ()

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "<tg:unknown-outcome>"


_TG_UNKNOWN = _TgUnknownOutcome()


def _tg_outcome_unknown(value: Any) -> bool:
    return value is _TG_UNKNOWN


# A request cannot finish in less than this; a retry below it would only produce a false
# "unknown outcome". The same 0.05 s floor is used by the TikTok send gate.
_TG_MIN_ATTEMPT_SEC = 0.05


def _tg_message_budget_remaining() -> float | None:
    """Remaining message budget for the current context, or None outside message handling.

    Read through sys.modules: importing lumen.streaming here would load the whole chat
    pipeline from startup code, and a context without it cannot have a deadline set."""
    streaming = sys.modules.get("lumen.streaming")
    if streaming is None:
        return None
    try:
        return streaming._msg_remaining_sec()
    except Exception:
        return None


def _tg_cancelled_unknown(exc: asyncio.CancelledError, *methods: Any) -> bool:
    """Whether cancellation interrupted a Telegram mutation whose delivery is unknown."""
    if not getattr(exc, "_lumen_tg_unknown", False):
        return False
    return not methods or getattr(exc, "_lumen_tg_method", None) in methods


async def _tg_proxy_failure_marked(method: Any, reason: str) -> None:
    """_handle_proxy_failure awaits network work: cancellation there must still carry the
    delivery marks, otherwise the caller refunds media that may already be in the chat
    (review 30.11.2026, panel 4)."""
    try:
        await _handle_proxy_failure(reason)
    except asyncio.CancelledError as exc:
        exc._lumen_tg_unknown = True
        exc._lumen_tg_method = method
        raise


async def _tg_call(
    method: Any, *args: Any, call_timeout: float | None = None, retries: int = 1,
    request_timeout: float | None = None, **kwargs: Any,
) -> Any:
    # Contract: the method result or None (breaker down, client error,
    # the request definitely failed) or _TG_UNKNOWN (it may have succeeded: timeout/disconnect after
    # send). _TG_UNKNOWN is falsy, but not None (R4-03, audit 26.11.2026).
    # request_timeout is the aiogram per-request HTTP budget: it defaults to the same
    # TELEGRAM_REQUEST_TIMEOUT as the session; pass it when the call needs a different
    # budget (e.g. a payload-derived TikTok upload budget).
    import bot
    now = bot.time.monotonic()
    flood_sleep_max = bot.TELEGRAM_FLOOD_SLEEP_MAX_SEC
    if _tg_proxy_breaker.is_down(now):
        # The breaker is already open: skip the call and preserve the silent None result.
        # Log at most once per cooldown; None here is not a successful response.
        _tg_proxy_breaker.log_still_down_if_due(now)
        return None
    last_exc = None
    unknown_outcome = False
    failure_counted = False
    flood_retry_used = False
    timeout_val = (
        call_timeout if call_timeout is not None else float(lumen_limits.TELEGRAM_REQUEST_TIMEOUT)
    )
    if request_timeout is not None:
        # aiogram turns this into ClientTimeout(total=...) for one request. Without it the
        # session's TELEGRAM_REQUEST_TIMEOUT total caps the call, including a media budget
        # that is derived from the payload size (audit 2026-12-12, N2).
        kwargs["request_timeout"] = max(1, math.ceil(request_timeout))
    total_attempts = retries + 1
    attempt = 0
    while attempt < total_attempts:
        attempt += 1
        try:
            result = await asyncio.wait_for(method(*args, **kwargs), timeout=timeout_val)
            _tg_proxy_breaker.note_success()
            return result
        except asyncio.CancelledError as exc:
            # Cancellation can arrive after Telegram accepted the mutation. Preserve the
            # cancellation for task control, but mark the delivery outcome for refund guards.
            exc._lumen_tg_unknown = True
            exc._lumen_tg_method = method
            raise
        except asyncio.TimeoutError as exc:
            # A timeout has an unknown outcome (the request may have arrived): resending
            # would produce a duplicate. Do not retry, as for client errors. But for breaker
            # this is a failure: otherwise a silent proxy would never trigger the fallback
            # (review 17.11.2026).
            # A full handler, not bare note_failure(): it returns the
            # trigger flag, which was lost here, so a silent proxy never
            # switched to the fallback address and never paused (review 30.11.2026).
            # Flags are set before await: cancellation inside the handler used to exit unmarked,
            # and the voiceover returned a slot for a frame that might already have gone to chat.
            last_exc = exc
            unknown_outcome = True
            await _tg_proxy_failure_marked(method, "вызове (таймаут после отправки)")
            failure_counted = True
            break
        except Exception as exc:
            last_exc = exc
            if _tg_quiet_attr(exc, "_lumen_tg_unknown") or _tg_quiet_attr(
                _tg_quiet_attr(exc, "original"), "_lumen_tg_unknown"
            ):
                # Flat relay errors outside the aiohttp hierarchy (redirect with redirects
                # disabled) have no .original and fell into definite None: three duplicate
                # media per message and not a single counted node failure (round 11, transport panel).
                unknown_outcome = True
                await _tg_proxy_failure_marked(method, "вызове (помеченный неизвестный исход)")
                failure_counted = True
                break
            if isinstance(exc, TelegramRetryAfter):
                # 429 proves the request was NOT accepted: Telegram rejected it before
                # processing. Only a caller that disabled retries (retries=0: TikTok sends,
                # profile reads/writes, the stop-control send) gets one extra bounded
                # wait+attempt; configured retries already wait on Retry-After below and keep
                # their own attempt count (audit 2026-12-12, F2/R7). Other error paths keep
                # the old tri-state.
                _tg_proxy_breaker.note_success()
                if retries == 0 and not flood_retry_used:
                    flood_retry_used = True
                    wait = _tg_retry_after_sec(exc)
                    delay = min(wait if wait is not None else 1.0, flood_sleep_max)
                    budget = _tg_message_budget_remaining()
                    if budget is not None:
                        if budget <= _TG_MIN_ATTEMPT_SEC:
                            # Too little time remains: another request would start after the
                            # deadline or be cancelled at once. A 429 is a definite non-delivery,
                            # so returning None here stays inside the tri-state contract.
                            break
                        delay = min(delay, budget)
                    await asyncio.sleep(delay)
                    budget_after = _tg_message_budget_remaining()
                    if budget is not None and budget_after is not None:
                        if budget_after <= _TG_MIN_ATTEMPT_SEC:
                            # Too little time for an upload: a request would only be cancelled
                            # and misreported as a possibly delivered file.
                            break
                        # A retry starts a fresh asyncio window. Clip it (and the HTTP budget)
                        # to what is left, or a stale full-size budget can outlive the message
                        # deadline by the whole remaining allowance on a slow link.
                        timeout_val = min(timeout_val, budget_after)
                        if request_timeout is not None:
                            kwargs["request_timeout"] = max(1, math.ceil(timeout_val))
                    total_attempts += 1
                    continue
            if _tg_is_client_error(exc):
                # Client error — valid JSON from Telegram, proxy is healthy:
                # without resetting the counter, a series of "garbage" proxy responses after one
                # such an error silenced every chat for the cooldown period (audit 16.11.2026).
                _tg_proxy_breaker.note_success()
                break
            if _tg_is_post_response_garbage(exc):
                # JSON/decoding failed after a response: the request may have completed.
                # Do not retry or return None; a consumer would refund the slot or send a duplicate.
                last_exc = exc
                unknown_outcome = True
                await _tg_proxy_failure_marked(method, "вызове (не-JSON ответ прокси)")
                failure_counted = True
                # break, not an early return: otherwise this unknown path would lack the shared line
                # «[telegram] call failed», and Space logs would have no error class by
                # which the node was identified at all (round 16). Cancellation (Stop) does not print the tail —
                # there the result is known: the call was aborted, nothing more is sent.
                break
            if (isinstance(exc, TelegramNetworkError) or _tg_relay_original(exc)) and "timeout" in _tg_failure_text(exc):
                if _tg_is_connect_timeout(exc):
                    # Socket did not open: the request did not go out, so delivery is not "возможна" but definitely
                    # absent. unknown forbade retry and return of quota for an unsent
                    # file (review 30.11.2026, panel 4).
                    await _tg_proxy_failure_marked(method, "вызове (таймаут соединения)")
                    failure_counted = True
                    break
                # The aiogram-session timeout has the same nature as above: it could reach Telegram.
                await _tg_proxy_failure_marked(method, "вызове (таймаут сессии aiogram)")
                unknown_outcome = True
                failure_counted = True
                break
            if (isinstance(exc, TelegramNetworkError) or _tg_relay_original(exc)) and _tg_is_body_write_aborted(
                _tg_relay_original(exc) or exc
            ):
                # Round 12 (panel C): body not finished — this is definite None (retry and slot
                # return allowed), but the node is really failing. Previously the branch simply retried without
                # a counted failure, and a relay that cuts every upload never
                # rotated; in the disconnect branch below it was marked as unknown.
                last_exc = exc
                await _tg_proxy_failure_marked(method, "вызове (тело запроса не отправлено)")
                failure_counted = True
                break
            if (isinstance(exc, TelegramNetworkError) or _tg_relay_original(exc)) and any(
                k in _tg_failure_text(exc) for k in ("reset", "aborted", "eof", "disconnected")
            ) and not _tg_is_body_not_sent(exc):
                # Disconnect AFTER sending (unlike "cannot connect", where the request
                # did not get through): retrying the mutation would create a duplicate (R4-03, audit 26.11.2026).
                last_exc = exc
                unknown_outcome = True
                await _tg_proxy_failure_marked(method, "вызове (разрыв после отправки)")
                failure_counted = True
                break
            if isinstance(_tg_relay_original(exc), OSError) and not _tg_is_body_not_sent(exc):
                # Round 14 (transport panel): strerror on OSError is localized (Windows development),
                # the network failure matched no text marker and went into a blind retry
                # with a zero relay counter — a node that cuts uploads never rotated
                # (review 30.11.2026). The body is not proven unsent → outcome unknown.
                # OSError only: a relay HTTP response (ClientResponseError) is not a connection break,
                # such a request is retried on the next host, and unknown would break failover.
                last_exc = exc
                unknown_outcome = True
                await _tg_proxy_failure_marked(method, "вызове (сетевой сбой без текстовых признаков)")
                failure_counted = True
                break
            if attempt <= retries:
                # Wait retry_after for flood control; use a short backoff for everything else.
                # Cap the sleep: a long retry_after would otherwise hold the chat lock
                # beyond the route budget (audit 10.2026). Retrying after the cap is still allowed.
                wait = _tg_retry_after_sec(exc) or 0.5 * attempt
                await asyncio.sleep(min(wait, flood_sleep_max))
            else:
                break
    if (
        last_exc is not None
        and not unknown_outcome
        and isinstance(last_exc, _TG_CLIENT_ERRORS)
        and "message is not modified" in _tg_failure_text(last_exc)
    ):
        # "message is not modified" is a valid API response (a semantic no-op), not a
        #     failure: count it as success, or repeated edit_text calls would inflate the counter.
        # unknown_outcome is stronger than this hint: the response body belongs to the node, and aiohttp embeds
        # its bytes in ClientPayloadError, so the phrase can appear in an outcome known to be unknown.
        # Downgrading unknown to None would mean returning the slot and re-sending accepted
        # media, and note_success would zero the broken-node counter (round 16, critic 1).
        # Round 18 (panel U): the real «message is not modified» comes as a 400, so the phrase
        # is read only on client errors from _TG_CLIENT_ERRORS: on 5xx the body is also the node's, and its
        # bytes must not zero the broken-relay counter and mute the warning line about the failure.
        # For a pure 5xx the outcome was None even before the gate: the round 18 measure is the counter and log (round 19, critic U2).
        _tg_proxy_breaker.note_success()
        return None
    if last_exc is not None and not failure_counted and _tg_proxy_garbage(last_exc):
        # The disconnect branch already counted the failure: the second count per call tripped at a threshold half
        # as early and doubled the counter in /stats (review 30.11.2026, panel 4).
        # A non-JSON response from the proxy is an isolated node hiccup, not a reason to
        # silence all chats: count it as ONE failure in a series (precedent: a one-off glitch
        # looked like "the bot is not responding").
        await _handle_proxy_failure("вызове (не-JSON ответ прокси)")
        return None
    # Round 11: %s is substituted inside logging.getMessage(), that is, outside the except block:
    # a hostile __str__ crashed the whole call instead of returning the tri-state, and in prod simply lost the line.
    log.warning("[telegram] call failed: %s", _tg_log_text(last_exc))
    return _TG_UNKNOWN if unknown_outcome else None

async def telegram_api_call(method: str, payload: dict, *, request_timeout: float | None = None) -> Any:
    import bot
    if _tg_proxy_breaker.is_down(bot.time.monotonic()):
        raise RuntimeError(f"Telegram API {method}: proxy is currently marked unavailable (see previous [telegram] warnings), skipping the network call.")
    url = f"{TELEGRAM_API_BASE_URL}/bot{lumen_config.BOT_TOKEN}/{method}"
    session = await _get_telegram_session()
    pruned = bot._json_prune_defaults(payload)
    timeout = aiohttp.ClientTimeout(total=request_timeout or lumen_limits.TELEGRAM_REQUEST_TIMEOUT)
    try:
        async with session.post(url, json=pruned, timeout=timeout) as resp:
            data = await resp.json(content_type=None)
            http_status = resp.status
    except Exception as exc:
        try:
            exc_str = str(exc) or repr(exc) or type(exc).__name__
        except BaseException:
            # Same hostile __str__/__repr__: token redaction and the RuntimeError wrapper
            # matter more than the text (round 11).
            exc_str = type(exc).__name__
        if lumen_config.BOT_TOKEN:
            exc_str = exc_str.replace(lumen_config.BOT_TOKEN, "<TOKEN>")
        if _tg_proxy_garbage(exc):
            # See _handle_proxy_failure: the breaker opens on the configured consecutive-failure
            # count (_TelegramProxyCircuitBreaker), not on the first failure.
            await _handle_proxy_failure(f"вызове {method}")
        # Preserve the chain with from exc: Sentry must see the root cause, not just the wrapper.
        raise RuntimeError(f"Network error in telegram_api_call for {method}: {exc_str}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("ok"), bool):
        # A relay/worker answer without Telegram's boolean ok is a malformed node
        # response, not a genuine API rejection: it must reach the breaker and log
        # with the same sanitized shape as the ok:true-without-result branch.
        await _handle_proxy_failure(f"ответе {method}")
        _malformed = RuntimeError(
            f"Telegram API {method} returned a malformed response: HTTP {http_status} "
            "(описание узла скрыто: может содержать текст чужого сообщения/осколок токена)"
        )
        if isinstance(http_status, int) and 100 <= http_status <= 599:
            _malformed._lumen_http_status = http_status
        raise _malformed
    if not data["ok"]:
        # The proxy completed the round trip and returned valid JSON. Telegram's "ok: false"
        # is an API-level rejection, not a proxy-link failure, so count the breaker as success.
        _tg_proxy_breaker.note_success()
        # Round 19 (panel X1): description is arbitrary node text (text of someone else's message,
        # a group name, a URL-encoded token fragment), and call sites print str(exc)
        # in a warning. The text retains only method, HTTP status, and numeric error_code:
        # 400/403/429 are distinguishable for startup debugging, node text goes neither into the file nor to stdout.
        code = data.get("error_code") if isinstance(data, dict) else None
        # bool is a subclass of int: True as error_code is invalid and will not reach the log.
        code_text = str(code) if isinstance(code, int) and not isinstance(code, bool) else "?"
        _api_error = RuntimeError(
            f"Telegram API {method} failed: HTTP {http_status}, error_code={code_text} "
            "(описание узла скрыто: может содержать текст чужого сообщения/осколок токена)"
        )
        # Round 23 (panel W-B L3, critic Y2): the numbers live only in this text; there are no attributes,
        # so a startup-log reader lost the 400/403/409/429 distinction. Status and error_code
        # travel structurally (invariant 0ab445e: the number is taken from the response, not from the body).
        if isinstance(http_status, int) and 100 <= http_status <= 599:
            _api_error._lumen_http_status = http_status
        if isinstance(code, int) and not isinstance(code, bool):
            _api_error._lumen_tg_error_code = code
        # The flood-wait length is a number from the response body: without it a 429 in
        # the log does not say how long the pause is (lumen/errors.py prints it).
        params = data.get("parameters")
        retry_after = params.get("retry_after") if isinstance(params, dict) else None
        if (isinstance(retry_after, int) and not isinstance(retry_after, bool)
                and 0 <= retry_after <= 86400):
            _api_error.retry_after = retry_after
        raise _api_error
    if data.get("result") is None:
        # ok:true without a result (absent or null) is a truncated or rewritten node
        # answer, not a success: the broken node must reach the breaker (audit 16.12.2026),
        # and callers get the same sanitized RuntimeError as for any other relay
        # failure instead of a silent None that reads like a delivered call.
        await _handle_proxy_failure(f"ответе {method}")
        _malformed = RuntimeError(
            f"Telegram API {method} returned a malformed success body: HTTP {http_status} "
            "(описание узла скрыто: может содержать текст чужого сообщения/осколок токена)"
        )
        if isinstance(http_status, int) and 100 <= http_status <= 599:
            _malformed._lumen_http_status = http_status
        raise _malformed
    _tg_proxy_breaker.note_success()
    return data["result"]

# Telegram proxy chain (B2.2a from bot.py): env-derived base URLs, rotation state,
# breaker instance and the media-relay watchdog. Tests patch these names on this module.
def _safe_proxy_host(url: str) -> str:
    """Host only: a proxy URL may carry user:pass@ or a query token in env.

    The authority ends at the first /, ? or #, so an @ inside a path/query
    cannot be mistaken for userinfo and credentials never reach the log."""
    text = url.split("://", 1)[-1] if "://" in url else url
    authority = re.split(r"[/?#]", text, maxsplit=1)[0]
    return authority.rsplit("@", 1)[-1] or "<empty>"


def _normalize_telegram_base_url(url: str) -> str:
    """Normalize the Telegram API/proxy origin with the shared proxy policy.

    A bare host gets https:// with a host-only warning; remote plaintext http is upgraded
    to https because the shared proxy secret rides on this origin. Loopback http stays
    available for local relays and tests. Invalid values fall back to the direct API."""
    raw = (url or "").strip()
    if not raw:
        return "https://api.telegram.org"
    if "://" not in raw:
        log.warning('[setup] Telegram proxy URL given without a scheme (host=%s) - adding https:// automatically.',
                    _safe_proxy_host(raw))
    elif raw.lower().startswith("http://"):
        try:
            host = (urlsplit(raw.strip()).hostname or "").lower()
        except ValueError:
            host = ""
        if host not in ("127.0.0.1", "localhost", "::1"):
            log.warning('[setup] Telegram proxy URL uses plaintext http (host=%s) - switching to https://: '
                        'the proxy secret must not travel unencrypted.', _safe_proxy_host(raw))
    normalized = lumen_proxy_url.normalize_proxy_url(
        raw, default="https://api.telegram.org", allow_loopback_http=True,
    )
    if normalized == "https://api.telegram.org" and raw.rstrip("/") != "https://api.telegram.org":
        log.warning('[setup] Ignoring invalid Telegram proxy URL (host=%s): needs https, a host, '
                    'no credentials, query or fragment.', _safe_proxy_host(raw))
    return normalized

TELEGRAM_API_BASE_URL = _normalize_telegram_base_url(os.getenv("TELEGRAM_API_BASE_URL", "https://api.telegram.org"))
log.info("[setup] Using Telegram API Base URL: %s", _safe_proxy_host(TELEGRAM_API_BASE_URL))

# Rotate a list of fallback proxies instead of relying on a single point of failure (audit, August 2026).
_TELEGRAM_PROXY_FALLBACKS = [
    _normalize_telegram_base_url(u) for u in os.getenv("TELEGRAM_API_BASE_URL_FALLBACKS", "").split(",") if u.strip()
]
_TELEGRAM_PROXY_CANDIDATES: list[str] = [TELEGRAM_API_BASE_URL] + [u for u in _TELEGRAM_PROXY_FALLBACKS if u != TELEGRAM_API_BASE_URL]
# Rotation reads and replaces TELEGRAM_API_BASE_URL and the session under the lock, or two
# concurrent failures can read the same old address and skip a candidate (AUD-E-004).
_proxy_rotation_lock = asyncio.Lock()
# Relays with a hard body limit (Vercel Hobby: 4.5 MB) are unsuitable for sending
# media. The host list is set in env; the aiogram session head is selected only
# from “large” relays, otherwise video/audio are guaranteed to fail (prod 17.11.2026).
_SMALL_BODY_PROXY_HOSTS = {
    h.strip().lower() for h in os.getenv("TELEGRAM_API_SMALL_BODY_HOSTS", "").split(",") if h.strip()
}


def _proxy_host(base_url: str) -> str:
    try:
        return (urlsplit(base_url).hostname or "").lower()
    except ValueError:
        return ""


def _pick_media_candidate(
    candidates: list[str], healthy: dict[str, bool], small_hosts: set[str] | None = None,
) -> str | None:
    """The first healthy base not marked "small"; if none exists — the first
    healthy one. Pure function: tests verify the selection without network access."""
    small = _SMALL_BODY_PROXY_HOSTS if small_hosts is None else small_hosts
    for base in candidates:
        if healthy.get(base) and _proxy_host(base) not in small:
            return base
    for base in candidates:
        if healthy.get(base):
            return base
    return None


async def _probe_telegram_base(base_url: str, timeout_sec: float = 5.0) -> bool:
    """getMe through the relay: 200=alive, anything else=not. The secret is in the header,
    the token is not logged (it is in the URL, so logs contain only the host)."""
    if not base_url or base_url == "https://api.telegram.org":
        return True
    url = f"{base_url}/bot{lumen_config.BOT_TOKEN}/getMe"
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout_sec),
        ) as probe:
            # Round 29 (panel P3 + critics): by default aiohttp follows a 302 and
            # repeats custom headers to a different host - that is, gives out
            # LUMEN_PROXY_SECRET to wherever the relay was redirected. For production,
            # a redirect of an authenticated relay = node unavailable
            # (lumen/telegram_transport.py), so no-redirect here too.
            async with probe.get(url, headers={PROXY_AUTH_HEADER: lumen_config.LUMEN_PROXY_SECRET},
                                 allow_redirects=False) as resp:
                return resp.status == 200
    except Exception:
        return False


async def _choose_telegram_media_base() -> str | None:
    """Checks relays in parallel and returns the head for the aiogram session."""
    candidates = list(_TELEGRAM_PROXY_CANDIDATES)
    checks = await asyncio.gather(*(_probe_telegram_base(u) for u in candidates))
    healthy = dict(zip(candidates, checks))
    for base, ok in healthy.items():
        log.info("[telegram] Relay probe %s: %s", _proxy_host(base) or _safe_proxy_host(base), "ok" if ok else "down")
    return _pick_media_candidate(candidates, healthy)


_media_base_url = TELEGRAM_API_BASE_URL
_media_probe_failures = 0
_media_relay_outage_reported = False


async def _telegram_media_relay_watchdog() -> None:
    """Once a minute, checks the current media database and switches the aiogram session to a healthy "large" relay. Direct api.telegram.org is not touched."""
    while True:
        await asyncio.sleep(60)
        try:
            await _media_relay_tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # One failed probe must not end the watchdog: the loop is the only
            # thing that switches the media relay away from a dead node, and it
            # died without a log record before (audit 24.12.2026).
            log.warning(
                "[telegram] Media relay watchdog tick failed (%s): %s",
                type(exc).__name__, exc,
            )


async def _media_relay_tick() -> None:
    """One watchdog tick: probe the current media relay and switch if it is sick."""
    from lumen.app_context import APP
    global _media_base_url, _media_probe_failures, _media_relay_outage_reported
    if _media_base_url in ("", "https://api.telegram.org"):
        return
    if await _probe_telegram_base(_media_base_url):
        _media_probe_failures = 0
        _media_relay_outage_reported = False
        return
    _media_probe_failures += 1
    if _media_probe_failures < 2:
        return
    chosen = await _choose_telegram_media_base()
    _media_probe_failures = 0
    if chosen:
        _media_relay_outage_reported = False
    if chosen and chosen != _media_base_url:
        _media_base_url = chosen
        if APP.bot is not None and getattr(APP.bot, "session", None) is not None:
            with contextlib.suppress(Exception):
                APP.bot.session.api = TelegramAPIServer.from_base(chosen)
        log.warning("[telegram] Media relay switched to %s", _proxy_host(chosen) or "direct")
    elif not chosen:
        if _media_relay_outage_reported:
            log.warning("[telegram] No healthy media relay found; keeping %s", _proxy_host(_media_base_url))
        else:
            log.error("[telegram] No healthy media relay found; keeping %s", _proxy_host(_media_base_url))
            _media_relay_outage_reported = True


TELEGRAM_PROXY_COOLDOWN_SEC = lumen_limits._env_number("TELEGRAM_PROXY_COOLDOWN_SEC", 20, min_value=0)
TELEGRAM_PROXY_TRIP_THRESHOLD = lumen_limits._env_number("TELEGRAM_PROXY_TRIP_THRESHOLD", 3, cast=int, min_value=1)
_tg_proxy_breaker = _TelegramProxyCircuitBreaker(cooldown_sec=TELEGRAM_PROXY_COOLDOWN_SEC, trip_threshold=TELEGRAM_PROXY_TRIP_THRESHOLD)
