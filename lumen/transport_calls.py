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
        proxy_secret=lumen_config.LUMEN_PROXY_SECRET, proxy_base_urls=_TELEGRAM_PROXY_CANDIDATES,
    )

async def _rotate_telegram_proxy() -> bool:
    """The next candidate in _TELEGRAM_PROXY_CANDIDATES, in rotation. True means the cycle
    has not closed, so we can try immediately without pausing; False means there are
    no candidates or all have been tried, and the caller pauses for the breaker. The
    aiogram session is recreated (the server is baked into it); the aiohttp session
    is not (the URL is assembled on the fly)."""
    from lumen.app_context import APP
    global _telegram_proxy_idx, TELEGRAM_API_BASE_URL
    async with _proxy_rotation_lock:
        if len(_TELEGRAM_PROXY_CANDIDATES) < 2:
            return False
        new_idx = (_telegram_proxy_idx + 1) % len(_TELEGRAM_PROXY_CANDIDATES)
        new_url = _TELEGRAM_PROXY_CANDIDATES[new_idx]
        old_url = TELEGRAM_API_BASE_URL
        # Сеанс собирается ДО правки глобалов (review 30.11.2026, три критика): прошлый порядок
        # оставлял TELEGRAM_API_BASE_URL уже переведённым на адрес, который ни один сеанс не
        # использует, - ротация применялась наполовину и счётчик индекса уезжал вперёд.
        new_session = None
        if APP.bot is not None:
            new_session = IPv4AiohttpSession(
                api=TelegramAPIServer.from_base(new_url),
                proxy_secret=lumen_config.LUMEN_PROXY_SECRET, proxy_base_urls=_TELEGRAM_PROXY_CANDIDATES,
            )
        _telegram_proxy_idx = new_idx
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
        if not base:
            continue
        try:
            parsed = urlsplit(base)
            parsed.port
        except ValueError:
            continue
        if (
            parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
        ):
            log.warning(
                "[transport] Ignoring invalid proxy base (host=%s): needs https, a host, "
                "no credentials, query or fragment", parsed.hostname or "?",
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
                    *_TELEGRAM_PROXY_CANDIDATES,
                    *_valid_proxy_scopes(bot._tikwm_proxy_candidates()),
                    *bot._cloudflare_proxy_candidates(),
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


async def _handle_proxy_failure(context: str) -> None:
    """Handles \"proxy returned non-JSON/is unavailable\" (previously duplicated in _tg_call and telegram_api_call). It only updates the breaker and logs; the caller decides whether to abort the attempt."""
    from lumen import chat_state as lumen_chat_state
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
    # Тотальность (review 30.11.2026): исключение отсюда вылетало прямо из except-блока
    # _tg_call, то есть вызывающий код терял три-стейт None/_TG_UNKNOWN, а trip() не
    # выполнялся и мёртвый адрес продолжал долбить все чаты с полным таймаутом.
    try:
        lap_not_done = await _rotate_telegram_proxy()
    except asyncio.CancelledError:
        _tg_proxy_breaker.trip()
        raise
    except Exception as exc:
        # Текст не пишем: он содержит адрес прокси; имя класса + пауза ниже - достататочно.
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
            f"⚠️ Telegram-прокси недоступен при {context} ({_tg_proxy_breaker.consecutive_failures} сбоев "
            f"подряд, резервные адреса тоже не помогли). Пауза {_tg_proxy_breaker.cooldown_sec:.0f}с. "
            f"Активный адрес: {_safe_proxy_host(TELEGRAM_API_BASE_URL)}"
        )
    except Exception as exc:
        # Уведомление не имеет права ронять обработку транспорта (review 30.11.2026).
        log.warning("[telegram] Не удалось уведомить владельца (%s).", type(exc).__name__)
    finally:
        # trip() в finally: без паузы следующий запрос снова уходит на мёртвый адрес.
        _proxy_failure_nested.reset(_nested_token)
        _tg_proxy_breaker.trip()
    log.warning(
        '[telegram] Proxy unavailable during %s %d time(s) in a row (threshold %d) — pausing for %.0fs. Check availability of %s.',
        context, _tg_proxy_breaker.consecutive_failures, _tg_proxy_breaker.trip_threshold, _tg_proxy_breaker.cooldown_sec,
        _safe_proxy_host(TELEGRAM_API_BASE_URL),
    )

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
    # str() у частично собранного aiohttp-исключения бросает из __str__ (круг 11):
    # матчинг retry_after не имеет права валить вызов.
    m = re.search(r"(?i)retry[_ ]after\D{0,8}(\d+)|retry in (\d+)", _tg_failure_text(exc))
    if m:
        with contextlib.suppress(TypeError, ValueError):
            return float(m.group(1) or m.group(2))
    return None


