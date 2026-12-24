"""Lumen: a Telegram bot on Munito AI with a Gemini reserve; this module is the composition root."""

from __future__ import annotations

# Alias to prevent a duplicate module with `python bot.py` + `import bot`; otherwise there is a second instance,
# empty state/quotas and permanent 503 (production incident, September 2026).
import sys as _sys
from lumen import limits as lumen_limits
from lumen import config as lumen_config
from lumen import commands as lumen_commands
from lumen import tiktok as lumen_tiktok
from lumen import admin as lumen_admin
from lumen import media as lumen_media
from lumen import message_parse as lumen_message_parse
from lumen import router_config as lumen_router_config
from lumen import app_context as lumen_app_context
from lumen import lang as lumen_lang
from lumen import telegram_transport as lumen_telegram_transport
from lumen import log_context as lumen_log_context
from lumen import errors as lumen_errors
from lumen import transport_calls as lumen_transport
from lumen import proxy_url as lumen_proxy_url
_sys.modules.setdefault("bot", _sys.modules[__name__])
del _sys

import asyncio
import atexit
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import logging.handlers
import os
import queue
import re
import secrets
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import sentry_sdk
import uvicorn
from sentry_sdk.integrations.logging import LoggingIntegration
try:
    # Needed by name in disabled_integrations below. Renaming the class inside the SDK
    # already crashed the process on import (29.11.2026), so the import is optional
    # (review 30.11.2026).
    from sentry_sdk.integrations.google_genai import GoogleGenAIIntegration
except ImportError:
    GoogleGenAIIntegration = None
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.client.telegram import TelegramAPIServer
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    Message,
)
from google import genai
from google.genai import types  # tests need it as bot.types (Content/Part assembly)

# language of the bot system messages (see lumen/lang.py): fixed strings,
# that the bot sends itself (/start, hints, errors, statuses). AI answers
# do not touch it — the model answers in the interlocutor's language.
from lumen.lang import (
    t as _lang_t,
)
from lumen import devtrace as lumen_devtrace

# setMyCommands accepts only two-letter ISO 639-1 codes (production incident:
# "fil" broke registration with 400 Bad Request). Filipino has no such code
# (fil — ISO 639-2); these users see commands in English by default.
COMMAND_LOCALES = [c for c in lumen_lang.SUPPORTED_LANGS if c != lumen_lang.DEFAULT_LANG and c != "fil"]

# logging

LOG_FILE_PATH = Path(os.getenv("BOT_LOG_PATH", "/app/bot.log"))
LOG_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
_LOG_QUEUE: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
_LOG_QUEUE_HANDLER = logging.handlers.QueueHandler(_LOG_QUEUE)
_LOG_LISTENER: logging.handlers.QueueListener | None = None



def _current_log_secrets(_names=lumen_config._SECRET_NAMES, _getenv=os.getenv,
                         _min_len=lumen_config._MIN_SECRET_LEN) -> tuple[str, ...]:
    # Round 30 (r30L1/r30L2): at interpreter finalization os and _SECRET_NAMES are already None,
    # and the mask silently stopped working exactly when the line goes to stdout.
    _cfgd = getattr(sys.modules.get("lumen.config"), "__dict__", {})
    values = [value for name in _names
              for value in (globals().get(name), _cfgd.get(name), _getenv(name, ""))
              if isinstance(value, str) and len(value) >= _min_len]
    return tuple(sorted(set(values), key=len, reverse=True))


def _safe_log_label(value: object, limit: int = 64) -> str:
    """One bounded, single-line context label; a contextvar must not forge a record."""
    return lumen_log_context._safe_log_text(value, limit)


class _SecretLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord, _secrets=_current_log_secrets,
               _chat=lumen_log_context._LOG_CHAT, _user=lumen_log_context._LOG_USER,
               _update=lumen_log_context._LOG_UPDATE,
               _base=logging.Formatter.format) -> str:
        # Bindings instead of globals: at interpreter finalization the chat dump is already None.
        # Round 30 (r30L1/r30L2): handleError prints Message: ... unmasked,
        # so on any failure we return a stub, not the raw line.
        # Round 32 (r32K1b/K1c): suppress also silenced the exception name, so a crashed
        # formatter was indistinguishable from a corrupted line; try/except gives the reason
        # and the same avoidance of globals at finalization.
        try:
            text = _base(self, record)
            labels = [_safe_log_label(label) for label in (_chat.get(), _user.get(), _update.get()) if label]
            if labels:
                text = f"[{' '.join(labels)}] {text}"
            for secret in _secrets():
                text = text.replace(secret, "<REDACTED>")
            return text
        except BaseException as exc:
            return f"<log line unavailable: {type(exc).__name__}>"


_PUBLIC_LOG_KEY: bytes | None = None


def _public_log_key(_sys=sys, _secrets=secrets) -> bytes:
    """Stable process key for public-log id hashes; never printed."""
    global _PUBLIC_LOG_KEY
    if _PUBLIC_LOG_KEY is not None:
        return _PUBLIC_LOG_KEY
    seed = ""
    try:
        cfg = _sys.modules.get("lumen.config")
        seed = str(getattr(cfg, "_ADMIN_SECRET_SEED", "") or "")
    except Exception:
        seed = ""
    try:
        _PUBLIC_LOG_KEY = seed.encode("utf-8") if seed else _secrets.token_bytes(16)
    except Exception:
        _PUBLIC_LOG_KEY = b""
    return _PUBLIC_LOG_KEY


class _PublicLogFormatter(logging.Formatter):
    """Public HF Space logs: hide chat/user/update identifiers, keep metrics readable.

    Named id fields (any `*_id`, `id`, `by`, chat/user/update aliases) and bare long
    numbers are replaced. A generic key/value number (including JSON dumps
    printed by a future log line) is replaced unless the key is a known metric
    (bytes, tokens, durations), which stays visible, and a bare number followed
    by a unit is left alone.
    The hash is keyed by the admin seed, so a numeric Telegram id cannot be recovered
    by enumeration.
    """
    _NAMED_ID_RE = re.compile(
        r"(?<![\w])([\"']?)([A-Za-z_][A-Za-z0-9_]*_id|id|by|chat|old_chat|new_chat|user|uid|owner|update)"
        r"([\"']?)(\s*[=:]\s*|\s+)([\"']?)(-?\d+)\b",
        re.IGNORECASE,
    )
    # Unknown keys after = or : (foo=..., {"chat":...}) — the old plain regex
    # masked these; only allowlisted metric keys keep their numbers readable.
    _KV_ID_RE = re.compile(
        r"(?<![\w])([\"']?)([A-Za-z_][A-Za-z0-9_]*)([\"']?)(\s*[=:]\s*)([\"']?)(-?\d{5,})\b"
    )
    _METRIC_ID_KEYS = frozenset({
        "bytes", "byte", "tokens", "token", "len", "length", "count", "total",
        "used", "limit", "size", "elapsed", "duration", "port", "status", "code", "ms",
        "ctx", "chars",
    })
    _METRIC_ID_SUFFIXES = ("_len", "_tokens", "_count", "_bytes", "_ms")
    _IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
    _IPV6_TOKEN_RE = re.compile(r"(?<![0-9A-Fa-f:])[0-9A-Fa-f:]*:[0-9A-Fa-f:]+(?![0-9A-Fa-f:])")
    # / and @ stay out of the guards so t.me/c/-100.../5 links and bare
    # mentions are masked too (a following / must not spare the id), and -
    # stays out of the lookbehind so negative ids after a slash or word are
    # caught; # stays in the lookbehind so our own #tags are never re-masked,
    # and the lookahead still guards trailing word/dot chars and unit suffixes.
    _BARE_ID_RE = re.compile(
        r"(?<![=\w.#:])(-?\d{5,})(?![=\w@:#-]|\.\d)"
        r"(?!\s*(?:bytes?|kb|mb|gb|ms|s|tokens?)\b)",
        re.IGNORECASE,
    )

    def format(self, record: logging.LogRecord, _key=_public_log_key,
               _hmac=hmac, _hashlib=hashlib, _ipaddress=ipaddress,
               _base=logging.Formatter.format) -> str:
        text = _base(self, record)
        try:
            key = _key()
        except Exception:
            key = b""

        def tag(value: str) -> str:
            if not key:
                return "#hidden"
            return "#" + _hmac.new(key, value.encode("utf-8"), _hashlib.sha256).hexdigest()[:12]

        text = self._NAMED_ID_RE.sub(
            lambda match: (
                f"{match.group(1)}{match.group(2)}{match.group(3)}"
                f"{match.group(4)}{match.group(5)}{tag(match.group(6))}"
            ), text
        )

        def replace_kv(match: re.Match[str]) -> str:
            lowered = match.group(2).lower()
            if lowered in self._METRIC_ID_KEYS or lowered.endswith(self._METRIC_ID_SUFFIXES):
                return match.group(0)
            return (f"{match.group(1)}{match.group(2)}{match.group(3)}"
                    f"{match.group(4)}{match.group(5)}{tag(match.group(6))}")

        text = self._KV_ID_RE.sub(replace_kv, text)
        text = self._IPV4_RE.sub(lambda match: tag(match.group(0)), text)

        def replace_ipv6(match: re.Match[str]) -> str:
            token = match.group(0)
            try:
                _ipaddress.ip_address(token)
            except ValueError:
                return token
            return tag(token)

        text = self._IPV6_TOKEN_RE.sub(replace_ipv6, text)
        return self._BARE_ID_RE.sub(lambda match: tag(match.group(1)), text)


