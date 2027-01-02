"""Always-on JSONL trace of requests and responses for debugging, with a per-chat opt-out."""
from __future__ import annotations

import functools
import hashlib
import hmac
import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("bot")

# Schema version. v2 adds hashed identities, an event id and inbound events;
# readers must keep accepting v1 records without these fields.
_TRACE_VERSION = 2
_DEFAULT_MAX_BYTES = 20 * 1024 * 1024
_BACKUPS = 3
TAIL_HARD_CAP = 1000
# The tail is read from the end of the file: reading the whole file set (four
# files of up to 20 MB) put tens of megabytes of text into memory to return a
# few hundred records.
TAIL_READ_MAX_BYTES = 5 * 1024 * 1024
_USER_CLIP = 2000
_REPLY_CLIP = 4000
_CTX_TAIL_LINES = 3
_CTX_CLIP = 500
_ERROR_CLIP = 500
_WRITE_ERROR_LOG_INTERVAL_SEC = 60.0
_last_write_error_log_ts = -1e9
# The writer's canonical ts form: isoformat() of an aware UTC datetime.
_CANONICAL_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{6})?\+00:00$")
_ADOPT_CEILING = datetime.max.replace(tzinfo=timezone.utc)
_FUTURE_HORIZON = timedelta(days=1)
_MAX_RECORD_DEPTH = 50
_FILE_LOCK = threading.Lock()
_last_written_ts: datetime | None = None
_last_written_path: str | None = None
_defer_log_last_ts = -1e9
_clock_anomaly_last_ts = -1e9
_cursor_ahead_last_ts = -1e9
_holdback_last_ts = -1e9

# Real usernames are not stored. Handles inside chat text are folded into
# "@user"; the numeric ids are kept only as salted hashes for correlation.
_HANDLE_RE = re.compile(r"@\w{4,}")
_TME_DOMAIN = r"(?:t\.me|telegram\.me|telegram\.dog)\.?(?::\d+)?"
_TG_RESOLVE_RE = re.compile(
    r"(?i)(tg://resolve\?(?:[^#\s]*&)?domain=)([A-Za-z][A-Za-z0-9_]{3,})"
)
_TG_JOIN_RE = re.compile(r"(?i)(tg://join\?(?:[^#\s]*&)?invite=)([A-Za-z0-9_-]+)")
_TME_USER_RE = re.compile(
    rf"(?i)((?:https?://)?(?:www\.)?{_TME_DOMAIN}/(?:s/)?)([A-Za-z][A-Za-z0-9_]{{3,}})"
)
_TME_CHAT_RE = re.compile(rf"(?i)((?:https?://)?(?:www\.)?{_TME_DOMAIN}/c/)(\d+)")
_TME_INVITE_RE = re.compile(
    rf"(?i)((?:https?://)?(?:www\.)?{_TME_DOMAIN}/(?:joinchat/|\+))([A-Za-z0-9_-]+)"
)
# Invisible chars inside a handle/secret (and the fullwidth ＠) must not
# defeat the fold: normalize them away before matching. The set mirrors the
# repository-wide snippet invisible set (lumen/search.py).
_INVISIBLE_CHARS = frozenset(
    chr(cp)
    for lo, hi in (
        (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x180E, 0x180E),
        (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0xFFF9, 0xFFFB),
        (0xFE00, 0xFE0F), (0x115F, 0x1160), (0x3164, 0x3164), (0xFFA0, 0xFFA0),
        (0xFEFF, 0xFEFF), (0xE0000, 0xE007F), (0xE0100, 0xE01EF),
        (0x0600, 0x0605), (0x06DD, 0x06DD), (0x070F, 0x070F), (0x0890, 0x0891),
        (0x08E2, 0x08E2), (0x180B, 0x180D), (0x20D0, 0x20F0), (0x110BD, 0x110BD),
        (0x110CD, 0x110CD), (0x13430, 0x1343F), (0x1BCA0, 0x1BCA3),
        (0x1D173, 0x1D17A), (0x0000, 0x0008), (0x000B, 0x000C), (0x000E, 0x001F),
        (0x007F, 0x009F), (0x17B4, 0x17B5), (0x180F, 0x180F), (0x2028, 0x2029),
        (0x2800, 0x2800), (0xFFF0, 0xFFF8), (0xE0080, 0xE0FFF),
    )
    for cp in range(lo, hi + 1))
_SCRUB_TRANSLATE = str.maketrans(
    {"＠": "@", **{char: None for char in _INVISIBLE_CHARS}})