def _tg_quiet_attr(obj: BaseException | None, name: str) -> object | None:
    """Чтение поля враждебного исключения. Свойство может бросить что угодно,
    вплоть до CancelledError, и отмену здесь глотаем осознанно: raise из except-блока
    _tg_call лишает вызов трёх состояний, и читатели трактуют такой
    CancelledError как «точно не доставлено» (метки _lumen_tg_unknown на нём нет) —
    возврат слота и повтор принятого медиа. Настоящий /stop приходит в await
    внутри _tg_call и помечается его отдельным обработчиком и
    _tg_proxy_failure_marked (круг 15, панель transport; круг 17, панель E предлагала
    re-raise; тот же приём в _tg_failure_text и lumen_errors._error_status)."""
    try:
        return getattr(obj, name, None)
    except BaseException:
        return None


def _tg_relay_original(exc: BaseException) -> BaseException | None:
    """Сетевая первопричина: aiogram держит её в .original TelegramNetworkError, relay-middleware —
    в .original собственного RuntimeError (review 30.11.2026, круг 9)."""
    original = _tg_quiet_attr(exc, "original")
    if isinstance(original, (aiohttp.ClientError, asyncio.TimeoutError, OSError)):
        return original
    return None


def _tg_failure_text(exc: BaseException) -> str:
    """Нижний регистр текста wrapper'а И первопричины: relay-middleware оставляет в str(exc)
    только имя класса, а слова обрыва («reset», «aborted», «cannot connect to host») живут в
    сообщении .original, поэтому без склейки обрыв тела после заголовков считался обычным
    повтором (review 30.11.2026, круг 10). Строка годится только для матчинга и никогда не
    уходит в логи или Sentry: в .original aiogram может держать токен."""
    original = _tg_relay_original(exc)
    # Тотальность: у aiohttp-исключений __str__ читает производные свойства (_conn_key),
    # и частично построенный объект бросал отсюда AttributeError прямо из except-блока
    # _tg_call — вызывающий код терял три-стейт (круг 10).
    with contextlib.suppress(BaseException):
        if original is None:
            return str(exc).lower()
        return f"{exc} {original}".lower()
    return type(exc).__name__.lower()