def _setup_logging() -> logging.Logger:
    # LOG_LEVEL from env: previously INFO was hardcoded everywhere and suppressed all debug output.
    raw_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, raw_level, None)
    invalid_level = not isinstance(level, int)
    if invalid_level:
        level = logging.INFO
    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(level)
    file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE_PATH, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8", delay=True,
    )
    file_handler.setLevel(level)

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    # stdout on a public Space hashes the id; the file (ephemeral, non-public)
    # remains with full IDs.
    console_handler.setFormatter(_PublicLogFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    file_handler.setFormatter(fmt)

    _LOG_QUEUE_HANDLER.setFormatter(_SecretLogFormatter())
    # Round 32: the handler lives once per process, and the stop filter is attached in
    # _stop_logging and is never removed itself. Without cleanup, a repeated start left the log
    # silently dead: records went into the filter, with no error.
    del _LOG_QUEUE_HANDLER.filters[:]

    global _LOG_LISTENER
    # Before startup, stop the old QueueListener: otherwise threads multiply on one queue and hang the exit after "N passed" (sentinel race, 04.09.2026).
    if _LOG_LISTENER is not None:
        with contextlib.suppress(Exception):
            _LOG_LISTENER.stop()
    _LOG_LISTENER = logging.handlers.QueueListener(_LOG_QUEUE, file_handler, console_handler, respect_handler_level=True)
    _LOG_LISTENER.start()

    root.addHandler(_LOG_QUEUE_HANDLER)
    logging.captureWarnings(True)
    for name in ("httpx", "google_genai", "aiohttp", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # aiogram logs the full Update repr at DEBUG for skipped/unknown updates; keep its
    # INFO update line but never let user text through at DEBUG (logging audit 08.12.2026).
    logging.getLogger("aiogram").setLevel(logging.INFO)
    logging.getLogger("asyncio").setLevel(logging.WARNING)
    # A single "bot" logger: __main__ in production diverged from lumen_*.py (visible in Sentry).
    logger = logging.getLogger("bot")
    logger.info("[setup] Logging: level=%s, file=%s", logging.getLevelName(level), LOG_FILE_PATH)
    if invalid_level:
        logger.warning("[setup] LOG_LEVEL=%r is not a valid level - using INFO.", raw_level)
    if level > logging.ERROR:
        # The root level filters records before handlers, so CRITICAL also disables
        # LoggingIntegration and every Sentry event. Say it out loud instead of going silent.
        sys.stderr.write(
            f"[setup] LOG_LEVEL={raw_level} suppresses ERROR records; Sentry will receive no events.\n"
        )
    return logger

logger = _setup_logging()
log = logger

def _stop_logging() -> None:
    global _LOG_LISTENER
    listener = _LOG_LISTENER
    _LOG_LISTENER = None
    if listener is not None:
        with contextlib.suppress(Exception):
            listener.stop()
    handler = globals().get("_LOG_QUEUE_HANDLER")
    if handler is not None:
        # Round 30 (r30L2): no one checks disabled on the handler in 3.13, and emit()
        # on dead globals prints "--- Logging error ---" into the entire CI log.
        handler.addFilter(lambda record: False)

atexit.register(_stop_logging)




# environment variables and configuration


# Wake word in groups: “Lumen, ...” works as a mention. The values are read in
# lumen/message_parse.py, which owns the matcher; these module names stay the runtime
# switch tests patch and group_wake_request reads (review S1, 08.12.2026).
GROUP_WAKE_ENABLED = lumen_message_parse.GROUP_WAKE_ENABLED
GROUP_WAKE_WORDS = lumen_message_parse.GROUP_WAKE_WORDS
# Order inside one turn prompt: with 1 the request is the last text the model reads and the
# search/date blocks go before it; 0 restores the old order (group anchoring, 02.12.2026).
PROMPT_REQUEST_LAST = lumen_limits._env_switch("PROMPT_REQUEST_LAST", True)

def group_wake_request(text: str) -> tuple[bool, str]:
    """(whether it was addressed by a word, text without a name). Switch — GROUP_WAKE_ENABLED."""
    if not GROUP_WAKE_ENABLED or not text:
        return False, text
    return lumen_message_parse.strip_group_wake_word(text, GROUP_WAKE_WORDS)



# TikWM proxy base: the HF IP is banned with an empty 403; only the proxy fixes it (incident 11–12.08.2026).
# When empty, call both mirrors directly, as before.
def _normalize_tikwm_base_url(url: str) -> str:
    """A bare host gets https:// and a plain http origin is upgraded; a base path is kept
    (the relay routes under it). Anything the session middleware would reject - another
    scheme, a torn scheme, credentials, query, fragment, an invalid or zero port, or a
    path that changes under yarl - becomes "" so one bad entry cannot break the shared
    HTTP session for every feature (audit 2026-12-12, F11/R2)."""
    return lumen_proxy_url.normalize_proxy_url(url, default="")


def _tikwm_base_urls_from_env(name: str) -> list[str]:
    """Normalized comma-separated bases; invalid entries are logged and dropped at import."""
    bases: list[str] = []
    for raw in os.getenv(name, "").split(","):
        if not raw.strip():
            continue
        value = _normalize_tikwm_base_url(raw)
        if not value:
            # Do not echo the value: a pasted secret is not a URL, so _safe_proxy_host would
            # return it verbatim in the log.
            log.warning(
                "[setup] Ignoring an invalid TikWM proxy URL in %s: it must be https without credentials, query, fragment or an invalid port.",
                name,
            )
            continue
        if value not in bases:
            bases.append(value)
    return bases


_TIKWM_PRIMARY_CONFIGURED = bool(os.getenv("TIKWM_API_BASE_URL", "").strip())
_TIKWM_PRIMARY_BASES = _tikwm_base_urls_from_env("TIKWM_API_BASE_URL")
TIKWM_API_BASE_URL = _TIKWM_PRIMARY_BASES[0] if _TIKWM_PRIMARY_BASES else ""
# Fallback proxies for TikWM use the same scheme as Telegram above: the fallback
# existed only for Telegram, although the failure point is shared. Empty by default,
# behavior without the setting does not change.
_TIKWM_API_BASE_URL_FALLBACKS = _tikwm_base_urls_from_env("TIKWM_API_BASE_URL_FALLBACKS")

def _tikwm_proxy_candidates() -> list[str]:
    """TikWM proxy addresses in attempt order: primary + fallbacks
    (no duplicates). An empty string ("" — TIKWM_API_BASE_URL is unset) means
    "no proxy, direct requests to both TikWM mirrors" — in that case the list
    is always the single element [""], because direct mode has no concept of a
    "fallback proxy" (it already tries both TikWM mirrors within the request;
    see _fetch_tikwm_media_data). Values are normalized here as well so a runtime
    assignment cannot break the shared session. A configured but invalid primary keeps
    its valid fallbacks instead of silently switching to direct mode (R3)."""
    primary = _normalize_tikwm_base_url(TIKWM_API_BASE_URL)
    fallbacks: list[str] = []
    for raw in _TIKWM_API_BASE_URL_FALLBACKS:
        value = _normalize_tikwm_base_url(raw)
        if value and value not in fallbacks:
            fallbacks.append(value)
    if primary:
        return [primary] + [u for u in fallbacks if u != primary]
    if (TIKWM_API_BASE_URL.strip() or _TIKWM_PRIMARY_CONFIGURED) and fallbacks:
        # The primary was configured but is invalid: use the backup instead of going direct.
        return fallbacks
    return [""]

def _cloudflare_proxy_candidates() -> list[str]:
    """The Workers AI base URL enters proxy scopes only if it is actually a proxy:
    the proxy secret must not be sent to api.cloudflare.com directly. The same normalized
    value is used by lumen/images.py, so http/bare-host spellings cannot diverge from the
    base URL the image pipeline actually calls. An invalid or direct URL means an empty
    list, not a crash of the shared session."""
    raw = os.getenv("CLOUDFLARE_AI_BASE_URL", "")
    if not raw.strip():
        return []
    from lumen import images as lumen_images
    base = lumen_images._normalize_cloudflare_ai_base_url(raw)
    if base == lumen_images._DEFAULT_CLOUDFLARE_AI_BASE_URL:
        return []
    from urllib.parse import urlsplit
    try:
        host = (urlsplit(base).hostname or "").lower()
    except ValueError:
        return []
    if host == "api.cloudflare.com":
        return []
    return [base]

BOT_USERNAME = os.getenv("BOT_USERNAME", "LumenAI_bot").strip().lstrip("@")


# 3M tokens/day under the owner plan at ~11K input tokens per request is
# about 250 responses.
MUNITO_DAILY_LIMIT = lumen_limits._env_number("MUNITO_DAILY_LIMIT", 250, cast=int, min_value=1)
# For voice, do not forward the original Telegram file: its size is unknown (the Whisper API limit is 25 MB) and it may fail before the Gemini STT fallback.
VOICE_TRANSCRIBE_MAX_BYTES = lumen_limits._env_number("VOICE_TRANSCRIBE_MAX_BYTES", 10 * 1024 * 1024, cast=int, min_value=1024)
# Sentry (optional) — persistent error tracking across restarts
# Sentry: bot.log is lost on redeploy, and Upstash does not cover logs; it catches log.error without changing call sites.
def _redactable_secrets() -> tuple[str, ...]:
    """Reject /logs from Sentry (in debug mode, all Upstash keys and chat contents went there along with the logs)."""
    return _current_log_secrets()

def _scrub_sentry_value(value: Any, secrets: tuple[str, ...]) -> Any:
    """Redact inside parsed JSON so quotes/control characters cannot break an event."""
    if isinstance(value, str):
        for secret in secrets:
            # The same secret reaches an event raw, JSON-escaped and repr-escaped;
            # replacing one form left the others (review 30.11.2026).
            for variant in dict.fromkeys((
                secret,
                json.dumps(secret, ensure_ascii=False)[1:-1],
                repr(secret)[1:-1],
            )):
                if variant:
                    value = value.replace(variant, "<REDACTED>")
        return value
    if isinstance(value, list):
        return [_scrub_sentry_value(item, secrets) for item in value]
    if isinstance(value, dict):
        # Keys change only on a full match: substring replacement renamed
        # event service fields («exception» → «excep<REDACTED>ion»), and the SDK silently
        # lost all reports on KeyError event_id (review 30.11.2026).
        return {
            ("<REDACTED>" if isinstance(key, str) and key in secrets else key):
                _scrub_sentry_value(item, secrets)
            for key, item in value.items()
        }
    return value


def _safe_http_status(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and not value.is_integer():
        # 429.9 is not an HTTP code; truncating it would invent one.
        return None
    try:
        status = int(value)
    except (TypeError, ValueError, OverflowError):
        # int(inf) raises OverflowError, and an escaping exception here drops the whole
        # event: Sentry swallows before_send errors (client._process_event).
        return None
    return status if 100 <= status <= 599 else None


def _quiet_attr(obj: Any, name: str) -> Any:
    """Provider classes may raise from properties; status lookup must not lose the event."""
    try:
        return getattr(obj, name, None)
    except asyncio.CancelledError:
        raise
    except BaseException:
        # SystemExit from a property escaped and cut off the logging path: the hourly tick
        # killed the maintenance loop, and a chat handler skipped the reply to the user, and the webhook
        # returned 500 (review 30.11.2026, round 7).
        return None


# Explicit forms only ("HTTP 429", "status code=429"); lumen_errors._error_status remains
# the last, looser resort.
_EXPLICIT_STATUS_RES = (
    re.compile(r"\bHTTP(?:/\d(?:\.\d)?)?\s*[:=]?\s*([45]\d{2})\b", re.IGNORECASE),
    re.compile(r"\bstatus(?:\s+code)?\s*[:=]?\s*([45]\d{2})\b", re.IGNORECASE),
)


def _exception_http_status(exc: BaseException, text: str | None = None) -> int | None:
    """One status priority for routing classification, safe logs and Sentry: structured
    response/exception field, then an explicit code in the text (review 30.11.2026)."""
    status = _safe_http_status(_quiet_attr(exc, "_lumen_http_status"))
    if status is not None:
        return status
    response = _quiet_attr(exc, "response")
    for source in (response, exc):
        if source is None:
            continue
        for attribute in ("status_code", "http_status", "status", "code"):
            status = _safe_http_status(_quiet_attr(source, attribute))
            if status is not None:
                return status
    if text is None:
        try:
            text = lumen_errors._error_text(exc)
        except Exception:
            text = ""
    for pattern in _EXPLICIT_STATUS_RES:
        match = pattern.search(text or "")
        if match is not None:
            status = _safe_http_status(match.group(1))
            if status is not None:
                return status
    try:
        return _safe_http_status(lumen_errors._error_status(exc, text or ""))
    except Exception:
        return None


def _exception_cause(exc: BaseException) -> BaseException | None:
    """The cause sentry_sdk.utils.exceptions_from_error follows: __cause__ only when the
    implicit context is suppressed, otherwise __context__."""
    return exc.__cause__ if exc.__suppress_context__ else exc.__context__


# Cap for both the flattening walk and the safe-copy builder, counted in TREE NODES. The SDK
# serializes every group member, so a depth-only cap let a wide group ship more values than
# the chain had, and the index mapping in _sentry_scrub_secrets shifted by the group width:
# types and HTTP statuses landed on the wrong stack traces. Beyond the cap nodes are lost
# together with their restored type, which is a cosmetic loss at worst, but the lengths must
# stay equal (review 30.11.2026, round 13, Sentry panel).
_EXCEPTION_CHAIN_LIMIT = 50


def _exception_group_children(exc: BaseException) -> tuple[BaseException, ...]:
    """Children the SDK serializer flattens into exception.values."""
    if isinstance(exc, BaseExceptionGroup):
        return tuple(exc.exceptions)
    children = _quiet_attr(exc, "exceptions")
    if children is None or isinstance(children, (str, bytes, bytearray)):
        return ()
    # Round 15 (Sentry panel): the SDK iterates ANY iterable in .exceptions and drops
    # non-exceptions one by one, while the previous filter «весь список только из исключений» lost
    # a sub-entry for a generator and a mixed list — the traversal became shorter than values, and
    # the index comparison drifted. The stream is limited by the same budget as the traversal: a custom
    # __iter__ can yield a million nodes or raise halfway through, and a raise in before_send
    # loses the event entirely.
    picked: list[BaseException] = []
    try:
        for child in children:
            if isinstance(child, BaseException):
                picked.append(child)
                if len(picked) >= _EXCEPTION_CHAIN_LIMIT:
                    break
    except Exception:
        return ()
    return tuple(picked)


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """Flatten like the SDK (self, then cause, then group children, duplicates skipped) and
    reverse: values[0] is the deepest cause, the last value is the raised exception. The
    previous forward order bound types and statuses to the wrong stack traces.

    Iterative with a node cap: a recursive walk raised RecursionError on a long chain, and a
    raise inside before_send makes Sentry drop the event without a trace (review 30.11.2026).
    Real chains here are flat (max 8 raise...from sites, none in a loop)."""
    flattened: list[BaseException] = []
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack and len(flattened) < _EXCEPTION_CHAIN_LIMIT:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        flattened.append(current)
        if not _exception_node_ships(current):
            # Round 15 (Sentry panel, critic D2): for a falsy node the SDK asks neither the cause
            # nor the children, so its subtree is absent from the event, while our traversal carried it whole.
            continue
        cause = _exception_cause(current)
        # Round 11 (Sentry panel): the SDK serializes EVERY member of the group regardless of
        # truthiness (utils.py:925), so filtering by `if child` shifted the index
        # type comparison in _sentry_scrub_secrets and sank the falsy exception's status.
        children = [child for child in _exception_group_children(current) if child is not None]
        # The SDK skips a falsey link (`if causing_exception:`); an object with a custom
        # __bool__ is common among wrapper errors. Keeping it shifted the index mapping of
        # original types in _sentry_scrub_secrets (review 30.11.2026).
        stack.extend(reversed(children))
        if cause is not None and _exception_node_ships(cause):
            stack.append(cause)
    flattened.reverse()
    return flattened


def _exception_node_ships(node: BaseException) -> bool:
    """Does the SDK serialize the subtree of this node. It asks the same question via `exc_value and ...`
    (utils.py:885, 899, 908, 923): for a falsy node neither the cause nor the children are asked, while the shared
    condition with if causing_exception also cuts off the falsy link. Hostile __bool__ must not
    throw: traversal must remain total (round 15, Sentry panel, critic D2)."""
    try:
        return bool(node)
    except BaseException:
        return True


def _safe_exception(exc: BaseException, prefix: str) -> BaseException:
    """Keep exception shape and numeric status, never provider/user message text. A repeated
    object is dropped exactly as the SDK drops it, so the safe chain keeps the same length."""
    def build(
        current: BaseException, seen: set[int], budget: list[int], depth: int = 0,
    ) -> BaseException | None:
        if (
            id(current) in seen
            or depth >= _EXCEPTION_CHAIN_LIMIT
            or budget[0] >= _EXCEPTION_CHAIN_LIMIT
        ):
            # The same limit as in _exception_chain, spent in the same preorder position
            # (first duplicate skip, then slot): only this way both samples match
            # position for position in a wide group where depth is small but children exceed the limit
            # (round 13, Sentry panel). Strict >= keeps lengths equal: strict > gave
            # an extra value as far back as round 10.
            return None
        budget[0] += 1
        seen.add(id(current))
        status = _exception_http_status(current)
        message = f"{prefix}: {type(current).__name__}"
        if status is not None:
            message += f" HTTP {status}"
        if isinstance(current, SystemExit) and isinstance(current.code, int):
            message += f" code={current.code}"
        # Cause before children: the serializer visits them in this order. The same gate as in
        # _exception_chain: for a falsy node the SDK asks neither the cause nor the children (round 15).
        ships = _exception_node_ships(current)
        cause = _exception_cause(current) if ships else None
        safe_cause = (
            build(cause, seen, budget, depth + 1)
            if cause is not None and _exception_node_ships(cause)
            else None
        )
        children = [
            safe_child
            for safe_child in (
                build(child, seen, budget, depth + 1)
                for child in (_exception_group_children(current) if ships else ())
                if child is not None
            )
            if safe_child is not None
        ]
        # An empty group is not constructible: when every child was already seen, only the
        # group node remains, which is what the serialized original produces too.
        safe: BaseException = BaseExceptionGroup(message, children) if children else RuntimeError(message)
        safe.__traceback__ = current.__traceback__
        safe._lumen_original_type = type(current)
        safe._lumen_http_status = status
        if safe_cause is not None:
            safe.__cause__ = safe_cause
        return safe

    try:
        built = build(exc, set(), [0])
    except asyncio.CancelledError:
        raise
    except BaseException:
        # Hostile properties and pathological chains must not replace the error being
        # reported or break a caller's logging path: every safe-log site relies on this
        # function being total (review 30.11.2026). BaseException, because a provider
        # property can also raise SystemExit.
        return RuntimeError(f"{prefix}: {type(exc).__name__}")
    return built or RuntimeError(f"{prefix}: {type(exc).__name__}")


def _safe_startup_exception(exc: BaseException) -> BaseException:
    return _safe_exception(exc, "Startup error")


def _scrub_event_frames(event: dict) -> None:
    """Zero locals and source lines in EVERY stacktrace an event can carry: exception values,
    the threads interface, and the top-level frames that attach_stacktrace adds to
    exception-less events. The old loop covered only exception values, so a
    log.error("...: %s", exc) event kept frame vars and source lines — exactly the layer the
    data_collection options are supposed to back up (review 30.11.2026)."""
    traces: list[Any] = [event.get("stacktrace"), event.get("raw_stacktrace")]
    for holder_key in ("exception", "threads"):
        holder = event.get(holder_key)
        entries = holder.get("values") if isinstance(holder, dict) else None
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict):
                traces.append(entry.get("stacktrace"))
                traces.append(entry.get("raw_stacktrace"))
    for trace in traces:
        frames = trace.get("frames") if isinstance(trace, dict) else None
        if not isinstance(frames, list):
            continue
        for frame in frames:
            if isinstance(frame, dict):
                frame["vars"] = None
                frame["pre_context"] = None
                frame["context_line"] = None
                frame["post_context"] = None


def _sentry_scrub_secrets(event: dict, hint: dict) -> dict | None:
    """Drop free-form error text and secrets while retaining useful exception shape.

    Must never raise: Sentry swallows a callback error and loses the event completely
    (client._process_event, lost_reason callback_error), and a half-scrubbed event that
    raises must not be shipped either. Privacy wins over telemetry (review 30.11.2026)."""
    try:
        return _scrub_event_secrets(event, hint)
    except BaseException:
        # Round 11: _quiet_attr deliberately re-raises CancelledError, and the SDK wrapper
        # capture_internal_exceptions does not guarantee silence either — the event is simply
        # lost; privacy matters more than telemetry.
        # warning, not error: LoggingIntegration captures only ERROR and above, so this
        # line cannot re-enter before_send.
        log.warning("[sentry] Could not scrub an event — dropped instead of shipped.")
        return None


def _scrub_event_secrets(event: dict, hint: dict) -> dict | None:
    secrets = _redactable_secrets()
    event = _scrub_sentry_value(event, secrets)
    originals: list[BaseException] = []
    exc_info = hint.get("exc_info")
    if exc_info and len(exc_info) > 1 and isinstance(exc_info[1], BaseException):
        originals = _exception_chain(exc_info[1])
    exception = event.get("exception")
    values = exception.get("values") if isinstance(exception, dict) else None
    if not isinstance(values, list):
        # Shapes such as {"exception": None} come from integration code, not from ours; the
        # previous direct chain raised and lost the event.
        values = []
    else:
        # Round 15 (critic D1): a non-dict is sent by the serializer as is, and its raw text
        # went to Sentry. We cannot skip it — we replace it in place with a stub.
        for position, entry in enumerate(values):
            if not isinstance(entry, dict):
                values[position] = {"type": "Exception", "value": "Exception (details redacted)"}
        if isinstance(exception, dict):
            exception["values"] = values
    # Round 15 (Sentry panel): originals is our traversal truncated at _EXCEPTION_CHAIN_LIMIT,
    # while values in the SDK is unlimited. For an event NOT from _safe_exception (LoggingIntegration catches
    # libraries' exc_info), comparing from the head shifted all labels: 61 values vs 50 originals
    # gave 61 wrong types out of 61. We match from the root — the last value is the raised
    # exception, which is also the last traversal node; nodes beyond the cap keep their SDK type.
    # Tail comparison is valid in two forms: lengths one-to-one, or our traversal hit the cap
    # while the SDK reached the end (then the cut nodes are a prefix of the reversed list). On any other
    # mismatch the type must not be overwritten: someone else's label is worse than the SDK type, and HTTP status
    # would be attributed to the wrong node entirely (round 15, critic D1).
    matched = len(originals) == len(values) or len(originals) == _EXCEPTION_CHAIN_LIMIT < len(values)
    for offset, value in enumerate(reversed(values)):
        original = None
        if matched and offset < len(originals):
            original = originals[len(originals) - 1 - offset]
        original_type = (
            getattr(original, "_lumen_original_type", type(original)) if original is not None else None
        )
        label = original_type.__name__ if original_type is not None else value.get("type", "Exception")
        if original_type is not None:
            value["type"] = label
            module = getattr(original_type, "__module__", None)
            if module:
                value["module"] = module
        status = _exception_http_status(original) if original is not None else None
        value["value"] = f"{label} (details redacted)"
        if status is not None:
            value["value"] += f" HTTP {status}"
    _scrub_event_frames(event)
    if values:
        # The last value is the exception that was raised (Sentry order), not the cause.
        # Integrations put non-dicts into values too: values[-1].get crashed scrub, and a raise in
        # before_send loses the event entirely (round 15, Sentry panel).
        summary = values[-1].get("value", "Exception (details redacted)")
    else:
        summary = "Log message redacted"
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        # formatted alone was redacted: message and params carried the raw format string
        # and its arguments into Sentry (review 30.11.2026).
        logentry["message"] = "Log message redacted"
        logentry["params"] = []
        logentry["formatted"] = summary
    if isinstance(event.get("message"), str):
        event["message"] = "Message redacted"
    # No call site uses logging extras, contexts or tags today; a future one must not ship
    # free text (contexts carried os/runtime metadata only).
    event.pop("extra", None)
    event.pop("contexts", None)
    event.pop("tags", None)
    request = event.get("request")
    if isinstance(request, dict):
        # Collection is off; this also covers an integration that attaches data anyway.
        for key in ("headers", "cookies", "query_string", "data", "env"):
            request.pop(key, None)
    return event
def _sentry_init_options() -> dict:
    # Sentry 3 removed send_default_pii/include_local_variables. Keep the old
    # privacy level explicitly: prompts, histories and request data stay local
    # (HF startup crash after the 3.0.0 bump, 29.11.2026).
    return {
        "before_send": _sentry_scrub_secrets,
        # HTTP integrations create breadcrumbs independently of LoggingIntegration.
        # Disable them globally so search queries and user identifiers never leave the process.
        "max_breadcrumbs": 0,
        # In Sentry 3 logs, spans and metrics go through their own before_send_* hooks that
        # never call before_send: with the logs pipeline enabled, raw messages would ship
        # unscrubbed. This bot needs none of them (review 30.11.2026).
        "before_send_log": lambda *_args: None,
        "before_send_span": lambda *_args: None,
        "before_send_metric": lambda *_args: None,
        # Sentry 3 no longer installs LoggingIntegration by default; handled
        # failures are reported through log.error/log.exception.
        "integrations": [LoggingIntegration(event_level=logging.ERROR, level=None, breadcrumb_level=None)],
        # Google GenAI auto-capture runs before Lumen can sanitize provider bodies.
        "disabled_integrations": [GoogleGenAIIntegration] if GoogleGenAIIntegration is not None else [],
        "auto_session_tracking": False,
        # Error tracking only (tracing disabled to preserve Sentry's 5000 events/month quota).
        "traces_sample_rate": 0.0,
        # An inbound sentry-trace with sampled=1 overrides traces_sample_rate in
        # Sentry 3, so the sampler must explicitly reject every trace.
        "traces_sampler": lambda _sampling_context: 0.0,
        # Sampling off does not disable outbound sentry-trace/baggage headers.
        "trace_propagation_targets": [],
        # Pinned explicitly (the SDK default is True): exception-less events — log.error with
        # a format string but no exc_info — are identifiable only by their caller location.
        # Those frames lose locals and source lines in _scrub_event_frames (review 30.11.2026).
        "attach_stacktrace": True,
        "data_collection": {
            "user_info": False,
            "http_bodies": [],
            "graphql": {"document": False, "variables": False},
            "gen_ai": {"inputs": False, "outputs": False},
            "mcp": {"inputs": False, "outputs": False},
            "database_query_data": False,
            "queues": False,
            # Headers carry the webhook secret token and arbitrary client data; a denylist
            # left every other header in the event (review 30.11.2026).
            "http_headers": {"request": {"mode": "off"}},
            "cookies": {"mode": "off"},
            "url_query_params": {"mode": "off"},
            "stack_frame_variables": False,
            # Sentry 3 ships 5 source lines around every frame even with locals off:
            # after the 3.0.0 bump the raise site and prompt files reached Sentry (review 30.11.2026).
            "frame_context_lines": 0,
        },
        "max_request_body_size": "never",
    }

SENTRY_DSN = os.getenv("SENTRY_DSN", "").strip()
if SENTRY_DSN:
    try:
        sentry_sdk.init(dsn=SENTRY_DSN, **_sentry_init_options())
        log.info('[setup] Sentry error tracking enabled.')
    except Exception as exc:
        # A renamed option in an SDK bump used to raise here and crash the container at import
        # (29.11.2026). Telemetry must never take the bot down. The message carries only the
        # exception class: SENTRY_DSN is a secret and must not reach the log.
        log.error('[setup] Sentry init failed (%s) — error tracking disabled.', type(exc).__name__)


TELEGRAM_AI_TIMEOUT = lumen_limits._env_number("TELEGRAM_AI_TIMEOUT", 45, min_value=1)
# Global cap on concurrent media downloads: albums and TikTok slideshows from
# different chats otherwise accumulated in memory without a shared limit (audit 28.10.2026).
MEDIA_GLOBAL_CONCURRENCY = lumen_limits._env_number("MEDIA_GLOBAL_CONCURRENCY", 2, min_value=1)
_media_semaphores: dict[Any, asyncio.Semaphore] = {}


def _media_semaphore() -> asyncio.Semaphore:
    # A semaphore per event loop: tests run many short asyncio.run calls,
    # one shared object would be bound to the first loop.
    loop = asyncio.get_running_loop()
    sem = _media_semaphores.get(loop)
    if sem is None:
        # Closed loops hold a reference and everything attached to them: remove
        # old entries when creating a new one (review 17.11.2026).
        for stale_loop in [lp for lp in _media_semaphores if lp.is_closed()]:
            _media_semaphores.pop(stale_loop, None)
        sem = asyncio.Semaphore(MEDIA_GLOBAL_CONCURRENCY)
        _media_semaphores[loop] = sem
    return sem


@contextlib.asynccontextmanager
async def _media_download_slot(timeout: float | None = None):
    """Shared download slot; timeout bounds only the wait for it.

    The wait used to be unbounded: with both slots held by other chats, a chat kept
    its lock far past MESSAGE_TOTAL_BUDGET_SEC, although every stage is documented
    to take the smaller of its own timeout and the remaining message budget.
    """
    sem = _media_semaphore()
    if timeout is None:
        await sem.acquire()
    else:
        try:
            await asyncio.wait_for(sem.acquire(), timeout=max(0.05, timeout))
        except asyncio.TimeoutError:
            raise TimeoutError("media download slot wait exhausted the message budget") from None
    try:
        yield
    finally:
        sem.release()
# Previously hardcoded as 15.0 inside _download_telegram_file_bytes,
# inconsistently with the other timeouts, which are all configured through env.
TELEGRAM_GET_FILE_TIMEOUT = lumen_limits._env_number("TELEGRAM_GET_FILE_TIMEOUT", 15, min_value=1)
# Cooldown after HTML garbage from the proxy instead of JSON: without it, dozens of calls per second trigger an avalanche of WARNINGs (see _tg_call).
# Cap a single Retry-After sleep in _tg_call: otherwise a long flood wait holds
# the chat lock beyond the route budget (audit 10.2026). The retry itself is preserved.
TELEGRAM_FLOOD_SLEEP_MAX_SEC = lumen_limits._env_number("TELEGRAM_FLOOD_SLEEP_MAX_SEC", 10, min_value=1)
# TIKTOK_GROUP_REQUIRE_MENTION=1 — TikTok links in groups without addressing the bot
# only written in the background, not downloaded (audit H2, 10.2026). Disabled by default.
TIKTOK_GROUP_REQUIRE_MENTION = lumen_limits._env_switch("TIKTOK_GROUP_REQUIRE_MENTION", False)
# Limit for waiting for the next chunk from any provider: otherwise a stuck stream holds the chat lock indefinitely.
STREAM_CHUNK_TIMEOUT_SEC = lumen_limits._env_number("STREAM_CHUNK_TIMEOUT_SEC", 30, min_value=1)
# "Live typing" pattern during streaming (see lumen/typing_pace.py)
# Edits are drawn on a timer (the painter), not when a chunk arrives; the edit interval
# one per chat for both the status ticker and the stream (review 11.11.2026).
# STREAM_EDIT_MIN_INTERVAL_SEC — the shared budget in private chats: the ticker (0.3) uses it
# fits, totaling no more than ~3 edits/sec in one chat.
STREAM_EDIT_MIN_INTERVAL_SEC = lumen_limits._env_number("STREAM_EDIT_MIN_INTERVAL_SEC", 0.3, min_value=0)
# In a group, the same animation consumes the chat quota for several people: budget 1.5–2 s.
STREAM_EDIT_MIN_INTERVAL_GROUP_SEC = lumen_limits._env_number("STREAM_EDIT_MIN_INTERVAL_GROUP_SEC", 1.8, min_value=0)
# Painter frame: Claude appends word by word every ~50-100 ms, while Telegram allows
# more than once per second; 0.55 s is a compromise between smoothness and 429 (private chat).
STREAM_PAINT_TICK_SEC = lumen_limits._env_number("STREAM_PAINT_TICK_SEC", 0.55, min_value=0)
STREAM_PAINT_TICK_GROUP_SEC = lumen_limits._env_number("STREAM_PAINT_TICK_GROUP_SEC", 1.8, min_value=0)
STREAM_TYPING_TICK_SEC = lumen_limits._env_number("STREAM_TYPING_TICK_SEC", 0.5, min_value=0)
# The completion cap is in seconds, not ticks: with 8 ticks, the tail of a long
# the answer arrived in jumps of 300-500 characters (production 11.11.2026: 6201
# characters, max_step=326), while Claude prints a long answer exactly as it types it.
STREAM_TYPING_MAX_CATCHUP_SEC = lumen_limits._env_number("STREAM_TYPING_MAX_CATCHUP_SEC", 20, min_value=1)
# In a group the chat lock is shared: 20 seconds of tail display for one long response
# would delay everyone, so the cap is shorter there.
STREAM_TYPING_MAX_CATCHUP_GROUP_SEC = lumen_limits._env_number("STREAM_TYPING_MAX_CATCHUP_GROUP_SEC", 8, min_value=1)
# A finish-generation step is a pause PLUS an edit: through the relay it costs
# 0.5-0.7 seconds, and
# counting the budget only by sleep would exceed the message deadline
# (review 11.11.2026: 40 ticks × 0.5s = 20s of sleep, about 40s wall-clock).
STREAM_TYPING_STEP_RTT_SEC = lumen_limits._env_number("STREAM_TYPING_STEP_RTT_SEC", 0.7, min_value=0)
# FIRST_CHUNK_TIMEOUT_SEC is half the wait for the first chunk (see
# lumen_model_speed.first_chunk_limit_sec): drop a quickly stalled model early.
# The limit only shortens the wait: whichever of the two timeouts expires first wins.
# 12 s kept "Thinking..." displayed for a stalled head; 5 s is enough for text — slow
# models are already covered by the adaptive floor of EMA×2.5, which acts only as a floor here.
FIRST_CHUNK_TIMEOUT_SEC = lumen_limits._env_number("FIRST_CHUNK_TIMEOUT_SEC", 5, min_value=1)
# While chunks arrive, the stream budget is extended: on 11.11.2026, production cut off
# a 5,700-character response at second 35 (“Route time budget exhausted”), and
# the user saw "Connection interrupted". Keep the ceiling below 60 s; beyond that the relay
# (proxy/proxy.ts) cuts off the upstream itself.
# Upper limit 59: the chat lock cannot be held longer; the default 55 leaves headroom.
STREAM_ROUTE_MAX_SEC = lumen_limits._env_number("STREAM_ROUTE_MAX_SEC", 55, min_value=10, max_value=59)
# Stopping a response with /stop: a feature switch, like the other new layers.
STOP_COMMAND_ENABLED = lumen_limits._env_switch("STOP_COMMAND_ENABLED", True)
# The Stop control is always enabled: a separate reply button does not inflate edits
# the answer and remains available even for a long message.
STOP_BUTTON_ENABLED = True
STREAM_ROUTE_STALL_GRACE_SEC = lumen_limits._env_number("STREAM_ROUTE_STALL_GRACE_SEC", 20, min_value=2)
# Waiting animation in the placeholder before the first chunk: half a second of static "...",
# then a frame every _DOTS_TICK_SEC (within Telegram edit limit).
_DOTS_START_AFTER_SEC = 0.5
_DOTS_TICK_SEC = 0.3
# Text length limit for /tts — without it, the user could send a huge
# text that would trigger a very long Gemini TTS + ffmpeg run for a single request.
TTS_MAX_CHARS = lumen_limits._env_number("TTS_MAX_CHARS", 800, cast=int, min_value=1)
# Cap for a single TTS synthesis. Previously there was none at all: a
# synchronous Gemini call
# went into streaming without a timeout and without http_options on the client, and a stuck Google
# held the chat lock indefinitely (audit 26.09.2026).
TTS_SYNTH_TIMEOUT_SEC = lumen_limits._env_number("TTS_SYNTH_TIMEOUT_SEC", 60, min_value=1)
# A common deadline for all chunks of multi-chunk TTS: a hung synthesis otherwise held
# per-chat lock without a bound (audit D2, 30.09.2026). Worst chunk ~100s (60 synthesis +
# 30 ffmpeg + 10 probe); five typical chunks fit with room to spare.
TTS_TOTAL_BUDGET_SEC = lumen_limits._env_number("TTS_TOTAL_BUDGET_SEC", 240, min_value=30)
# Daily per-user limits (by user_id): total messages, including those through
# Gemini (links/YouTube/media/freshness with search), plus /tts voiceover and images
# /draw. 5, not 3: generation is iterative ("not that, redraw it"), and the stage does not preserve the budget
# digit, while IMAGE_DAILY_LIMIT is lower (audit 09.11.2026).
DAILY_USER_MESSAGE_LIMIT = lumen_limits._env_number("DAILY_USER_MESSAGE_LIMIT", 30, cast=int, min_value=1)
DAILY_USER_GEMINI_LIMIT = lumen_limits._env_number("DAILY_USER_GEMINI_LIMIT", 5, cast=int, min_value=1)
DAILY_USER_TTS_LIMIT = lumen_limits._env_number("DAILY_USER_TTS_LIMIT", 5, cast=int, min_value=1)
DAILY_USER_DRAW_LIMIT = lumen_limits._env_number("DAILY_USER_DRAW_LIMIT", 5, cast=int, min_value=1)


def _parse_gemini_daily_limits(raw: str) -> dict[str, int]:
    """Parses GEMINI_DAILY_LIMITS in "model=limit,model=limit" form (RPD from the AI Studio dashboard; each model has its own). Silently skips garbage."""
    out: dict[str, int] = {}
    for chunk in (raw or "").split(","):
        name, sep, val = chunk.partition("=")
        name = name.strip()
        if not sep or not name:
            continue
        try:
            num = int(val.strip())
        except (TypeError, ValueError):
            continue
        if num >= 1:
            out[name] = num
    return out


# Empty, as before: Gemini has no overall limit, so show only usage.
GEMINI_DAILY_LIMITS: dict[str, int] = _parse_gemini_daily_limits(os.getenv("GEMINI_DAILY_LIMITS", ""))
_PROCESS_START_MONOTONIC = time.monotonic()
# ROUTE_TOTAL_BUDGET_SEC is the overall budget for the ENTIRE route of one message. Without it,
# a cascading failure across many models would stretch one answer to minutes under the chat lock.
ROUTE_TOTAL_BUDGET_SEC = lumen_limits._env_number("ROUTE_TOTAL_BUDGET_SEC", 40, min_value=1)
# MESSAGE_TOTAL_BUDGET_SEC is the ceiling for the entire message (lock + search + route).
# The stages below take min(their timeout, the remainder); otherwise their sum exceeded the budget.
MESSAGE_TOTAL_BUDGET_SEC = lumen_limits._env_number("MESSAGE_TOTAL_BUDGET_SEC", 90, min_value=10)
# HISTORY_SUMMARY_BUDGET_SEC caps history summarization: without it, hung
# calls would hold the chat lock for tens of seconds after the answer was ready.
HISTORY_SUMMARY_BUDGET_SEC = lumen_limits._env_number("HISTORY_SUMMARY_BUDGET_SEC", 30, min_value=1)
# Timeout for one image-provider attempt: 40s was calculated for "model thinking,"
# and an unavailable host hung for exactly that long for each user before switching to the reserve
# (production 09.11.2026: Cloudflare silently dropped container connections,
#     46 s before the image arrived).
IMAGE_ATTEMPT_TIMEOUT_SEC = lumen_limits._env_number("IMAGE_ATTEMPT_TIMEOUT_SEC", 20, min_value=1)
# Translate the non-Latin prompt into English before generation: sana loses Cyrillic
# into '?' (proof 09.11.2026). A translation failure does not break the image: the original is sent.
DRAW_TRANSLATE_TIMEOUT_SEC = lumen_limits._env_number("DRAW_TRANSLATE_TIMEOUT_SEC", 12, min_value=1)
# Space measurement 10.11.2026: a short request to the Munito head takes 6–9 s,
# and pronoun-heavy prompts took 10 s. The preparation cap is 12 s; an 8 s cap
# cut off a real response at 8.3 s, raised TimeoutError and silently fell back to text.
DRAW_PROMPT_PREP_TIMEOUT_SEC = lumen_limits._env_number("DRAW_PROMPT_PREP_TIMEOUT_SEC", 12, min_value=1)
DRAW_CONTEXT_TIMEOUT_SEC = lumen_limits._env_number("DRAW_CONTEXT_TIMEOUT_SEC", 10, min_value=1)
# Global daily image budget: 10,000 free Cloudflare Neurons per day.
# flux-2-klein-4b costs 104 Neurons per 1024x1024 image (~96/day); an edit
# adds about 21 Neurons per input megapixel. Around the 97th generation, Cloudflare
# returns 429 for an exhausted allocation while the person sees "service unavailable"
# (measurement 10.11.2026). Without a counter, every new request would keep hitting
# a provider whose daily allocation is already over.
IMAGE_DAILY_LIMIT = lumen_limits._env_number("IMAGE_DAILY_LIMIT", 80, cast=int, min_value=1)
# Image budget in Neuron: 80 generations × 104.2 = 8336 out of 10,000 free,
# 8300 leaves headroom; an edit weighs 1 + 0.2 per input MP (audit 16.11.2026).
IMAGE_DAILY_NEURONS = lumen_limits._env_number("IMAGE_DAILY_NEURONS", 8300, cast=int, min_value=1)
# An image is the bot's most expensive call in memory and budget. Previously, parallel
# /draw calls from different chats each put up to 30 MB into RAM without a shared limit;
# the semaphore bounds that peak (audit 09.11.2026, same class as MEDIA_GLOBAL_CONCURRENCY).
IMAGE_GLOBAL_CONCURRENCY = lumen_limits._env_number("IMAGE_GLOBAL_CONCURRENCY", 2, min_value=1)
# How long to wait for a generation slot. The queue wait cannot consume the entire
# lumen_limits.DRAW_TOTAL_BUDGET_SEC: the person cancels before the queue reaches their image.
IMAGE_QUEUE_TIMEOUT_SEC = lumen_limits._env_number("IMAGE_QUEUE_TIMEOUT_SEC", 10, min_value=1)
# How long after generation "add a star"/"make it blue" still refers to this
# image: without a window, a weak verb would search for a photo indefinitely (prod 10.11.2026).
DRAW_EDIT_CONTEXT_TTL_SEC = lumen_limits._env_number("DRAW_EDIT_CONTEXT_TTL_SEC", 600, min_value=1)
# Provider pause after its 429/402 FREE_LIMIT: Pollinations returns Retry-After
# ~35s, default 60s with headroom. Without a pause, the next person would repeat the same attempts.
IMAGE_PROVIDER_COOLDOWN_SEC = lumen_limits._env_number("IMAGE_PROVIDER_COOLDOWN_SEC", 60, min_value=1)
# CHAT_LOCK_TIMEOUT_SEC — how long to wait for the chat lock before replying “busy.”
# The downside: while waiting, the user sees silence. Therefore do not keep it above the hardcoded
# user wait while the lock remains protected: work under the lock
# bounded by its own budget and always releases it in try/finally
# (hostile review 27.09.2026: the value 150 s stayed silent for almost 2.5 minutes).
# Only slash commands (/draw, /tts — their handlers are registered
# the general @dp.message handler). Trigger phrases ("draw", "voice") go through
# _handle_message_core UNDER the lock: rendering holds it until lumen_limits.DRAW_TOTAL_BUDGET_SEC,
# speech — until synthesis finishes. This is deliberate (one chat, one task at a time), but
# the second question during a long draw honestly receives "busy" after 45 s.
CHAT_LOCK_TIMEOUT_SEC = lumen_limits._env_number("CHAT_LOCK_TIMEOUT_SEC", 45, min_value=1)
# How many messages from one chat may WAIT for the lock at once. Previously, a hundred
# messages occupied all 100 in-flight slots, and other chats received 503
# (audit 28.10.2026). The fourth and subsequent callers immediately get "busy".
_MAX_CHAT_LOCK_WAITERS = 3
_chat_lock_waiters: dict[int, int] = {}
# Passive group background waits for the lock with a separate counter: it does not reply,
# does not take a place in the people queue and does not receive "busy". Otherwise, replies in
# a busy chat filled the people cap, and an addressed question was rejected (prod 18.11.2026).
_MAX_CHAT_LOCK_BACKGROUND_WAITERS = 20
_chat_lock_background_waiters: dict[int, int] = {}
# INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC — how long main() waits for a graceful
# Wait for fire-and-forget tasks to finish before canceling the rest (Sentry LUMEN-2: the event loop killed them during network calls on redeploy).
INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC = lumen_limits._env_number("INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC", 10, min_value=0)
# Deadline for the graceful HTTP shutdown: uvicorn waits forever for in-flight
# requests by default, and an admin request that hangs pushed the container past
# the platform SIGKILL deadline, so the final state flush never ran.
SHUTDOWN_GRACEFUL_TIMEOUT_SEC = lumen_limits._env_number("SHUTDOWN_GRACEFUL_TIMEOUT_SEC", 15, min_value=1)
# Telegram upload bots are capped at 50 MB; skip oversized quality variants
# before downloading.
TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES = 50 * 1024 * 1024
# TikTok slideshow: up to 35 items, media group: 10 at a time; send the whole post in several calls.
# The chunk size itself lives in lumen_tiktok.TELEGRAM_MEDIA_GROUP_CHUNK (the only
# source of truth; the duplicate here was dead — audit 26.09.2026).
TIKTOK_SLIDESHOW_MAX_ITEMS = 35
# Throttle ffprobe/ffmpeg subprocesses: concurrent media processing can exhaust
#     CPU (measurement 28.08.2026).
# 2 slots, not 4: a live slide holds TWO processes simultaneously in one slot
# (ffprobe + ffmpeg in _probe_and_thumbnail_from_path); otherwise the cap is 8 processes.
# on two Space cores plus a temporary file of up to 50 MB per core (audit 01.11.2026).
TIKTOK_VIDEO_SLIDE_PROBE_CONCURRENCY = lumen_limits._env_number("TIKTOK_VIDEO_SLIDE_PROBE_CONCURRENCY", 2, cast=int, min_value=1)
_tiktok_probe_semaphore = asyncio.Semaphore(TIKTOK_VIDEO_SLIDE_PROBE_CONCURRENCY)
# Slide download limit is 8: 35 slides would otherwise occupy the entire session pool (limit=40) and stall other chats (audit 04.09.2026).
# It only bounds waiting tasks: every slide also holds the shared media slot, so the
# effective parallelism is min(this, MEDIA_GLOBAL_CONCURRENCY) = 2 at defaults (audit 2026-12-12, F6).
TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY = lumen_limits._env_number("TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY", 8, cast=int, min_value=1)
_tiktok_slide_download_semaphore = asyncio.Semaphore(TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY)
# Shared RAM cap per post: 35 slides at 75MB in memory (up to ~2.6GB) crashed
# container for all chats (audit D1, 30.09.2026). An ordinary post weighs up to 50MB.
TIKTOK_SLIDESHOW_MAX_BYTES = lumen_limits._env_number("TIKTOK_SLIDESHOW_MAX_BYTES", 200 * 1024 * 1024, cast=int, min_value=1024 * 1024)

# State/quotas/locks live in lumen/chat_state.py (P2): here only the re-export
# of names (the same objects — tests mutate lumen_chat_state.chat_state/lumen_chat_state.GLOBAL_QUOTA as before).
from lumen import chat_state as lumen_chat_state
from lumen import state_storage as lumen_state_storage

# The simple rate-limit tracker and the clarification-button queue live in
# lumen/limits.py (P2): read scalars from their owning module rather than copying them—
# copy in bot.X would silently diverge from test patches (audit A5-8).

# Initialize clients inside the event-processing loop (fixes RuntimeError).
dp = Dispatcher()

@dp.update.outer_middleware()
async def _inject_app_context(handler, event, data):
    """B3: handlers may declare workflow_data["app_ctx"] instead of importing bot."""
    wf = data.setdefault("workflow_data", {})
    wf["app_ctx"] = lumen_app_context.APP
    return await handler(event, data)


def _poison_command_album(msg: Any) -> None:
    """An album item whose caption is a command is served by that command handler;
    its siblings would otherwise buffer into a second, captionless album turn
    (a paid model answer and a daily-quota slot for an unasked question).
    Uses the same poison as the removed /lang and foreign owner commands."""
    mgid = getattr(msg, "media_group_id", None)
    if not mgid:
        return
    text = (getattr(msg, "text", None) or getattr(msg, "caption", None) or "").strip()
    if not text.startswith("/"):
        return
    lumen_message_core._poison_media_group(mgid, buffered_ids=set(_mg_buffers))


@dp.message.outer_middleware()
async def _trace_inbound_message(handler, event, data):
    """Record every incoming message or command once, before dispatch.

    The answer record alone missed commands and messages that never reached a
    model; the ingress event makes the trace complete without touching routing.
    The write is offloaded: the trace file is on the event loop's critical path
    only through this await, never through a direct blocking call.
    """
    try:
        msg = event
        _poison_command_album(msg)
        chat = getattr(msg, "chat", None)
        if chat is not None:
            text = (getattr(msg, "text", None) or getattr(msg, "caption", None) or "").strip()
            media = ""
            for name in ("photo", "video", "audio", "voice", "document", "sticker", "animation"):
                if getattr(msg, name, None):
                    media = name
                    break
            # A foreign owner-only command leaves no trace record either: the
            # handlers and the core drop it, and ingress must not undo that.
            # An album item is poisoned here too: whether the dispatcher
            # handler or the catch-all gate drops the caption later, the
            # buffered siblings must not be served as a plain album.
            is_foreign = lumen_commands._is_foreign_owner_command(msg)
            if is_foreign or lumen_commands._is_other_bot_owner_command(msg, BOT_USERNAME):
                mgid = getattr(msg, "media_group_id", None)
                if mgid:
                    lumen_message_core._poison_media_group(mgid, buffered_ids=set(_mg_buffers))
            if (text or media) and not is_foreign:
                author_id = lumen_chat_state._message_author_identity(msg)[0]
                await asyncio.to_thread(
                    lumen_devtrace.record_inbound,
                    chat.id,
                    author_id,
                    text,
                    message_id=getattr(msg, "message_id", None),
                    is_group=getattr(chat, "type", None) != ChatType.PRIVATE,
                    command=text.startswith("/"),
                    media=media,
                )
    except Exception:
        # Diagnostics must never cost a message.
        pass
    return await handler(event, data)






from lumen import transport_calls as lumen_transport_calls
from lumen import message_core as lumen_message_core


_PRUNE_SENTINEL = object()

def _json_prune_defaults(val: Any) -> Any:
    # aiogram Default sentinels mean "leave the Bot API default": they cannot be serialized,
    # so such fields are dropped from the payload before it is sent.
    if val.__class__.__name__ == "Default":
        return _PRUNE_SENTINEL
    if isinstance(val, dict):
        out = {}
        for k, v in val.items():
            pruned = _json_prune_defaults(v)
            if pruned is not _PRUNE_SENTINEL:
                out[k] = pruned
        return out
    if isinstance(val, (list, tuple)):
        return [v for v in (_json_prune_defaults(i) for i in val) if v is not _PRUNE_SENTINEL]
    return val

# The shape of chat_state[chat_id] is the ChatState TypedDict in lumen/chat_state.py.

# Buffers for albums/media groups
_mg_buffers: dict[str, list[Message]] = {}
_mg_tasks: dict[str, asyncio.Task] = {}
# There are only a few live media groups (each lives 0.8s); hundreds of distinct mgid values are a flood.
# The cap only prevents task and memory bloat; it does not affect legitimate albums.
_MG_TRACK_CAP = 200

def _mg_evict_if_full() -> None:
    """Evict the oldest media groups above the cap (the task is canceled —
    its messages have already been lost to the flood, so there is nothing to wait for)."""
    while len(_mg_buffers) > _MG_TRACK_CAP:
        oldest = next(iter(_mg_buffers))
        _mg_buffers.pop(oldest, None)
        task = _mg_tasks.pop(oldest, None)
        if task is not None and not task.done():
            task.cancel()

# _inflight_tasks is the shared set of fire-and-forget tasks (Sentry LUMEN-2: the
# event loop killed them during network calls on redeploy); main() drains them on
# shutdown.
_inflight_tasks: set[asyncio.Task] = set()

def _track_inflight_task(task: asyncio.Task) -> asyncio.Task:
    """Registers a fire-and-forget task for graceful shutdown (see the comment
    by _inflight_tasks above). Returns the same task so the call can wrap
    asyncio.create_task(...) directly, without an extra temporary variable.

    done_callback reads the result: otherwise an unhandled failure reaches
    asyncio's default handler and prints a raw traceback outside the sanitizer
    (logging audit 08.12.2026).
    """
    _inflight_tasks.add(task)
    task.add_done_callback(_log_inflight_result)
    return task


def _log_background_task_death(task: asyncio.Task) -> None:
    """A background loop that died must leave a log line.

    The update tasks have one (_log_inflight_result); the long-running loops did
    not, so a dead watchdog or flush task was visible only as a bare traceback
    at exit — and its exception aborted the rest of the shutdown.
    """
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    except Exception:
        return
    if exc is not None:
        log.error(
            "[task] Background task %s died: %s", task.get_name(), type(exc).__name__,
        )


def _log_inflight_result(task: asyncio.Task) -> None:
    _inflight_tasks.discard(task)
    try:
        if task.cancelled():
            log.debug("[task] Cancelled: %s", task.get_name())
            return
        exc = task.exception()
    except asyncio.CancelledError:
        log.debug("[task] Cancelled: %s", task.get_name())
        return
    except Exception:
        return
    if exc is not None:
        # ERROR keeps an unhandled background failure in Sentry, as asyncio's
        # "Task exception was never retrieved" did before. The exception object is
        # sanitized to type + HTTP status so no provider/user text reaches the event.
        try:
            safe = _safe_exception(exc, "Update task")
        except BaseException:
            safe = RuntimeError("Update task failed")
        log.error(
            "[task] Failed: %s",
            task.get_name(),
            exc_info=(type(safe), safe, safe.__traceback__),
        )

# The HTTP layer (app, secret gates, `/`, `/admin_keys`, `/webhook_url`, `/webhook`,
# `/diag`, `/export_state`, `/devtrace`) lives in lumen/admin.py and reaches the bot
# through `import bot` inside its handlers.


# guest_message is a valid Update field from the Bot API (guest mode: changelog and
# the Update section at core.telegram.org/bots/api, verified 2026-09-21).
# Removing this was an AUD-J-001 audit error (check dated 2026-09-19
# is outdated): without this update type, the bot does not receive guest updates.
ALLOWED_UPDATES = ["message", "edited_message", "callback_query", "guest_message"]

# state and quota storage


log.info(
    '[setup] Persistent storage: %s',
    "Upstash Redis" if lumen_config.USE_UPSTASH else f"local file in {lumen_chat_state._STATE_DIR} (ephemeral on HF Spaces, see README)",
)

# Storage is in lumen/state_storage.py + lumen/chat_state.py.

# Throttling for notifying the owner that the Gemini quota is fully exhausted (see
# _handle_message_core) — without it, the same alert would be sent for EVERY
# a message requiring Gemini until the quota recovers (it may take all day).
GEMINI_EXHAUSTED_ALERT_COOLDOWN_SEC = 3600.0


# downloading TikTok
#
# Downloader mechanics — in lumen/tiktok.py, orchestration — in lumen/tiktok_flow.py.
# Nothing TikTok-specific is re-exported here: callers import those modules directly
# (audit 2026-12-12, F10 — the old comment claimed re-exports that never existed).


from lumen import streaming as lumen_streaming

# Text delivery speed is a backend property, not a model property, so measure it directly
# on every stream + EMA (see lumen/typing_pace.py). A new model is calibrated
# learns them from the first answers; nothing needs manual updating.


# Seam for replacing completion sleep: tests/conftest.py patches it, or the suite slows down.
_typing_sleep = asyncio.sleep

# The typing-animation substitution point is intentionally NOT autouse: a no-op would break the edit-sequence assertions.
_dots_sleep = asyncio.sleep


# Mentions depend on BOT_USERNAME, which this module owns; the general triggers
# and reply markers live in lumen/message_parse.py.
def clean_mention(text: str) -> str:
    # Boundaries matter: "@Lumen_helper" and "support@lumen.example" are somebody else's
    # address, not a mention of this bot (review 14.12.2026). An empty username would make
    # the pattern a bare "@" and eat it, so keep the text as is then.
    if not BOT_USERNAME:
        return text.strip()
    return re.sub(rf"(?<!\w)@{re.escape(BOT_USERNAME)}(?!\w)", "", text, flags=re.IGNORECASE).strip()


def message_mentions_bot(message: Message) -> bool:
    # chat None (a raw update without a chat) — there is nowhere to look for mentions; do not crash the update.
    if message.chat is None:
        return False
    if message.chat.type == ChatType.PRIVATE:
         return True
    t = message.text or message.caption or ""
    if BOT_USERNAME and re.search(rf"(?<!\w)@{re.escape(BOT_USERNAME)}(?!\w)", t, re.IGNORECASE):
         return True
    if message.reply_to_message and message.reply_to_message.from_user:
         if message.reply_to_message.from_user.username and message.reply_to_message.from_user.username.lower() == BOT_USERNAME.lower():
              return True
    return False

# bot commands

# /help is an alias for /start: people habitually ask for help this way, and without it
# of the alias, its text was sent to the model (owner decision 11.11.2026). It is not duplicated in the menu.
dp.message.register(lumen_commands.cmd_start, Command("start", "help"))
dp.message.register(lumen_commands.cmd_draw, Command("draw"))
dp.callback_query.register(lumen_commands.handle_draw_more_callback, F.data == "draw:more")
dp.message.register(lumen_commands.chat_locked(lumen_commands.cmd_tts), Command("tts"))
dp.message.register(lumen_commands.chat_locked(lumen_commands.cmd_reset), Command("reset"))
dp.message.register(lumen_commands.cmd_stop, Command("stop"))
dp.message.register(
    lumen_commands.cmd_stop_icon,
    F.text.func(lumen_streaming._is_stop_icon_text),
    F.chat.type == ChatType.PRIVATE,
)
dp.callback_query.register(lumen_commands.handle_stop_callback, F.data.startswith("stop:"))
dp.callback_query.register(lumen_commands.handle_lang_moved_callback, F.data.startswith("lang:"))
dp.message.register(lumen_commands.cmd_settings, Command("settings"))
dp.callback_query.register(lumen_commands.handle_settings_callback, F.data.startswith("settings:"))
dp.message.register(lumen_commands.cmd_logs, Command("logs", ignore_case=True))
dp.message.register(lumen_commands.cmd_stats, Command("stats", ignore_case=True))
dp.message.register(lumen_commands.cmd_selftest, Command("selftest", ignore_case=True))
dp.message.register(lumen_commands.cmd_ban, Command("ban", ignore_case=True))
dp.message.register(lumen_commands.cmd_unban, Command("unban", ignore_case=True))
dp.message.register(lumen_commands.cmd_banlist, Command("banlist", ignore_case=True))
dp.callback_query.register(lumen_commands.handle_pick_callback, F.data.startswith("pick:"))


# automatic model selection (router)
# The route is rebuilt for every message; Gemini is used only for search/links/YouTube because its quota is the tightest.


# Clarification buttons (pick scenarios)
# A question with buttons instead of model guesswork for taste requests without details
# ("recommend a movie"). Options are defined in code (PICK_TABLE in lumen/lang.py); the model
# does not generate options — weak verbs mangle them. No emoji in buttons.
PICK_BUTTONS_ENABLED = lumen_limits._env_switch("PICK_BUTTONS_ENABLED", True)
# PICK_TTL_SEC/MAX_PENDING_PICKS/_pending_picks/_purge/_enforce are in lumen/limits.py,
# imported above next to rate limit (P2); they are used directly here.






# message handling

# Message handling core lives in lumen/message_core.py (P2).

@dp.errors()
async def global_error_handler(event: Any) -> bool:
    # Raw text carries provider and user data, and this record reaches both BOT_LOG_PATH
    # (served by /logs) and Space stdout (review 30.11.2026).
    try:
        safe = _safe_exception(event.exception, "Update error")
        log.error(
            "Global error handler caught exception",
            exc_info=(type(safe), safe, safe.__traceback__),
        )
    except asyncio.CancelledError:
        raise
    except BaseException:
        # A hostile property on the exception object (KeyboardInterrupt from status_code)
        # escaped the sanitizer, the webhook answered 500, and Telegram replayed the same
        # update for hours (review 30.11.2026). Nothing is printed about the cause: the same
        # object may carry user text.
        log.error("Global error handler caught exception")
    return True


def _is_removed_lang_command(text: str | None) -> bool:
    """A typed /lang is a removed command: drop it before it becomes a paid turn."""
    stripped = (text or "").strip()
    if not stripped:
        return False
    head = stripped.lower()
    if head == "/lang":
        return True
    # /lang@AnyBot has no spaces; "/lang hi", "/language" and "/langs" stay ordinary.
    return head.startswith("/lang@") and len(head) > 6 and " " not in head and "\t" not in head


@dp.message()
async def handle_message(message: Message) -> None:
    # The chat marker on every handling line (see _LOG_CHAT); reset in finally —
    # otherwise the value would leak into the next update in the same process.
    token = lumen_log_context._LOG_CHAT.set(f"chat={message.chat.id if message.chat else 0}")
    _author_id = lumen_chat_state._message_author_identity(message)[0]
    utoken = lumen_log_context._LOG_USER.set(f"user={_author_id if _author_id is not None else 0}")
    # The message ceiling is set here: album tasks inherit the context.
    dtoken = lumen_streaming._MSG_DEADLINE.set(time.monotonic() + MESSAGE_TOTAL_BUDGET_SEC)
    # Reset on entry: the value must not leak into the next update.
    ctoken = lumen_streaming._ANSWER_COUNTED.set(False)
    try:
        await _handle_message(message)
    finally:
        lumen_log_context._LOG_CHAT.reset(token)
        lumen_log_context._LOG_USER.reset(utoken)
        lumen_streaming._ANSWER_COUNTED.reset(ctoken)
        lumen_streaming._MSG_DEADLINE.reset(dtoken)


async def _handle_message(message: Message) -> None:
    # The command is unregistered, so it would otherwise reach the model as text: a paid turn
    # in a DM and a passive background record in a group (review A, 09.12.2026).
    if _is_removed_lang_command(getattr(message, "text", None) or getattr(message, "caption", None)):
        # A caption item dropped here must take its already buffered album siblings
        # with it; otherwise they would be served as a plain captionless album.
        mgid = getattr(message, "media_group_id", None)
        if mgid:
            lumen_message_core._poison_media_group(mgid, buffered_ids=set(_mg_buffers))
        return
    # Owner-only commands typed by anyone else are dropped before the ban
    # check, media grouping and any chat-state access: no reply, no model
    # turn, no passive record (owner decision 09.12.2026). The dedicated
    # handlers enforce the same silence for the forms they match.
    if lumen_commands._is_foreign_owner_command(message):
        # Poison the whole album: siblings buffered earlier would otherwise
        # be served as a plain album after the caption item is dropped here.
        mgid = getattr(message, "media_group_id", None)
        if mgid:
            lumen_message_core._poison_media_group(mgid, buffered_ids=set(_mg_buffers))
        return
    # An owner-command head addressed to a different bot cannot match our
    # handlers; as plain text it would only spend a model turn on somebody
    # else's command.
    if lumen_commands._is_other_bot_owner_command(message, BOT_USERNAME):
        # Same album poison as the foreign drop above: a dropped caption
        # must take its buffered siblings with it, whoever sent it.
        mgid = getattr(message, "media_group_id", None)
        if mgid:
            lumen_message_core._poison_media_group(mgid, buffered_ids=set(_mg_buffers))
        return
    # Group upgrade is metadata, not a user turn: copy trace consent before the ban check,
    # media grouping and the chat lock, so a banned author or a busy new chat cannot drop it.
    migrate_to = getattr(message, "migrate_to_chat_id", None)
    migrate_from = getattr(message, "migrate_from_chat_id", None)
    if (migrate_to is not None or migrate_from is not None) and message.chat is not None:
        try:
            if migrate_to is not None:
                await lumen_chat_state._migrate_chat_consent(message.chat.id, int(migrate_to))
            else:
                await lumen_chat_state._migrate_chat_consent(int(migrate_from), message.chat.id)
        except (TypeError, ValueError):
            pass
        return
    # Owner lock: no reply, no group context, no counters —
    # cut off at the earliest point, including media groups and passive background.
    # A message sent on behalf of a chat (channel post, anonymous admin) is authored
    # by that chat, never by Telegram's shared fake from_user: banning the fake id
    # would silence every anonymous admin in every chat (review 09.12.2026). The
    # gate checks both identities a ban can match — the presented sender and, for
    # a forward, the original author — so neither a banned forwarder of an
    # innocent message nor an innocent forwarder of a banned author's text gets
    # through. The ids are the same ones /ban and /banlist store.
    if any(lumen_chat_state._is_banned(uid) for uid in lumen_chat_state._moderation_author_ids(message)):
        return

    if message.media_group_id:
        mgid = message.media_group_id
        _mg_buffers.setdefault(mgid, []).append(message)
        _mg_evict_if_full()
        if mgid not in _mg_tasks or _mg_tasks[mgid].done():
             _mg_tasks[mgid] = _track_inflight_task(asyncio.create_task(lumen_message_core._process_media_group_buffers(mgid)))
        return

    chat_id = message.chat.id if message.chat else 0
    is_private = message.chat.type == ChatType.PRIVATE if message.chat else True
    is_guest = lumen_rich.is_guest_message(message)
    mentioned = message_mentions_bot(message)
    # 'Lumen, ...' is also an address: without this, such a question would go through quiet background
    # and did not get an honest "busy" reply in a busy chat (wake-word 18.11.2026).
    if (
        not mentioned and not is_private and not is_guest
        and message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
        and not getattr(message, "forward_origin", None)
    ):
        mentioned = group_wake_request(message.text or message.caption or "")[0]
    # Always log incoming media: otherwise a silent drop (production 23.09.2026)
    # not diagnose anything at all.
    _in_src = lumen_media._msg_media_source(message)
    if _in_src is not None:
        log.info(
            "[in] media message: chat=%s kind=%s has_text=%s",
            chat_id, type(_in_src).__name__, bool(message.text or message.caption),
        )

    # An unaddressed group is also a chat-touching path: the same lock and deadline,
    # otherwise background wrote history in parallel with the answer (review 17.11.2026).
    # background=True: background work does not reply "busy" and does not take a people queue slot
    # (production 18.11.2026: "Day by day" in the middle of an answer received an
    #     addressed "busy" reply).
    if not is_private and not is_guest and not mentioned:
        await lumen_message_core._run_under_chat_lock(message, lambda: lumen_message_core._handle_message_core(message), background=True)
        return

    # The lock, waiter cap, and message deadline belong in the shared helper so this path,
    # album and guest diverged in their protections (audit 28.10.2026 + 01.11.2026).
    await lumen_message_core._run_under_chat_lock(message, lambda: lumen_message_core._handle_message_core(message))

from lumen import sending as lumen_rich
from lumen import quotas as lumen_quotas

# setWebhook: attempts with exponential backoff starting from a base (audit D4, 30.09.2026).
SETWEBHOOK_MAX_ATTEMPTS = 5
SETWEBHOOK_BACKOFF_SEC = 5.0

# /webhook returns 503 until startup has loaded state: otherwise an update
# arriving during loading creates an empty chat and overwrites the deleted
# history/index (28.10.2026 audit).
_state_ready = True


# Profile locales are the same as for the command menu (the same ISO 639-1 gate, the same "fil"
# outside the list). Keeping only the ten "most popular" languages would leave
# Thai, Urdu, and Zulu with English
# "About," even though command descriptions exist in their languages (verified 11.11.2026).
PROFILE_LANGS: tuple[str, ...] = (lumen_lang.DEFAULT_LANG,) + tuple(COMMAND_LOCALES)

# the STRINGS key -> (Bot method, text argument name)
_PROFILE_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("profile_name", "set_my_name", "name"),
    ("profile_short", "set_my_short_description", "short_description"),
    ("profile_description", "set_my_description", "description"),
)


# Profile field queue: PROFILE_LANGS × 3 fields = 72 calls. Seventy-two calls
# in parallel (as before), they hit flood control: prod 11.11.2026 received
# storm “Flood control exceeded on method 'SetMyName'. Retry in 79522 seconds” with
# 17:44 to 17:47 — and real users' responses broke during those minutes. Therefore the queue
# is sent one call at a time with a pause, and stops at the first failure; do not hammer
# Telegram is not possible; the hourly cycle handles the remainder.
# Second conclusion from the same measurement: repeated writes accumulate the penalty, while a restart
# the Space rewrote every field after deployment. Hence two rules: do not send
# a localized field if the text matches the default (the name “Lumen” is the same
# across all packs: 19 SetMyName calls collapse into one), and compare with
# Telegram before writing: anything already present is not written at all.
_profile_queue: list[tuple[str, dict[str, str]]] = []
_PROFILE_CALL_GAP_SEC = 0.6
_PROFILE_STARTUP_FIELDS = 20
_profile_sleep = asyncio.sleep
# Every set* has a matching get*: reads are barely rate-limited, while repeated writes
# of the same value costs the same limit allowance as the first.
_PROFILE_READ_METHODS = {
    "set_my_name": ("get_my_name", "name"),
    "set_my_short_description": ("get_my_short_description", "short_description"),
    "set_my_description": ("get_my_description", "description"),
}


def _profile_payloads() -> list[tuple[str, dict[str, str]]]:
    payloads: list[tuple[str, dict[str, str]]] = []
    for lang in PROFILE_LANGS:
        where = {} if lang == lumen_lang.DEFAULT_LANG else {"language_code": lang}
        for key, method_name, arg_name in _PROFILE_FIELDS:
            value = _lang_t(lang, key)
            # For a language without its own text, Telegram shows the value for
            # by default: a separate record changes nothing, but consumes the limit.
            if lang != lumen_lang.DEFAULT_LANG and value == _lang_t(lumen_lang.DEFAULT_LANG, key):
                continue
            payloads.append((method_name, {arg_name: value, **where}))
    return payloads


def _profile_field_value(kwargs: dict[str, str]) -> str:
    return next(v for k, v in kwargs.items() if k != "language_code")


async def _profile_pending_payloads() -> list[tuple[str, dict[str, str]]]:
    """Fields Telegram does not yet have. A read error is non-blocking: an extra edit is better than a profile stuck in text from BotFather."""
    pending: list[tuple[str, dict[str, str]]] = []
    for method_name, kwargs in _profile_payloads():
        read = _PROFILE_READ_METHODS.get(method_name)
        method = getattr(lumen_app_context.APP.bot, read[0], None) if read else None
        if method is None:
            pending.append((method_name, kwargs))
            continue
        getter_name, attr = read
        read_kwargs = {"language_code": kwargs["language_code"]} if "language_code" in kwargs else {}
        try:
            got = await lumen_transport._tg_call(method, **read_kwargs, call_timeout=10.0, retries=0)
            current = getattr(got, attr, None)
        except Exception as exc:
            log.info("[webhook] %s read skipped (%s): %s", getter_name, kwargs.get("language_code", lumen_lang.DEFAULT_LANG), type(exc).__name__)
            current = None
        if current != _profile_field_value(kwargs):
            pending.append((method_name, kwargs))
    return pending


async def _register_bot_profile(limit: int | None = None) -> int:
    """The bot profile name and “About” text are set from code, not only through BotFather; otherwise they drift from lumen_lang and are not covered by tests. Nothing is raised: the profile does not affect message reception, so startup must not fail because of it."""
    global _profile_queue
    if lumen_app_context.APP.bot is None:
        log.warning("[webhook] Bot profile skipped: bot instance is not initialized")
        return 0
    if not _profile_queue:
        _profile_queue = await _profile_pending_payloads()
        if not _profile_queue:
            log.info("[webhook] Bot profile already matches lumen/lang.py: nothing to write.")
            return 0

    done = 0
    while _profile_queue and (limit is None or done < limit):
        method_name, kwargs = _profile_queue[0]
        try:
            # retries=0: a 429 is a definite non-delivery and _tg_call gives it one bounded
            # Retry-After retry; other failures are not retried here (profile writes are
            # idempotent and rescheduled on the next startup). R4-03 (audit 26.11.2026): an
            # unknown result is not success either.
            _profile_res = await lumen_transport._tg_call(getattr(lumen_app_context.APP.bot, method_name), **kwargs, call_timeout=15.0, retries=0)
            ok = _profile_res is not None and not lumen_transport._tg_outcome_unknown(_profile_res)
        except Exception as exc:
            # str(exc) here is the only path where the node text could get into the log
            # bypassing _tg_log_text: _tg_call does not raise but returns None/_TG_UNKNOWN,
            # so this is insurance, not a fix for an active leak (round 20).
            log.warning(
                "[webhook] %s failed (%s): %s",
                method_name, kwargs.get("language_code", lumen_lang.DEFAULT_LANG), type(exc).__name__,
            )
            ok = False
        if not ok:
            if not done:
                log.warning("[webhook] Bot profile was not set for any language.")
            log.info("[webhook] Bot profile paused: %d field(s) left for the hourly pass.", len(_profile_queue))
            return done
        _profile_queue.pop(0)
        done += 1
        if _profile_queue:
            await _profile_sleep(_PROFILE_CALL_GAP_SEC)
    if done:
        log.info("[webhook] Bot profile set for %d field(s); %d left.", done, len(_profile_queue))
    return done


async def _recover_quota_before_serving() -> None:
    """One quota recovery attempt right after the startup load.

    A startup read that failed, or a snapshot that is provably absent while chats exist,
    keeps `_quota_load_failed` set, and that flag refuses every non-owner admission until
    the periodic flush runs (up to FLUSH_INTERVAL_SEC later). The owner is exempt, so a
    manual check would not notice. Recovery is idempotent and throttled on its own."""
    if not lumen_chat_state._quota_load_failed:
        return
    try:
        recovered = await lumen_quotas.recover_global_quota_async()
    except Exception as exc:
        # Recovery must not kill startup, but a silent failure would leave the refusal
        # window open with no evidence: its own `except` covers only the storage read,
        # while apply/merge run outside it.
        log.warning("[quota] Startup recovery attempt failed: %s", exc)
        return
    if not recovered:
        # The retry itself already logged why; this is the startup-level state the
        # operator needs, because the bot is about to serve with refusals.
        log.warning(
            '[quota] Startup recovery did not complete: non-owner updates stay refused '
            'until the next retry.'
        )


_HEADLESS_ENDPOINTS_PATCHED = False


def _headless_endpoint() -> tuple[str, int] | None:
    """Loopback-only dev server for eval/headless; never allowed on a Space."""
    if not lumen_limits._env_switch("LUMEN_HEADLESS", False):
        return None
    if os.getenv("SPACE_ID", "").strip() or os.getenv("SPACE_HOST", "").strip():
        raise RuntimeError("LUMEN_HEADLESS is not allowed in production (SPACE_ID/SPACE_HOST is set)")
    from urllib.parse import urlsplit

    loopback = ("127.0.0.1", "localhost")

    def _loopback_url(url: str) -> bool:
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return False
        if port is None or not 1 <= port <= 65535:
            return False
        return parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in loopback

    if not _HEADLESS_ENDPOINTS_PATCHED:
        raise RuntimeError("LUMEN_HEADLESS must be started through eval/headless/bot_entry.py")
    server_url = os.getenv("HEADLESS_SERVER_URL", "").strip()
    if not _loopback_url(server_url):
        raise RuntimeError("HEADLESS_SERVER_URL must be an http(s) loopback URL")
    for name, url in (
        ("TELEGRAM_API_BASE_URL", lumen_transport_calls.TELEGRAM_API_BASE_URL),
        ("MUNITO_BASE_URL", lumen_config.MUNITO_BASE_URL),
    ):
        if not _loopback_url(url):
            raise RuntimeError(f"LUMEN_HEADLESS requires an http(s) loopback {name}")
    host = (os.getenv("LUMEN_HEADLESS_HOST", "") or "127.0.0.1").strip()
    if host not in loopback:
        raise RuntimeError("LUMEN_HEADLESS_HOST must be a loopback address")
    port = int(lumen_limits._env_number("LUMEN_HEADLESS_PORT", 7860, cast=int, min_value=1, max_value=65535))
    return host, port


async def _headless_startup() -> None:
    global _state_ready
    await asyncio.to_thread(lumen_chat_state.load_state_from_disk)
    await _recover_quota_before_serving()
    _state_ready = True
    log.info("Bot startup: headless mode.")
    while True:
        await asyncio.sleep(3600)


async def _webhook_startup() -> None:
    global _state_ready
    # Drop the backlog left from downtime BEFORE loading state and only here. /webhook
    # answers 503 with retry while state loads, and a later setWebhook with
    # drop_pending_updates=True discarded exactly those retries: a person writing
    # during a restart got no answer at all. The owner decision (27.09.2026) to drop
    # the stale backlog stays, but it applies to what was pending before this start.
    # A failed early delete is not fatal: the later setWebhook without dropping then
    # keeps the backlog instead of losing it.
    try:
        await asyncio.wait_for(
            lumen_transport_calls.telegram_api_call(
                "deleteWebhook", {"drop_pending_updates": True}, request_timeout=15.0,
            ),
            timeout=18.0,
        )
        log.info("[webhook] Old webhook/polling cleared with its backlog.")
    except Exception as exc:
        log.warning("[webhook] Early deleteWebhook failed (backlog may be delivered): %s",
                    lumen_errors._exc_struct_label(exc))
    # Synchronous disk read in a thread: otherwise startup blocks /webhook reception.
    await asyncio.to_thread(lumen_chat_state.load_state_from_disk)
    # Before the webhook starts accepting updates, not after the first periodic flush.
    await _recover_quota_before_serving()
    _state_ready = True
    log.info("Bot startup: webhook mode.")
    log.info(
        "[setup] Build=%s storage=%s munito=%s",
        lumen_commands._build_version(),
        "upstash" if lumen_config.USE_UPSTASH else "local",
        bool(lumen_config.MUNITO_API_KEY),
    )
    # On Space, the cap can be overridden by env: without this line, the logs do not show
    # which limit actually works (26.10.2026 analysis).
    log.info(
        "[setup] TikTok limits: post=%.0fMB, slide=%.0fMB, slide concurrency=%d, Telegram upload=%.0fMB",
        TIKTOK_SLIDESHOW_MAX_BYTES / (1024 * 1024),
        lumen_tiktok.TIKTOK_DOWNLOAD_MAX_BYTES / (1024 * 1024),
        TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY,
        TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES / (1024 * 1024),
    )
    lumen_router_config._check_unconfirmed_model_quotas()
    # requests BEFORE Telegram tries to validate availability
    # /webhook when registered through setWebhook.
    await asyncio.sleep(1.5)

    space_host = os.getenv("SPACE_HOST", "").strip()
    if not space_host:
        author = os.getenv("SPACE_AUTHOR_NAME", "silverelixir").lower()
        repo = os.getenv("SPACE_REPO_NAME", "lumen").lower()
        space_host = f"{author}-{repo}.hf.space"
    webhook_url = f"https://{space_host}/webhook"

    log.info("[webhook] Space URL: https://%s", space_host)
    log.info("[webhook] Webhook endpoint: %s", webhook_url)
    # Full secrets are served only by /admin_keys with Bearer BOT_TOKEN; the log gets
    # a boolean presence marker, never a fingerprint or a curl instruction (logging audit 08.12.2026).
    log.info("[webhook] WEBHOOK_SECRET configured: %s", bool(lumen_config.WEBHOOK_SECRET))

    commands = [
        BotCommand(command="start", description=_lang_t(lumen_lang.DEFAULT_LANG, "cmd_desc_start")),
        BotCommand(command="draw", description=_lang_t(lumen_lang.DEFAULT_LANG, "cmd_desc_draw")),
        BotCommand(command="tts", description=_lang_t(lumen_lang.DEFAULT_LANG, "cmd_desc_tts")),
        BotCommand(command="reset", description=_lang_t(lumen_lang.DEFAULT_LANG, "cmd_desc_reset")),
        BotCommand(command="settings", description=_lang_t(lumen_lang.DEFAULT_LANG, "cmd_desc_settings")),
    ]
    # Command descriptions in the client’s language; one language failing does not break the others.
    localized_commands = [
        (
            code,
            [
                BotCommand(command="start", description=_lang_t(code, "cmd_desc_start")),
                BotCommand(command="draw", description=_lang_t(code, "cmd_desc_draw")),
                BotCommand(command="tts", description=_lang_t(code, "cmd_desc_tts")),
                BotCommand(command="reset", description=_lang_t(code, "cmd_desc_reset")),
                BotCommand(command="settings", description=_lang_t(code, "cmd_desc_settings")),
            ],
        )
        for code in COMMAND_LOCALES
    ]

    last_webhook_error: Exception | None = None

    async def try_setup():
        global BOT_USERNAME
        nonlocal last_webhook_error
        try:
            me_data = await lumen_transport_calls.telegram_api_call("getMe", {})
            if isinstance(me_data, dict) and me_data.get("username"):
                BOT_USERNAME = me_data["username"].strip().lstrip("@")
                log.info("[webhook] Dynamically fetched BOT_USERNAME: @%s", BOT_USERNAME)
        except Exception as exc:
            # Round 22: telegram_api_call puts the node description into RuntimeError (and in the network
            # wrapper the body bytes live), so startup logs contain only class names.
            log.warning("[webhook] Failed fetching BOT_USERNAME dynamically, using fallback @%s: %s", BOT_USERNAME, lumen_errors._exc_struct_label(exc))

        # setWebhook uses retries with exponential backoff: without them, a failure left
        # a silent, dead bot (audit D4, 30.09.2026). After exhaustion, propagate RuntimeError
        # so main stops the server and exits with code 1; the platform then restarts the
        # container instead of serving an empty webhook.
        webhook_ok = False
        backoff = SETWEBHOOK_BACKOFF_SEC
        for attempt in range(1, SETWEBHOOK_MAX_ATTEMPTS + 1):
            try:
                await asyncio.wait_for(
                    lumen_transport_calls.telegram_api_call("setWebhook", {
                        "url": webhook_url,
                        "secret_token": lumen_config.WEBHOOK_SECRET,
                        # False: the pre-start backlog was already dropped by the early
                        # deleteWebhook above. Dropping here would also discard updates that
                        # arrived during this startup and were asked to retry (503).
                        "drop_pending_updates": False,
                        "allowed_updates": ALLOWED_UPDATES,
                    }, request_timeout=15.0),
                    timeout=18.0
                )
                webhook_ok = True
                break
            except Exception as exc:
                last_webhook_error = exc
                log.warning(
                    "[webhook] setWebhook attempt %d/%d failed: %s",
                    attempt, SETWEBHOOK_MAX_ATTEMPTS, lumen_errors._exc_struct_label(exc),
                )
                if attempt < SETWEBHOOK_MAX_ATTEMPTS:
                    await asyncio.sleep(backoff)
                    backoff *= 2
        if webhook_ok:
            log.info("[webhook] Webhook registered successfully: %s", webhook_url)
        else:
            # Do not put the secret in the log; the ready-made link lives in /webhook_url (Bearer ADMIN_PANEL_KEY, not query).
            log.warning(
                '[webhook] setWebhook failed after %d attempts — register it manually via: curl -H "Authorization: Bearer <ADMIN_PANEL_KEY>" https://.../webhook_url (get ADMIN_PANEL_KEY via curl -H "Authorization: Bearer <BOT_TOKEN>" .../admin_keys if you don\'t have it handy)',
                SETWEBHOOK_MAX_ATTEMPTS,
            )
            return False

        cmd_payloads = [
            {"commands": [{"command": c.command, "description": c.description} for c in commands]}
        ] + [
            {
                "commands": [{"command": c.command, "description": c.description} for c in cmds],
                "language_code": code,
            }
            for code, cmds in localized_commands
        ]
        # 24 locales sequentially — that is 5-12 s of cold start through the proxy.
        # Register with limited concurrency: the menu does not affect replies,
        # but there is no desire to hit Telegram's flood control.
        _commands_sem = asyncio.Semaphore(4)

        async def _register_commands(cmd_payload: dict) -> None:
            async with _commands_sem:
                await asyncio.wait_for(
                    lumen_transport_calls.telegram_api_call("setMyCommands", cmd_payload, request_timeout=15.0),
                    timeout=18.0,
                )

        results = await asyncio.gather(
            *(_register_commands(payload) for payload in cmd_payloads),
            return_exceptions=True,
        )
        commands_ok = False
        for cmd_payload, result in zip(cmd_payloads, results):
            if isinstance(result, BaseException):
                log.warning("[webhook] setMyCommands failed (%s): %s", cmd_payload.get("language_code", "default"), lumen_errors._exc_struct_label(result))
            else:
                commands_ok = True
        if commands_ok:
            log.info("[webhook] Bot commands set successfully.")
        else:
            log.warning("[webhook] Bot commands were not set for any language.")
        # The profile does not affect message reception, so its failure must not
        # go to main(): any startup error there means the container exits with code 1.
        # At startup, only the first fields: the hourly cycle adds the rest, otherwise
        # 72 consecutive calls hit flood control (production 11.11.2026).
        with contextlib.suppress(Exception):
            await _register_bot_profile(limit=_PROFILE_STARTUP_FIELDS)
        return webhook_ok

    setup_ok = await try_setup()
    if not setup_ok:
        raise RuntimeError("setWebhook failed after retries — refusing to serve a dead webhook") from last_webhook_error
    last_webhook_error = None

    log.info("[webhook] Bot is running in webhook mode. Updates arrive via POST /webhook")
    # Daily model rechecks in the hourly loop: otherwise an expired promotion is visible
    # only after a restart.
    # The day matches the quota day (America/Los_Angeles), not the container's UTC
    # (review 17.11.2026).
    _last_daily_check_date = lumen_state_storage._current_quota_day()
    while True:
        await asyncio.sleep(3600)
        try:
            lumen_limits._cleanup_rate_limit_dict()
            lumen_chat_state._evict_orphan_chat_locks()
            # Profile fields not received at startup or inserted during flood control:
            # the hourly cycle drains the queue slowly, outside the live-answer path.
            await _register_bot_profile()
            # Quota counters — on every hourly tick, not just once a day: without
            # messages, the lazy check in _quota_entry does not fire and /stats lies.
            lumen_quotas._reset_quota_if_new_day()
            today = lumen_state_storage._current_quota_day()
            if today != _last_daily_check_date:
                _last_daily_check_date = today
                lumen_router_config._check_unconfirmed_model_quotas()
        except Exception as exc:
            # A failed tick does not kill the loop: otherwise cleanup and quotas would stall forever.
            safe = _safe_exception(exc, "Hourly maintenance tick failed")
            log.error(
                "[webhook] Hourly maintenance tick failed, next tick in an hour:",
                exc_info=(RuntimeError, safe, exc.__traceback__),
            )

def _run_bounded_blocking(target: Any, timeout_sec: float, *, name: str) -> bool:
    """Run one blocking finalizer in a daemon thread and wait at most timeout_sec.

    asyncio.to_thread uses the default executor, and asyncio.run() joins its
    threads when the loop closes: a final flush stuck on a dead storage backend
    kept the process alive past the platform's kill deadline, and every chat
    written after that point was lost on the restart. A daemon thread cannot
    hold the interpreter open, so the shutdown stays inside its budget; the
    snapshots already written stay durable (each one is written atomically).
    """
    done = threading.Event()

    def _runner() -> None:
        try:
            target()
        except Exception as exc:
            log.warning("[shutdown] %s failed: %s", name, type(exc).__name__)
        finally:
            done.set()

    thread = threading.Thread(target=_runner, name=name, daemon=True)
    thread.start()
    if done.wait(timeout_sec):
        return True
    log.warning("[shutdown] %s exceeded %.0fs; abandoning the remainder.", name, timeout_sec)
    return False


async def _drain_inflight_tasks() -> None:
    """Gives background update tasks a chance to finish cleanly during shutdown
    (LUMEN-2: the loop killed them in the middle of network calls during a
    redeploy). Any that do not finish are cancelled, and cancellation is awaited."""
    pending = [t for t in _inflight_tasks if not t.done()]
    if not pending:
        return
    log.info('[shutdown] Waiting up to %.0fs for %d in-flight update task(s) to finish.', INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC, len(pending))
    _done, still_pending = await asyncio.wait(pending, timeout=INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC)
    if still_pending:
        log.warning('[shutdown] %d in-flight task(s) did not finish in time, cancelling.', len(still_pending))
        for t in still_pending:
            t.cancel()
        # Bounded wait: a cancelled task can still run its own cleanup (Telegram
        # calls with a 45 s budget each), and waiting for that cleanup kept the
        # shutdown - and with it the final state flush - waiting for minutes.
        # asyncio.wait only stops waiting; it cancels nothing.
        _done, unfinished = await asyncio.wait(
            still_pending, timeout=INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC,
        )
        if unfinished:
            log.warning(
                '[shutdown] %d task(s) still cleaning up after the cancel; not waiting for them.',
                len(unfinished),
            )

def _require_bot_token() -> str:
    # An empty token previously died inside Bot() with TokenValidationError and caused restarts:
    # exit immediately with a clear reason.
    if not lumen_config.BOT_TOKEN:
        log.error("[setup] BOT_TOKEN is empty — set BOT_TOKEN or TELEGRAM_BOT_TOKEN and restart.")
        raise SystemExit(1)
    return lumen_config.BOT_TOKEN


@contextlib.contextmanager
def _capture_signals_gracefully(server: Any):
    """SIGTERM/SIGINT: uvicorn re-raises the signal after
    serve() by default, so finally with the final state flush does not run
    (audit 28.10.2026). Intercept the signal and only ask the server to exit."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    original = {}

    def _stop(signum, frame):
        server.should_exit = True

    signals = [signal.SIGINT, signal.SIGTERM]
    if _HEADLESS_ENDPOINTS_PATCHED and hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)
    for sig in signals:
        with contextlib.suppress(Exception):
            original[sig] = signal.signal(sig, _stop)
    try:
        yield
    finally:
        for sig, handler in original.items():
            with contextlib.suppress(Exception):
                signal.signal(sig, handler)


async def main() -> None:
    global _state_ready

    _require_bot_token()
    headless = _headless_endpoint()

    # A session with forced IPv4 and timeouts for HF Space. The aiogram head —
    # only a healthy relay without a body limit (otherwise the video fails at 4.5 MB).
    if headless is not None:
        lumen_transport_calls._media_base_url = lumen_transport_calls.TELEGRAM_API_BASE_URL
    else:
        lumen_transport_calls._media_base_url = await lumen_transport_calls._choose_telegram_media_base() or lumen_transport_calls.TELEGRAM_API_BASE_URL
    log.info("[telegram] Media relay in use: %s", lumen_transport_calls._proxy_host(lumen_transport_calls._media_base_url) or "direct")
    if lumen_transport_calls._media_base_url != "https://api.telegram.org":
        api_server = TelegramAPIServer.from_base(lumen_transport_calls._media_base_url)
        sess = lumen_telegram_transport.IPv4AiohttpSession(
            api=api_server,
            proxy_secret=lumen_config.LUMEN_PROXY_SECRET,
            proxy_base_urls=lumen_transport_calls._valid_proxy_scopes(lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES),
        )
    else:
        sess = lumen_telegram_transport.IPv4AiohttpSession(
            proxy_secret=lumen_config.LUMEN_PROXY_SECRET,
            proxy_base_urls=lumen_transport_calls._valid_proxy_scopes(lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES),
        )
    lumen_app_context.APP.bot = Bot(token=lumen_config.BOT_TOKEN, session=sess)
    # v1beta: system_instruction (“Developer instruction”) and response_modalities
    # on v1 respond "not enabled for api version v1" (prod 17.11.2026).
    lumen_app_context.APP.client = genai.Client(
        api_key=lumen_config.GEMINI_API_KEY,
        http_options=types.HttpOptions(api_version="v1beta"),
    )

    _state_ready = False

    async def _startup_task() -> None:
        try:
            if headless is not None:
                await _headless_startup()
            else:
                await _webhook_startup()
        except SystemExit as exc:
            raise RuntimeError(f"Webhook startup exited with code {exc.code}") from exc

    startup_task = asyncio.create_task(_startup_task(), name="webhook_startup")
    flush_task = asyncio.create_task(lumen_chat_state._flush_dirty_state(), name="state_flush")
    flush_task.add_done_callback(_log_background_task_death)
    media_watchdog = asyncio.create_task(lumen_transport_calls._telegram_media_relay_watchdog(), name="media_relay_watchdog")
    media_watchdog.add_done_callback(_log_background_task_death)
    bind_host, bind_port = headless if headless is not None else ("0.0.0.0", 7860)
    srv_config = uvicorn.Config(
        # log_level=None: uvicorn itself enables uvicorn.access at any level
        # back to INFO and overrides suppression in _setup_logging — health-check
        # GET / was logged once a minute (production 27.10.2026).
        app=lumen_admin.app, host=bind_host, port=bind_port, log_level=None, loop="asyncio", log_config=None,
        # Without a deadline the server waits forever for in-flight requests:
        # an admin request that hangs pushed the container past the platform
        # SIGKILL deadline, and the final state flush never ran.
        timeout_graceful_shutdown=SHUTDOWN_GRACEFUL_TIMEOUT_SEC,
    )
    server = uvicorn.Server(srv_config)
    # Do not let uvicorn re-raise SIGTERM after serve(): otherwise the final
    # state reset and session closure are not performed.
    server.capture_signals = lambda: _capture_signals_gracefully(server)
    startup_error_logged: BaseException | None = None
    unhandled_startup_error: BaseException | None = None
    try:
        serve_task = asyncio.create_task(server.serve(), name="uvicorn_serve")
        done, _pending = await asyncio.wait(
            {startup_task, serve_task}, return_when=asyncio.FIRST_COMPLETED,
        )
        # Startup is infinite (the hourly loop is at the end): if it ended, it crashed.
        # A failure was previously silent (await only in finally); the process kept serving
        # /webhook that Telegram did not call (audit D4, 30.09.2026).
        if startup_task in done and not startup_task.cancelled():
            exc = startup_task.exception()
            if exc is not None:
                startup_error_logged = exc
                safe_exc = _safe_startup_exception(exc)
                log.error(
                    "[webhook] Startup failed, stopping the server: %s", safe_exc,
                    exc_info=(RuntimeError, safe_exc, safe_exc.__traceback__),
                )
                server.should_exit = True
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await serve_task
                raise SystemExit(1) from exc
        # The server crashed first (port occupied, uvicorn failure): without this branch
        # the exception was lost and the process silently exited with code 0.
        if serve_task in done and not serve_task.cancelled():
            exc = serve_task.exception()
            if exc is not None:
                log.error("[serve] HTTP server failed, stopping: %s", exc)
                raise SystemExit(1) from exc
            if getattr(server, "should_exit", False):
                log.info("[serve] HTTP server stopped gracefully")
            else:
                log.error("[serve] HTTP server exited unexpectedly, stopping")
                raise SystemExit(1)
    finally:
        startup_task.cancel()
        flush_task.cancel()
        media_watchdog.cancel()
        with contextlib.suppress(BaseException):
             await startup_task
        if startup_task.done() and not startup_task.cancelled():
            pending_startup_error = startup_task.exception()
            if pending_startup_error is not None and pending_startup_error is not startup_error_logged:
                safe_exc = _safe_startup_exception(pending_startup_error)
                log.error(
                    "[webhook] Startup failed during shutdown: %s", safe_exc,
                    exc_info=(RuntimeError, safe_exc, safe_exc.__traceback__),
                )
                unhandled_startup_error = pending_startup_error
        # Round 11 (Sentry panel): BaseException also suppressed CancelledError — hard cancellation
        # was lost, and the flush task remained hanging. We keep the wait limit.
        # The wait is limited: the cancellation loop in _flush_dirty_state holds the task until
        # the end of the deletion gather (10 s per request), and without the limit the final flush
        # did not manage to start before SIGKILL, specifically with degraded storage
        # (review 30.11.2026, round 10).
        with contextlib.suppress(BaseException):
             await asyncio.wait_for(flush_task, 5.0)
        # A watchdog that died with an exception must not abort the shutdown:
        # the drain, the final flush and the session close all come after it, and
        # the state they write is the last copy of the chats.
        with contextlib.suppress(asyncio.CancelledError, Exception):
             await media_watchdog
        # Give unfinished updates a chance to finish BEFORE resetting state/closing sessions (otherwise chat_state edits were lost and the connection dropped — LUMEN-2).
        await _drain_inflight_tasks()
        # The final synchronous flush — do not wait for the next periodic
        # flush (once per FLUSH_INTERVAL_SEC); otherwise the latest changes between
        # the final tick and process shutdown would be lost on restart.
        # Flags live canonically in lumen_chat_state (P2): the sets are shared by object.
        # Read bool flags from the module because bot bindings became stale after extraction.
        # Synchronous write in a thread: the loop is already draining tasks, so it cannot hang.
        # Startup loading may have partially failed: we preserve the chats (this
        # sole copy of new messages), while the index and quota internally
        # are skipped so deleted data is not overwritten (audit A5-2).
        if lumen_chat_state._dirty_chat_ids or lumen_chat_state._index_dirty or lumen_chat_state._pending_chat_deletions:
            _run_bounded_blocking(lumen_chat_state._flush_state_now, 15.0, name="final_state_flush")
        if lumen_chat_state._quota_load_failed:
            # Storage may have recovered while the bot ran. Without one attempt the final save
            # refuses outright and every mutation made during the outage is lost: a new ban
            # comes back after the restart. The throttle is bypassed because this is the last
            # chance to merge; a failure only costs the usual warning.
            try:
                lumen_quotas._quota_retry_last_ts = 0.0
                # The async recovery reads in a worker thread and applies and merges on the
                # event loop, so the final save below cannot run against a half-merged dict.
                await asyncio.wait_for(
                    lumen_quotas.recover_global_quota_async(), timeout=10.0,
                )
            except Exception as exc:
                log.warning("[quota] Shutdown recovery attempt failed: %s", type(exc).__name__)
        if lumen_chat_state._quota_dirty:
            _run_bounded_blocking(lumen_chat_state.save_global_quota, 10.0, name="final_quota_save")
        await lumen_transport_calls._close_sessions()

    if unhandled_startup_error is not None:
        raise SystemExit(1) from unhandled_startup_error

if __name__ == "__main__":
    asyncio.run(main())