_EMAIL_LOCAL_PUNCT = frozenset("._%+-'")
_EMAIL_DOMAIN_PUNCT = frozenset(".-")


def _is_email_local_char(char: str) -> bool:
    # Combining marks belong to the preceding letter (e.g. a decomposed local part).
    return (char.isalnum() or char in _EMAIL_LOCAL_PUNCT
            or unicodedata.category(char) in ("Mn", "Me"))


def _is_email_domain_char(char: str) -> bool:
    return char.isalnum() or char in _EMAIL_DOMAIN_PUNCT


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


def _normalize_scrub_text(text: str) -> str:
    return unicodedata.normalize("NFKC", (text or "").translate(_SCRUB_TRANSLATE))


def _quoted_email_local_start(text: str, at: int) -> int | None:
    """Start index of a quoted local part ending right before @, else None."""
    if at < 3 or text[at - 1] != '"':
        return None
    k = at - 2
    slashes = 0
    while k >= 0 and text[k] == "\\":
        slashes += 1
        k -= 1
    if slashes % 2:
        return None
    floor = max(0, at - 258)
    j = at - 2
    while j >= floor:
        if text[j] == '"':
            bs = 0
            k = j - 1
            while k >= 0 and text[k] == "\\":
                bs += 1
                k -= 1
            if bs % 2 == 0:
                return j if j < at - 2 else None
        j -= 1
    return None


def _is_idn_domain_label(label: str) -> bool:
    """A single internationalized domain label (an IDN TLD in A- or U-form)."""
    if not label or "." in label:
        return False
    if label.startswith("xn--"):
        return (
            len(label) > 4
            and label[-1].isalnum()
            and label[4:].replace("-", "").isalnum()
        )
    if label.isascii():
        return False
    try:
        encoded = label.encode("idna")
    except (UnicodeError, ValueError):
        return False
    return encoded.startswith(b"xn--")


def _fold_emails(text: str) -> str:
    # Linear scan instead of a regex: the email pattern backtracks
    # quadratically on long dotted runs (with or without "@"), while a
    # single left-to-right pass stays linear in the text length.
    if "@" not in text:
        return text
    out: list[tuple[int, int, str, bool]] = []
    i = 0
    n = len(text)
    while i < n:
        at = text.find("@", i)
        if at < 0:
            if i < n:
                out.append((i, n, text[i:], True))
            break
        lo = _quoted_email_local_start(text, at)
        if lo is None:
            lo = at
            while lo > 0 and _is_email_local_char(text[lo - 1]):
                lo -= 1
        hi = at + 1
        while hi < n and _is_email_domain_char(text[hi]):
            hi += 1
        # The fold ends at the alpha run after the rightmost usable dot:
        # trailing punctuation ("a@b.com.", "a@b.com-foo") stays outside,
        # matching the old regex behavior on sentence-final emails. The run
        # may contain non-ASCII letters from a composing mark in the TLD:
        # validate it on its NFD Mn-stripped core instead of raw isascii.
        fold_end = None
        for dot in range(hi - 1, at + 1, -1):
            if text[dot] != ".":
                continue
            run_end = dot + 1
            is_punycode = text.startswith("xn--", dot + 1, hi)
            if is_punycode:
                # A punycode TLD is letters/digits/hyphens (xn--p1ai), unlike the
                # trailing punctuation rule that keeps "-foo" after a normal TLD.
                while run_end < hi and (text[run_end].isalnum() or text[run_end] == "-"):
                    run_end += 1
                label = text[dot + 1:run_end]
                valid_tld = (
                    len(label) > 4 and label[-1].isalnum()
                    and label[4:].replace("-", "").isalnum()
                )
            else:
                while run_end < hi and text[run_end].isalpha():
                    run_end += 1
                tld_core = "".join(
                    char for char in unicodedata.normalize("NFD", text[dot + 1:run_end])
                    if unicodedata.category(char) not in ("Mn", "Me"))
                valid_tld = len(tld_core) >= 2 and tld_core.isalpha()
            if valid_tld and dot > at + 1:
                fold_end = run_end
                break
        if fold_end is None:
            # A domain without a dot is an IDN TLD in its single-label form
            # ("user@xn--p1ai" and its Unicode IDN form): the dot search above never sees a
            # separator, so the whole address reached the trace in clear text.
            label = text[at + 1:hi]
            trailing_dot = label.endswith(".")
            if trailing_dot:
                label = label[:-1]
            if _is_idn_domain_label(label):
                fold_end = hi - 1 if trailing_dot else hi
        if fold_end is None and text.startswith("[", at + 1):
            # RFC 5321 address literal ("user@[127.0.0.1]",
            # "user@[IPv6:2001:db8::1]"): the domain scan stops at "[", so
            # without this branch the local part reached the trace in clear text.
            close = text.find("]", at + 2)
            if close > at + 2:
                fold_end = close + 1
        if lo < at and fold_end is not None:
            if lo < i:
                # A quoted local part can contain an earlier "@" that was already
                # emitted (possibly as an earlier <email> replacement). Trim output
                # back to source offset lo using source spans, not character counts.
                while out and out[-1][0] >= lo:
                    out.pop()
                if out and out[-1][1] > lo:
                    s_lo, _s_end, s_text, s_plain = out[-1]
                    keep = s_text[:max(0, lo - s_lo)] if s_plain else ""
                    if keep:
                        out[-1] = (s_lo, lo, keep, True)
                    else:
                        out.pop()
            elif lo > i:
                out.append((i, lo, text[i:lo], True))
            out.append((lo, fold_end, "<email>", False))
            i = fold_end
        else:
            out.append((i, at + 1, text[i:at + 1], True))
            i = at + 1
    return "".join(part for _start, _end, part, _plain in out)