def _tg_log_text(exc: BaseException | None) -> str:
    """Однострочник для лога: str() у частично собранного aiohttp-исключения бросает прямо из
    __str__, а логгер вызывает его уже вне нашего except-блока. .original здесь не читается:
    в нём aiogram может держать токен (круг 10), поэтому только wrapper и только с redaction."""
    if exc is None:
        return "none"
    name = type(exc).__name__
    if isinstance(exc, ClientDecodeError):
        # Тело ответа принадлежит узлу: в нём и кусок токена (pydantic обрезает repr, поэтому
        # замена целого BOT_TOKEN ниже не срабатывает), и текст сообщения, и название группы
        # (круг 17, критик K3). Для диагностики узла достаточно имени класса и службы aiogram.
        msg = _tg_quiet_attr(exc, "message")
        return f"{name}: {msg}"[:300] if isinstance(msg, str) else name
    if isinstance(exc, TelegramAPIError) and (
        not isinstance(exc, TelegramNetworkError) or isinstance(exc, TelegramEntityTooLarge)
    ):
        # description из тела ответа aiogram кладёт в .message (check_response), и узел пишет в
        # него что угодно: URL-кодированный кусок токена, название группы, текст сообщения
        # (круг 18, панели U/X1). Имя класса уже кодирует статус (400/403/429/5xx), его хватает для
        # опознания узла. TelegramNetworkError остаётся с текстом: его message собирает aiohttp из
        # собственной ошибки соединения, а не из тела узла; TelegramEntityTooLarge, вопреки
        # наследованию, приходит из check_response с description узла.
        return name
    # Круг 25 (панель P1, критики): структурный HTTP-статус есть у классов, чей str() целиком
    # принадлежит узлу или провайдеру — aiohttp ClientResponseError (Reason + URL с bearer-
    # токеном файла), MunitoAPIError (тело ответа провайдера), genai APIError (f'{code}
    # {status}. {details}'). Для таких имена + число достаточно, текст в лог не идёт. Приоритет
    # полей берётся из lumen_errors._exc_struct_status: status_code раньше code, иначе под aiohttp
    # 3.14.5 читается deprecated alias и в проде встаёт DeprecationWarning.
    struct_status = lumen_errors._exc_struct_status(exc)
    if name == "APIError" and (type(exc).__module__ or "").startswith("google.genai"):
        # Круг 23 (панель W-B, критики Y1/Y2): строковый code genai отдаёт вместо статуса,
        # когда статус falsy, поэтому без числа остаётся только имя класса.
        return f"{name} HTTP {struct_status}" if struct_status else name
    if struct_status is not None:
        return f"{name} HTTP {struct_status}"
    try:
        # Круг 26 (критик C2): переводы строк внутри текста превращали одну запись в
        # несколько строк bot.log; сворачиваем в одну до усечения.
        detail = " ".join(str(exc).split())
    except BaseException:
        detail = ""
    # Круг 25 (F7): у исключения без аргументов двоеточие повисало в конце строки лога.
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
        # Сетевой слой — не ответ Telegram: и у битого чанка от relay, и у
        # aiohttp.ClientPayloadError в repr лежит одно число ("…Error: 400" /
        # "…<TransferEncodingError: 400>"). Без исключения оборванное тело считалось
        # клиентской ошибкой: слот возвращался, дубль медиа становился вероятным,
        # счётчик прокси сбрасывался, и узел, портящий тела, не переключался
        # (review 30.11.2026, панель 4).
        # ClientDecodeError и всё семейство TelegramAPIError — сюда же: aiogram печатает сырое
        # тело узла и в «Content: {data}», и в «Telegram server says - {description}», а класс уже
        # выбран по HTTP-статусу. Номер вида «error 403» из байтов узла скрейпился текстом, и
        # неразобранное тело или 5xx чужеродного узла становились definite None: возврат слота и
        # повтор принятого медиа плюс note_success() на битом релее (круг 16 критик 3, круг 17
        # панель A). Настоящие 4xx покрыты типами из _TG_CLIENT_ERRORS, текст для них не нужен.
        return False
    # _tg_failure_text вместо str(exc): __str__ враждебного класса бросает уже здесь, а raise
    # из except-блока _tg_call лишает вызов трёх состояний (круг 15, панель F).
    try:
        status = _error_status(exc, _tg_failure_text(exc))
    except BaseException:
        return False
    return status in (400, 401, 403, 404, 409, 413, 422)


def _tg_proxy_garbage(exc: BaseException) -> bool:
    """Мусор прокси ищется и в wrapper'е, и в первопричине: у relay-ошибки в тексте только
    имя класса, а «Cannot connect to host» остаётся в .original, поэтому узел, к которому не
    удалось подключиться, не попадал в счётчик и не ротировался (review 30.11.2026, круг 10)."""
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
    # ServerTimeoutError (ждали ответ) остаётся unknown: запрос уже мог быть обработан.
    return type(original).__name__ == "ConnectionTimeoutError"


def _tg_is_body_write_aborted(original: BaseException) -> bool:
    """Запись тела оборвана: Telegram не мог разобрать запрос, значит доставка исключена,
    а не «неизвестна» (круг 12, панель C)."""
    if isinstance(original, aiohttp.UploadAbortedError):
        # «The request body was not fully sent» (client_reqrep.py:443). Живёт он только в
        # response.upload_complete, который aiogram не читает, поэтому ниже — основной путь.
        return True
    if not isinstance(original, aiohttp.ClientConnectionError):
        return False
    # Настоящий аборт aiohttp пересобирает в ClientOSError(errno, "Can not write request body
    # for <url>") (client_reqrep.py:1603) или ClientConnectionError("Failed to send bytes into
    # the underlying connection ...") (:1612).
    text = _tg_failure_text(original).lower()
    return "can not write request body" in text or "failed to send bytes into the underlying connection" in text


def _tg_is_body_not_sent(exc: BaseException) -> bool:
    """Тело не ушло целиком либо сокет не открылся: повтор и возврат слота разрешены.
    Разрыв соединения ПОСЛЕ отправки тела остаётся unknown (круг 11)."""
    original = _tg_relay_original(exc) or exc
    return isinstance(original, aiohttp.ClientConnectorError) or _tg_is_body_write_aborted(original)