def _scrub_pii(text: str) -> str:
    text = _normalize_scrub_text(text)
    text = _fold_emails(text)
    text = _HANDLE_RE.sub("@user", text)
    text = _TME_CHAT_RE.sub(r"\1<chat>", text)
    text = _TME_INVITE_RE.sub(r"\1<invite>", text)
    text = _TME_USER_RE.sub(r"\1<user>", text)
    text = _TG_RESOLVE_RE.sub(r"\1<user>", text)
    text = _TG_JOIN_RE.sub(r"\1<invite>", text)
    # Second fold: a handle rewrite can complete an email shape that the
    # first pass could not match (underscore domain head folded to @user).
    return _fold_emails(text)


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


_secrets_cache: tuple[str, ...] | None = None
_secrets_cache_at = 0.0
_secrets_cache_getter = None


def _current_secrets() -> tuple[str, ...]:
    # Lazy import: bot imports this module, and the top level would create a cycle.
    # Cached for a few seconds keyed by the getter identity: export scrubs
    # thousands of leaves and must not rebuild the secret tuple (env scan +
    # sort) per leaf; a getter swap (tests) invalidates immediately.
    global _secrets_cache, _secrets_cache_at, _secrets_cache_getter
    try:
        import bot as _bot
        getter = getattr(_bot, "_current_log_secrets", None)
    except Exception:
        return ()
    if not callable(getter):
        return ()
    mono = time.monotonic()
    if _secrets_cache is not None and _secrets_cache_getter is getter \
            and mono - _secrets_cache_at < 5:
        return _secrets_cache
    result = tuple(getter())
    _secrets_cache = result
    _secrets_cache_at = mono
    _secrets_cache_getter = getter
    return result


def _replace_mn_multi(text: str, needles: list[str]) -> str:
    # Match on an Mn/Me-stripped shadow and map spans back: a secret split
    # by combining marks (which the invisible set does not strip, and which
    # must not be stripped from legitimate text) still redacts. The shadow
    # is built once via NFD decomposition (marks NFKC composed into a
    # precomposed letter are decomposed and dropped again here), and every
    # needle's spans are spliced in a single pass over the original shadow,
    # so inserted markers are never rescanned. A needle contained in the
    # marker itself is skipped entirely.
    needles = [needle for needle in dict.fromkeys(needles)
               if needle and needle not in "<REDACTED>"]
    if not needles or not text:
        return text
    spans: list[tuple[int, int]] = []
    if text.isascii() and all(needle.isascii() for needle in needles):
        for needle in needles:
            start = 0
            while True:
                at = text.find(needle, start)
                if at < 0:
                    break
                spans.append((at, at + len(needle)))
                start = at + len(needle)
    else:
        shadow_chars: list[str] = []
        index: list[int] = []
        for pos, char in enumerate(text):
            for decomposed in unicodedata.normalize("NFD", char):
                if unicodedata.category(decomposed) in ("Mn", "Me"):
                    continue
                shadow_chars.append(decomposed)
                index.append(pos)
        shadow = "".join(shadow_chars)
        for needle in needles:
            start = 0
            while True:
                at = shadow.find(needle, start)
                if at < 0:
                    break
                spans.append((index[at], index[at + len(needle) - 1] + 1))
                start = at + len(needle)
    if not spans:
        return text
    spans.sort()
    out: list[str] = []
    last = 0
    for lo, hi in spans:
        if lo < last:
            continue  # overlapping span via multi-char decomposition of one char
        out.append(text[last:lo])
        out.append("<REDACTED>")
        last = hi
    out.append(text[last:])
    return "".join(out)


def _scrub(text: str) -> str:
    # Normalize first: a secret split by invisible chars must be glued back
    # together before replacement, or the normalize would reassemble it.
    text = _normalize_scrub_text(text)
    stripped_needles: list[str] = []
    for secret in _current_secrets():
        if not secret:
            continue
        # A secret configured in a non-normalized spelling (fullwidth, split
        # by an invisible) no longer matches the normalized text as-is. The
        # normalized form must stay at the minimum secret length (config
        # _MIN_SECRET_LEN) or it would redact ordinary short strings.
        for form in (secret, _normalize_scrub_text(secret)):
            if len(form) >= 4:
                text = text.replace(form, "<REDACTED>")
        stripped = "".join(
            char for char in unicodedata.normalize("NFD", _normalize_scrub_text(secret))
            if unicodedata.category(char) not in ("Mn", "Me"))
        if len(stripped) >= 4:
            stripped_needles.append(stripped)
    text = _replace_mn_multi(text, stripped_needles)
    return _scrub_pii(text)


def _canonical_ts(value: object) -> datetime | None:
    """Parsed ts only in the writer's canonical UTC form, else None."""
    if not isinstance(value, str) or not _CANONICAL_TS_RE.match(value):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _scan_last_ts(path: Path) -> datetime | None:
    # Last canonical ts in file order, scanning the final 1 MiB window of
    # each candidate newest-first. Segments split on the same bytes the
    # readers use (\r\n|\r|\n): str.splitlines() would also cut at raw
    # U+0085/U+2028/U+2029 inside writer text and miss the record entirely.
    # The file has a sole writer, so its last stamp is adopted even when the
    # wall clock stepped back by days (the export gate merely defers those
    # stamps until the wall clock passes them); only a stamp at the datetime
    # ceiling is refused, where +1us would overflow and stall every append.
    # The bounded window keeps _FILE_LOCK hold time finite on junk tails: a
    # legit tail always has its canonical stamp in the last window, and at
    # most 20000 trailing segments are examined per candidate.
    candidates = [path] + [Path(str(path) + f".{index}") for index in range(1, _BACKUPS + 1)]
    for candidate in candidates:
        try:
            size = candidate.stat().st_size
            start = max(0, size - (1 << 20))
            with open(candidate, "rb") as f:
                f.seek(start)
                chunk = f.read()
        except OSError:
            continue
        segments = re.split(rb"\r\n|\r|\n", chunk)
        examined = 0
        for index in range(len(segments) - 1, -1, -1):
            if start > 0 and index == 0:
                continue  # window may start mid-line; that fragment is not a record
            examined += 1
            if examined > 20000:
                break
            raw_segment = segments[index]
            try:
                line = raw_segment.decode("utf-8")
            except UnicodeDecodeError:
                continue
            try:
                item = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(item, dict):
                ts = _canonical_ts(item.get("ts"))
                if ts is not None and ts < _ADOPT_CEILING:
                    return ts
    return None


def _next_writer_ts(path: Path) -> datetime:
    # Caller holds _FILE_LOCK. A wall-clock step back must never emit a ts at
    # or below the previous record's: the backup cursor is the last exported
    # ts, and a repeated/backwards ts would be filtered out forever.
    global _last_written_ts, _last_written_path, _clock_anomaly_last_ts
    if _last_written_path != str(path):
        _last_written_ts = _scan_last_ts(path)
        _last_written_path = str(path)
    now = datetime.now(timezone.utc)
    if _last_written_ts is not None and now <= _last_written_ts:
        try:
            now = _last_written_ts + timedelta(microseconds=1)
        except OverflowError:
            now = _last_written_ts
    try:
        horizon = datetime.now(timezone.utc) + _FUTURE_HORIZON
    except OverflowError:
        horizon = _ADOPT_CEILING
    if now > horizon:
        mono = time.monotonic()
        if mono - _clock_anomaly_last_ts >= _WRITE_ERROR_LOG_INTERVAL_SEC:
            _clock_anomaly_last_ts = mono
            log.warning("[devtrace] clock anomaly: emitting ts far ahead of the wall clock")
    _last_written_ts = now
    return now