def _tg_is_response_parse_garbage(exc: BaseException) -> bool:
    """aiohttp пересобирает битый статус или заголовок в ClientResponseError и кладёт
    первопричину (HttpProcessingError) в __cause__. Это разобранный ответ, а не разрыв
    соединения: запрос уже мог быть обработан Telegram, значит повтор даёт дубль медиа.
    Признак структурный, а не номер статуса: честный 502 релея не имеет такой причины и
    обязан остаться повторимым, иначе ломается failover (круг 15, панель F)."""
    return isinstance(exc, aiohttp.ClientResponseError) and isinstance(
        _tg_quiet_attr(exc, "__cause__"), HttpProcessingError
    )


def _tg_is_post_response_garbage(exc: Exception) -> bool:
    # The response may already have been accepted; retrying a mutation creates a duplicate.
    # Connection failures are excluded: the request was not sent, so they remain definite None.
    # Круг 14 (панель transport): первопричину проверяем ДО подмены, иначе теряется текст wrapper'а
    # («Response payload is not completed» живёт в нём), а UnicodeDecodeError и IncompleteReadError —
    # ValueError и EOFError, в whitelist _tg_relay_original они не входят и сбой на уже отправленный
    # запрос читался как «точно не доставлен» с ретраем-дублем (review 30.11.2026).
    if isinstance(exc, ClientDecodeError):
        # Обе формы доказывают, что ответ пришёл: «Failed to decode object» — тело не разобрано,
        # «Failed to deserialize object» — тело валидный JSON чужой формы (нет ok, другие поля).
        # Матчинг по слову «decode» вторую форму не видел, и мутация уходила в слепой повтор: два
        # POST на одно сообщение и счётчик битого узла не тронут (круг 17, панель C и критики K1/K3).
        return True
    nested = _tg_quiet_attr(exc, "original")
    if isinstance(nested, (UnicodeDecodeError, asyncio.IncompleteReadError)):
        return True
    exc = _tg_relay_original(exc) or exc
    if isinstance(exc, (UnicodeDecodeError, aiohttp.ContentTypeError, aiohttp.ClientPayloadError)):
        return True
    if _tg_is_response_parse_garbage(exc):
        # Не-HTTP от узла, принявшего POST: исход неизвестен, слот не возвращается.
        return True
    if isinstance(exc, aiohttp.ClientConnectorError):
        return False
    try:
        text = str(exc).lower()
    except BaseException:
        # Тот же hostile __str__ у двойки первопричины: матчинг не имеет права бросать.
        text = ""
    if "payload is not completed" in text:
        # Обрыв тела ответа после заголовков: запрос мог состояться, повтор = дубль медиа
        # (review 30.11.2026, панель 4).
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
    (review 30.11.2026, панель 4)."""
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
    # request_timeout is the aiogram per-request HTTP budget: pass it when the call must
    # outlive the session's fixed total (see IPv4AiohttpSession.timeout).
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
    timeout_val = call_timeout if call_timeout is not None else 35.0
    if request_timeout is not None:
        # aiogram turns this into ClientTimeout(total=...) for one request. Without it the
        # session's fixed total (30 s) silently caps every call, including the media budget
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
            # Полноценный обработчик, а не голый note_failure(): он возвращает флаг
            # срабатывания, который здесь терялся, поэтому молчаливый прокси никогда
            # не переходил на резервный адрес и не уходил в паузу (review 30.11.2026).
            # Флаги — до await: отмена внутри обработчика раньше выходила немаркированной,
            # и озвучка возвращала слот за кадр, который мог уже уйти в чат.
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
                # Плоские ошибки relay вне aiohttp-иерархии (redirect при выключенных
                # редиректах) не имеют .original и проваливались в definite None: три дубля
                # медиа на сообщение и ни одного засчитанного сбоя узла (круг 11, панель transport).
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
                # break, а не ранний return: иначе этот unknown-путь остался бы без общей строки
                # «[telegram] call failed», и в логах Space не оставалось бы класса ошибки, по
                # которому узел вообще опознали (круг 16). Отмена (Stop) хвост не печатает —
                # там результат известен: вызов прерван, ничего не досылается.
                break
            if (isinstance(exc, TelegramNetworkError) or _tg_relay_original(exc)) and "timeout" in _tg_failure_text(exc):
                if _tg_is_connect_timeout(exc):
                    # Сокет не открылся: запрос не ушёл, значит доставка не "возможна", а точно
                    # отсутствует. unknown запрещал повтор и возврат квоты за неотправленный
                    # файл (review 30.11.2026, панель 4).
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
                # Круг 12 (панель C): тело не дописано — это definite None (повтор и возврат
                # слота разрешены), но узел реально сыпется. Раньше ветка просто ретраилась без
                # засчитанного сбоя, и relay, который обрывает каждую загрузку, никогда не
                # ротировался; в ветке разрыва ниже он помечался как unknown.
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
                # Круг 14 (панель transport): strerror у OSError локализован (Windows-разработка),
                # сетевой сбой не совпадал ни с одним текстовым признаком и уходил в слепой повтор
                # с нулевым счётчиком relay — узел, режущий загрузки, никогда не ротировался
                # (review 30.11.2026). Тело не доказано неотправленным → исход неизвестен.
                # Только OSError: HTTP-ответ релея (ClientResponseError) — не разрыв соединения,
                # такой запрос повторяется на следующем хосте, и unknown сломал бы failover.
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
        # unknown_outcome сильнее этой подсказки: тело ответа принадлежит узлу, и aiohttp вшивает
        # его байты в ClientPayloadError, поэтому фраза может появиться в заведомо неизвестном
        # исходе. Понизить unknown до None значило бы вернуть слот и повторно отправить принятое
        # медиа, а note_success обнулил бы счётчик битого узла (круг 16, критик 1).
        # Круг 18 (панель U): настоящая «message is not modified» приходит 400-кой, поэтому фразу
        # читаем только у клиентских ошибок из _TG_CLIENT_ERRORS: у 5xx тело тоже узла, и его
        # байты не должны обнулять счётчик битого релея и глушить warning-строку о сбое.
        # Для чистого 5xx исход и до гейда был None: мера круга 18 — счётчик и лог (круг 19, критик U2).
        _tg_proxy_breaker.note_success()
        return None
    if last_exc is not None and not failure_counted and _tg_proxy_garbage(last_exc):
        # Ветка разрыва уже посчитала сбой: второй счёт на вызов срабатывал на пороге вдвое
        # раньше и удваивал счётчик в /stats (review 30.11.2026, панель 4).
        # A non-JSON response from the proxy is an isolated node hiccup, not a reason to
        # silence all chats: count it as ONE failure in a series (precedent: a one-off glitch
        # looked like "the bot is not responding").
        await _handle_proxy_failure("вызове (не-JSON ответ прокси)")
        return None
    # Круг 11: %s подставляется уже внутри logging.getMessage(), то есть вне except-блока:
    # hostile __str__ ронял весь вызов вместо возврата три-стейта, а в проде просто терял строку.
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
            # Тот же hostile __str__/__repr__: краснение токена и RuntimeError-обёртка
            # важнее текста (круг 11).
            exc_str = type(exc).__name__
        if lumen_config.BOT_TOKEN:
            exc_str = exc_str.replace(lumen_config.BOT_TOKEN, "<TOKEN>")
        if _tg_proxy_garbage(exc):
            # See _handle_proxy_failure: the breaker opens on the configured consecutive-failure
            # count (_TelegramProxyCircuitBreaker), not on the first failure.
            await _handle_proxy_failure(f"вызове {method}")
        # Preserve the chain with from exc: Sentry must see the root cause, not just the wrapper.
        raise RuntimeError(f"Network error in telegram_api_call for {method}: {exc_str}") from exc
    if not isinstance(data, dict) or not data.get("ok"):
        # The proxy completed the round trip and returned valid JSON. Telegram's "ok: false"
        # is an API-level rejection, not a proxy-link failure, so count the breaker as success.
        _tg_proxy_breaker.note_success()
        # Круг 19 (панель X1): description — произвольный текст узла (текст чужого сообщения,
        # имя группы, URL-кодированный осколок токена), а вызывающие места печатают str(exc)
        # в warning. В тексте остаётся только method, HTTP-статус и числовой error_code:
        # 400/403/429 различимы для отладки старта, текст узла не уходит ни в файл, ни в stdout.
        code = data.get("error_code") if isinstance(data, dict) else None
        # bool — подкласс int: True как error_code невалиден и в лог не попадёт.
        code_text = str(code) if isinstance(code, int) and not isinstance(code, bool) else "?"
        _api_error = RuntimeError(
            f"Telegram API {method} failed: HTTP {http_status}, error_code={code_text} "
            "(описание узла скрыто: может содержать текст чужого сообщения/осколок токена)"
        )
        # Круг 23 (панель W-B L3, критик Y2): числа живут только в этом тексте, атрибутов нет,
        # поэтому читатель стартап-лога терял различие 400/403/409/429. Статус и error_code
        # едут структурно (инвариант 0ab445e: число берётся из ответа, а не из тела).
        if isinstance(http_status, int) and 100 <= http_status <= 599:
            _api_error._lumen_http_status = http_status
        if isinstance(code, int) and not isinstance(code, bool):
            _api_error._lumen_tg_error_code = code
        raise _api_error
    _tg_proxy_breaker.note_success()
    return data["result"]

# ── Telegram proxy chain (B2.2a from bot.py): env-derived base URLs, rotation state,
# breaker instance and the media-relay watchdog. Tests patch these names on this module.
def _safe_proxy_host(url: str) -> str:
    """Host only: a proxy URL may carry user:pass@ or a query token in env.

    The authority ends at the first /, ? or #, so an @ inside a path/query
    cannot be mistaken for userinfo and credentials never reach the log."""
    text = url.split("://", 1)[-1] if "://" in url else url
    authority = re.split(r"[/?#]", text, maxsplit=1)[0]
    return authority.rsplit("@", 1)[-1] or "<empty>"


def _normalize_telegram_base_url(url: str) -> str:
    """Fixes a bare host with no scheme to https://; otherwise aiohttp fails on every call with an unclear error.
    Remote plaintext http is upgraded to https: the shared proxy secret rides on this origin."""
    url = url.strip().rstrip("/")
    if url and not url.lower().startswith(("http://", "https://")):
        # Real incident: TELEGRAM_API_BASE_URL was set to a bare host without a scheme,
        # aiohttp failed with a vague "Network error" on every call. Silently fix
        # the schema here: cheaper than diagnosing the same typo again.
        log.warning('[setup] Telegram proxy URL given without a scheme (host=%s) - adding https:// automatically.',
                    _safe_proxy_host(url))
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme == "http" and (parts.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
        # The relay secret is attached to this origin (read_page, probes): over plain http
        # it would travel in cleartext (audit 08.12.2026).
        log.warning('[setup] Telegram proxy URL uses plaintext http (host=%s) - switching to https://: '
                    'the proxy secret must not travel unencrypted.', _safe_proxy_host(url))
        url = "https://" + url[len("http://"):]
    return url

TELEGRAM_API_BASE_URL = _normalize_telegram_base_url(os.getenv("TELEGRAM_API_BASE_URL", "https://api.telegram.org"))
log.info("[setup] Using Telegram API Base URL: %s", _safe_proxy_host(TELEGRAM_API_BASE_URL))

# Rotate a list of fallback proxies instead of relying on a single point of failure (audit, August 2026).
_TELEGRAM_PROXY_FALLBACKS = [
    _normalize_telegram_base_url(u) for u in os.getenv("TELEGRAM_API_BASE_URL_FALLBACKS", "").split(",") if u.strip()
]
_TELEGRAM_PROXY_CANDIDATES: list[str] = [TELEGRAM_API_BASE_URL] + [u for u in _TELEGRAM_PROXY_FALLBACKS if u != TELEGRAM_API_BASE_URL]
_telegram_proxy_idx = 0  # index of the currently active proxy in _TELEGRAM_PROXY_CANDIDATES
# Rotation mutates two globals at once — under the lock, or two concurrent failures
# move the index two steps ahead and skip a candidate (AUD-E-004).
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
            # Круг 29 (панель P3 + критики): aiohttp по умолчанию ходит за 302 и
            # повторяет кастомные заголовки уже другому хосту - то есть отдаёт
            # LUMEN_PROXY_SECRET туда, куда релея перенаправили. Для продакшена
            # редирект аутентифицированного релея = узел недоступен
            # (lumen/telegram_transport.py), поэтому и здесь no-redirect.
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
    from lumen.app_context import APP
    global _media_base_url, _media_probe_failures, _media_relay_outage_reported
    while True:
        await asyncio.sleep(60)
        if _media_base_url in ("", "https://api.telegram.org"):
            return
        if await _probe_telegram_base(_media_base_url):
            _media_probe_failures = 0
            _media_relay_outage_reported = False
            continue
        _media_probe_failures += 1
        if _media_probe_failures < 2:
            continue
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