def _record_usable(item: dict) -> bool:
    # Endpoint-serializable shape only: exact JSON types (a dict subclass
    # lying about keys()/values() is unusable, as is any other exotic type),
    # bounded depth (writer records are flat), UTF-8-encodable strings (no
    # lone surrogates), finite floats, and a total-step budget so cyclic or
    # exponentially-shared structures terminate as False instead of hanging.
    stack: list[tuple[object, int]] = [(item, 0)]
    steps = 0
    volume = 0
    nodes_seen = 0
    while stack:
        steps += 1
        if steps > 20000:
            return False
        value, depth = stack.pop()
        if depth > _MAX_RECORD_DEPTH:
            return False
        value_type = type(value)
        if value_type is str:
            # Shared references count per occurrence: dumps would expand
            # them, so the total string volume is budgeted here, before it.
            volume += len(value)
            if volume > 65536:
                return False
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                return False
        elif value_type is float:
            if not math.isfinite(value):
                return False
        elif value_type is dict:
            if len(value) > 20000:
                return False
            # Node budget by container size, checked before extending: a
            # comb/DAG fanout materializes its whole frontier in the stack
            # long before the per-pop step budget would fire.
            nodes_seen += len(value) * 2
            if nodes_seen > 20000:
                return False
            stack.extend((key, depth + 1) for key in dict.keys(value))
            stack.extend((child, depth + 1) for child in dict.values(value))
        elif value_type is list or value_type is tuple:
            if len(value) > 20000:
                return False
            nodes_seen += len(value)
            if nodes_seen > 20000:
                return False
            stack.extend((child, depth + 1) for child in value)
        elif value_type is int:
            # Huge ints expand to thousands of digits per occurrence in
            # dumps; budget by estimated decimal digits like strings.
            if value:
                volume += value.bit_length() // 3 + 1
                if volume > 65536:
                    return False
        elif value_type is bool or value is None:
            pass
        else:
            return False
    return True


def _decoded_lines(raw_file, byte_limit=None):
    # Split at byte level first (universal newlines), then strict-decode each
    # segment: one bad byte loses only its own segment, also in CR-only
    # files where a whole file arrives as one \n-chunk. Reading stops at the
    # snapshot size: appends after the snapshot belong to the next pass, so
    # a torn mid-flush record can never be leapfrogged by the export cursor.
    remaining = byte_limit
    for raw_chunk in raw_file:
        if remaining is not None:
            if remaining <= 0:
                break
            if len(raw_chunk) > remaining:
                raw_chunk = raw_chunk[:remaining]
            remaining -= len(raw_chunk)
        for raw_segment in re.split(rb"\r\n|\r|\n", raw_chunk):
            try:
                yield raw_segment.decode("utf-8")
            except UnicodeDecodeError:
                continue


def _open_snapshot(paths) -> list:
    # Open descriptors follow inodes, and each file's size is captured under
    # the same lock the writer appends under: the snapshot segment is then
    # atomic (either fully before or fully after any concurrent append).
    files = []
    with _FILE_LOCK:
        for candidate in paths:
            try:
                f = open(candidate, "rb")
            except OSError:
                continue
            try:
                size = os.fstat(f.fileno()).st_size
            except OSError:
                f.close()
                continue
            files.append((f, size))
    return files


def _append(kind: str, payload: dict) -> bool:
    try:
        if not _collection_allowed(payload.get("chat_id")):
            return False
        # The numeric id is needed only for the consent lookup above. It is not
        # written: in a private chat it equals the user's Telegram id, so keeping it
        # would defeat the salted hash that is stored instead.
        payload.pop("chat_id", None)
        path = trace_path()
        with _FILE_LOCK:
            payload["ts"] = _next_writer_ts(path).isoformat()
            payload["kind"] = kind
            payload["v"] = _TRACE_VERSION
            payload["event_id"] = uuid.uuid4().hex
            if not _record_usable(payload):
                raise ValueError("unusable trace record")
            line_text = json.dumps(payload, ensure_ascii=False) + "\n"
            if len(line_text.encode("utf-8")) > 65536:
                raise ValueError("trace record too large")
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
            # Terminate an unterminated tail first: a torn previous write
            # must not fuse with this record into one unreadable line.
            needs_newline = False
            try:
                if path.exists() and path.stat().st_size > 0:
                    with open(path, "rb") as tail_f:
                        tail_f.seek(-1, 2)
                        needs_newline = tail_f.read(1) != b"\n"
            except OSError:
                needs_newline = False
            with open(path, "a", encoding="utf-8") as f:
                if needs_newline:
                    f.write("\n")
                f.write(line_text)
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


def _never_raises(fn):
    # Recorders are diagnostic-only: a hostile argument type (evil subclass
    # overrides in _scrub/_clip/_hash_id) must degrade to False, never throw
    # into the caller's turn path.
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            return False

    return wrapper


@_never_raises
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


@_never_raises
def record_passive(chat_id: int, text: str, *, is_private: bool = False, mentioned: bool = False,
                   user_id: int | None = None, message_id: int | None = None) -> bool:
    # Scrub first, then truncate: otherwise a secret in the tail would be silently cut off.
    return _append("passive", {
        **_identity_fields(chat_id, user_id, message_id=message_id, is_group=not is_private),
        "text": _clip(_scrub(text or ""), _USER_CLIP),
        "private": bool(is_private),
        "mentioned": bool(mentioned),
    })


@_never_raises
def record_blocked(chat_id: int, *, reason: str, prompt_len: int = 0,
                   user_id: int | None = None) -> bool:
    # Do not log the text, only its length: the same prohibition as for the injection warning in logs.
    return _append("blocked", {
        **_identity_fields(chat_id, user_id),
        "reason": reason, "prompt_len": int(prompt_len),
    })


@_never_raises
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


@_never_raises
def record_failure(
    chat_id: int, *, user_text: str, route: list | None = None, error: str = "",
    latency_ms: int = 0, user_id: int | None = None, message_id: int | None = None,
    is_group: bool | None = None, static_fingerprint: str = "", search_mode: str = "",
    prompt_version: str = "",
) -> bool:
    return _append("failure", {
        **_identity_fields(chat_id, user_id, message_id=message_id, is_group=is_group),
        "user": _clip(_scrub(user_text or ""), _USER_CLIP),
        "route": _route_names(route),
        "error": _clip(_scrub(error or ""), _ERROR_CLIP),
        "latency_ms": int(latency_ms),
        "static_fingerprint": static_fingerprint,
        "search_mode": search_mode,
        "prompt_version": prompt_version,
    })


_ID_KEY_ALIASES = frozenset({"chatid", "userid", "id"})
# Cyrillic/Greek lookalikes that NFKC does not fold to Latin: fold them for
# the alias check only, so a homoglyph-spelled id key is still dropped.
_CONFUSABLE_MAP = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y",
    "і": "i", "ѕ": "s", "ј": "j", "һ": "h", "ԁ": "d", "ı": "i",
    "т": "t", "н": "h", "г": "r", "ҽ": "e", "ꙃ": "c", "ꙇ": "i", "ᵦ": "r",
    "α": "a", "ε": "e", "ι": "i", "κ": "k", "μ": "u", "ν": "v", "ρ": "p",
    "τ": "t", "χ": "x", "ω": "w", "ο": "o", "η": "h", "υ": "u",
    "ϲ": "c", "ς": "c",
})


def _alias_norm(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower().translate(_CONFUSABLE_MAP))


def _export_copy(item: dict) -> dict:
    """A v2 record with every string leaf scrubbed again and id-like keys dropped."""

    def scrub(value, top=False):
        if isinstance(value, str):
            return _scrub(value)
        if isinstance(value, list):
            return [scrub(child) for child in value]
        if isinstance(value, dict):
            safe = {}
            for key, child in value.items():
                if isinstance(key, str):
                    new_key = scrub(key)
                    # Alias check runs on the scrubbed key too: fullwidth or
                    # circled spellings normalize to chatid/id only after
                    # _scrub's translate, so checking the raw key alone leaks.
                    normalized = _alias_norm(new_key)
                    if normalized in _ID_KEY_ALIASES or _alias_norm(key) in _ID_KEY_ALIASES:
                        continue
                    # A numeric chat/user is a raw id, not the writer's
                    # salted hash (the writer's "user" text field is a string).
                    if normalized in ("chat", "user") and isinstance(child, (int, float)) \
                            and not isinstance(child, bool):
                        continue
                    scrubbed_child = child if (top and key == "ts") else scrub(child)
                    # String digits under chat (any depth) or nested user are
                    # the same raw id in text form (sign/space tolerated: ids
                    # are canonical signed decimals); the top-level writer
                    # "user" text field stays (it is message text). The check
                    # runs on the scrubbed value: an invisible inside the
                    # digits is stripped by scrub and would glue them back.
                    digit_text = scrubbed_child.strip() if isinstance(scrubbed_child, str) else ""
                    if digit_text[:1] in ("+", "-"):
                        digit_text = digit_text[1:]
                    if digit_text.isdigit() and (
                            normalized == "chat" or (normalized == "user" and not top)):
                        continue
                    if normalized == "chat" and isinstance(scrubbed_child, (list, dict)):
                        continue
                    if new_key in safe:
                        continue  # post-scrub collision: keep the first entry
                    # Only the top-level ts (validated canonical before
                    # export) is exempt: scrubbing it could mangle the very
                    # string reused as the backup cursor (handled above).
                    safe[new_key] = scrubbed_child
                else:
                    safe[key] = scrub(child)
            return safe
        return value

    return scrub(item, top=True)


def read_since(since_ts: str = "", limit: int = 5000) -> list[dict]:
    """Events newer than since_ts, oldest first, across the current file and backups.

    Only schema v2 records are exported: v1 lines were written before id hashing
    and handle folding, so the archive refuses them rather than uploading raw
    handles on the first run. A malformed line is skipped. A full page never
    ends inside a same-timestamp group that straddles its boundary
    (holdback): the held-back group is returned whole by the next call. A
    single group larger than the page cannot drain with a scalar ts cursor,
    and at limit=1 a tie group larger than one record stalls the same way.
    """
    global _cursor_ahead_last_ts, _defer_log_last_ts, _holdback_last_ts
    try:
        cap = max(1, min(int(limit), 20000))
    except (TypeError, ValueError, OverflowError):
        cap = 5000
    since_ts = str(since_ts or "")
    now = datetime.now(timezone.utc)
    since_parsed = _canonical_ts(since_ts) if since_ts else None
    effective_since = since_ts
    try:
        ignore_horizon = now + _FUTURE_HORIZON
    except OverflowError:
        ignore_horizon = _ADOPT_CEILING
    if since_parsed is not None and since_parsed > ignore_horizon:
        # A cursor more than a day ahead of the wall clock proves a large
        # clock step-back (possibly with a wiped trace): honoring it would
        # filter every current record forever. Ignore it and re-export the
        # retained file; duplicates in the intact-file case are bounded by
        # retention and dedupeable by event_id in the archive.
        effective_since = ""
        mono = time.monotonic()
        if mono - _cursor_ahead_last_ts >= _WRITE_ERROR_LOG_INTERVAL_SEC:
            _cursor_ahead_last_ts = mono
            log.warning("[devtrace] export cursor is more than a day ahead of "
                        "the wall clock; ignoring it (duplicates possible)")
    elif since_ts and since_parsed is None:
        mono = time.monotonic()
        if mono - _cursor_ahead_last_ts >= _WRITE_ERROR_LOG_INTERVAL_SEC:
            _cursor_ahead_last_ts = mono
            log.warning("[devtrace] export cursor is malformed (not a canonical "
                        "timestamp); records at or below it stay filtered")
    elif since_parsed is not None and since_parsed > now:
        mono = time.monotonic()
        if mono - _cursor_ahead_last_ts >= _WRITE_ERROR_LOG_INTERVAL_SEC:
            _cursor_ahead_last_ts = mono
            log.warning("[devtrace] export cursor is ahead of the wall clock; "
                        "records at or below it stay filtered until the wall clock passes it")
    path = trace_path()
    paths = [Path(str(path) + f".{index}") for index in range(_BACKUPS, 0, -1)] + [path]
    candidates: list[tuple[str, dict]] = []
    deferred_future = 0
    peek = cap + 1
    files = _open_snapshot(paths)
    try:
        for f, size in files:
            try:
                for line in _decoded_lines(f, size):
                    try:
                        item = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(item, dict) or not _record_usable(item):
                        continue
                    try:
                        version = int(item.get("v") or 1)
                    except (TypeError, ValueError, OverflowError):
                        version = 1
                    if version < 2:
                        continue
                    # Only the writer's canonical UTC ts, not ahead of the
                    # reader clock, can be ordered lexically and later reused
                    # as the backup cursor; anything else is skipped like v<2.
                    # A future stamp is merely deferred: once the wall clock
                    # passes it, a later export accepts it (its ts stays above
                    # every cursor advanced in the meantime).
                    stamp = item.get("ts")
                    parsed = _canonical_ts(stamp)
                    if parsed is None:
                        continue
                    if parsed > now:
                        if stamp > effective_since:
                            deferred_future += 1
                        continue
                    if effective_since and stamp <= effective_since:
                        continue
                    # Scrub-collision prefilter: a key before "ts" that
                    # normalizes to "ts" would win the export copy and get
                    # this record dropped by the ts-equality check after
                    # page selection, wasting its slot forever. Exclude it
                    # at collection instead so the page never stalls on it.
                    keys = list(item.keys())
                    if "ts" in keys:
                        ts_pos = keys.index("ts")
                        if any(isinstance(k, str) and _normalize_scrub_text(k) == "ts"
                               for k in keys[:ts_pos]):
                            continue
                    # Scrubbing is deferred until after page selection: it is
                    # the expensive step, and trimmed-away records must never
                    # pay it (a full-retention backlog would otherwise blow
                    # the workflow's fetch timeout before trim could help).
                    candidates.append((stamp, item))
                    if len(candidates) > peek * 2:
                        # Bounded retention: entries past the peek here already
                        # have peek entries not newer than them, so they cannot
                        # enter the final oldest-peek slice. The sort is stable,
                        # keeping tie order identical to sorting everything.
                        candidates.sort(key=lambda entry: entry[0])
                        del candidates[peek:]
            except OSError:
                continue
    finally:
        for f, _size in files:
            f.close()
    if deferred_future:
        mono = time.monotonic()
        if mono - _defer_log_last_ts >= _WRITE_ERROR_LOG_INTERVAL_SEC:
            _defer_log_last_ts = mono
            log.warning("[devtrace] export deferred %d future-dated record(s) "
                        "until the wall clock passes their ts", deferred_future)
    candidates.sort(key=lambda entry: entry[0])
    page = candidates[:cap]
    if len(page) == cap:
        # Holdback: a full page never ends inside a same-ts group, and never
        # returns a full page the backup workflow would reject wholesale
        # (its >=limit guard wedges on exactly-limit distinct backlogs).
        # The trailing group is held back whole — unless the whole page is
        # that one group and the peek record (or its absence) proves the
        # group complete, in which case the full page goes out instead of
        # stalling empty. A group larger than the page keeps stalling:
        # no scalar ts cursor can split it without loss.
        trailing_ts = page[-1][0]
        peek_ts = candidates[cap][0] if len(candidates) > cap else None
        whole_page_group = all(entry[0] == trailing_ts for entry in page)
        straddles = peek_ts is not None and peek_ts == trailing_ts
        if straddles or not whole_page_group:
            while page and page[-1][0] == trailing_ts:
                page.pop()
        if not page:
            mono = time.monotonic()
            if mono - _holdback_last_ts >= _WRITE_ERROR_LOG_INTERVAL_SEC:
                _holdback_last_ts = mono
                log.warning("[devtrace] export page held back whole "
                            "(same-timestamp group spans the page); "
                            "cursor cannot advance past it")
    result: list[dict] = []
    for stamp, item in page:
        exported = _export_copy(item)
        if exported.get("ts") != stamp:
            continue  # scrub collision rewrote ts; never cursor on it
        result.append(exported)
    return result


def read_tail(n: int = 200) -> list[dict]:
    try:
        count = max(1, min(int(n), TAIL_HARD_CAP))
    except (TypeError, ValueError, OverflowError):
        count = 200
    files = []
    try:
        path = trace_path()
        paths = [path] + [Path(str(path) + f".{index}") for index in range(1, _BACKUPS + 1)]
        out: list[dict] = []
        files = _open_snapshot(paths)
        for f, size in files:
            if len(out) >= count:
                break
            try:
                # Only the tail of the file: the whole file set does not fit in
                # memory, and the requested records are at the end.
                window = min(size, TAIL_READ_MAX_BYTES)
                if window < size:
                    f.seek(size - window)
                lines = list(_decoded_lines(f, window))
            except OSError:
                continue
            # From the end up to N valid entries: otherwise a broken line at the tail would consume the limit.
            for line in reversed(lines):
                if len(out) >= count:
                    break
                try:
                    item = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(item, dict) and _record_usable(item):
                    out.append(item)
        return out[::-1]
    except OSError:
        return []
    finally:
        for f, _size in files:
            f.close()
