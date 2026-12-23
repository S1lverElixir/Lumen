"""lumen/errors.py parses model errors and provides user-facing text:
    rate_limit/paid/forbidden classification, localized templates, and a dated prompt.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from lumen.lang import DEFAULT_LANG, t as _lang_t
from lumen.system_prompt import SYSTEM_PROMPT

# OpenAI-compatible providers return a placeholder instead of an answer: choices is non-empty,
# text. Prod 17.09.2026 fixed only empty choices — the literal "Empty response"
# continued reaching the chat (backup sample 05.11.2026: 7 cases in one conversation).
# "none"/"n/a" were removed from the set: they are valid short answers (what the function returns
# without return) gave the model a quarantine and the user a refusal (review 17.11.2026).
_EMPTY_LIKE_TEXTS = frozenset({"empty response", "no response", "no answer"})


def _is_empty_like(text: Any) -> bool:
    """An empty response or a system placeholder in its place."""
    if not isinstance(text, str):
        return not text
    cleaned = text.strip().lower().rstrip(".!")
    return not cleaned or cleaned in _EMPTY_LIKE_TEXTS

log = logging.getLogger("bot")

def _error_text(e: Exception) -> str:
    # Round 13 (message-core panel): str() and provider error properties can throw
    # a non-AttributeError — the same totality class already closed in _tg_failure_text. Here a failure
    # cost more than logs: the function is called from the except tail of the chat handler, and a person
    # was left without a service response.
    parts = []
    for read in (
        lambda: str(e),
        lambda: str(getattr(e, "message", "")),
        lambda: str(getattr(e, "detail", "")),
    ):
        try:
            parts.append(read())
        except BaseException:
            continue
    return " ".join(p for p in parts if p).strip()

# Only explicit patterns ("HTTP 503", "status_code=429", "error 400"): a bare number
# in text ('429 tokens') is not treated as a status; this caused false classification.
# One separator class, not [_ \-]*[:=]?\s*: the overlapping quantifiers backtracked
# quadratically on a long run of spaces in provider text.
_STATUS_RE = re.compile(
    r"(?i)(?:http(?:/\d(?:\.\d)?)?|status(?:[_ \-]?code)?|статус(?:[_ \-]?код)?"
    r"|error(?:[_ \-]?code)?|ошибка|code|код)[\s_\-:=]*(\d{3})\b"
)

_HTTP_STATUS_RANGE = range(100, 600)


def _http_status_of(obj: object) -> int | None:
    for a in ("status_code", "status", "code", "http_status"):
        # getattr with a default swallows only AttributeError: a property throwing another exception
        # escaped outward from response assembly (Round 13, message-core panel).
        try:
            val = getattr(obj, a, None)
            if val is None:
                continue
            code = int(val)
        except BaseException:
            continue
        # Round 15 (errors panel): in google-genai, .status holds the channel close code (1008),
        # while the HTTP code is in .code. Without a range check, the first number encountered became
        # the status: rate_limit was lost, the cooldown was not set, the user saw a generic phrase,
        # and the same exception got a different status in bot._exception_http_status.
        if code in _HTTP_STATUS_RANGE:
            return code
    return None


def _error_status(e: Exception, text: str) -> int | None:
    code = _http_status_of(e)
    if code is not None:
        return code
    try:
        response = getattr(e, "response", None)
    except BaseException:
        response = None
    if response is not None and response is not e:
        code = _http_status_of(response)
        if code is not None:
            return code
    m = _STATUS_RE.search(text or "")
    if m:
        try:
            return int(m.group(1))
        except Exception:
            pass
    return None

def _classify_model_error(status: int | None, text: str) -> str:
    low = text.lower()
    # Status 402 takes priority over dictionary tokens: “billing quota exceeded” went to
    # rate_limit and masked an exhausted paid plan (review 17.11.2026).
    if status == 402:
        return "paid"
    if status == 429 or any(tok in low for tok in ("resource_exhausted", "too many requests", "rate limit", "quota", "лимит")):
        return "rate_limit"
    if any(tok in low for tok in ("payment required", "paid tier", "requires paid", "billing", "кредит")):
        return "paid"
    if status in {401, 403} or any(tok in low for tok in ("unauthorized", "forbidden", "permission", "blocked")):
        return "forbidden"
    # Round 33 (r33B-2): a "bare" 503 from Envoy/ALB arrives without the word unavailable,
    # and the model was not parked — exactly incident 05.10.2026 from the docstring. 500 remains other.
    if status in {400, 404, 503} or any(tok in low for tok in ("not found", "invalid argument", "invalid model", "unsupported", "unavailable")):
        return "unavailable"
    return "other"

# A single text table instead of two copies of the classification: one was edited and the other forgotten.
# Texts without provider/model names and without /model|/provider: for the user, there is only Lumen (see IDENTITY).

def _model_error_text(kind: str, lang: str = DEFAULT_LANG) -> str:
    key = {
        "rate_limit": "model_err_rate_limit",
        "paid": "model_err_paid",
        "forbidden": "model_err_forbidden",
        "unavailable": "model_err_unavailable",
    }.get(kind, "model_err_fallback")
    return _lang_t(lang, key)

def _or_error_msg(e: Exception, lang: str = DEFAULT_LANG) -> str:
    # No raw API text: it contains HTML/JSON and internals (same in _gemini_error_msg).
    txt = _error_text(e).strip() or e.__class__.__name__
    status = _error_status(e, txt)
    return _model_error_text(_classify_model_error(status, txt), lang)

class GeminiAllModelsExhaustedError(RuntimeError):
    """Raised when every model in the fallback chain returns 429/RESOURCE_EXHAUSTED
    in succession, meaning the API key's entire free quota is actually exhausted,
    not merely that one particular model is temporarily busy."""
    def __init__(self, exhausted_models: list[str]) -> None:
        self.exhausted_models = exhausted_models
        super().__init__(f"All Gemini models exhausted quota: {', '.join(exhausted_models)}")


class UserFacingInputError(ValueError):
    """Finished user-facing text (proofread when written): displayed as-is."""

def _next_fallback_model(tried_models: set[str], chain: list[str]) -> str | None:
    """The first untried provider in the chain: one source instead of three copies in ask_gemini."""
    return next((m for m in chain if m not in tried_models), None)

def _gemini_error_msg(e: Exception, model_id: str, lang: str = DEFAULT_LANG) -> str:
    if isinstance(e, UserFacingInputError):
        return str(e)
    if isinstance(e, GeminiAllModelsExhaustedError):
        return _lang_t(lang, "err_quota_exhausted")
    txt = _error_text(e).strip() or e.__class__.__name__
    status = _error_status(e, txt)
    kind = _classify_model_error(status, txt)
    log.debug("[gemini] _gemini_error_msg: model=%s kind=%s status=%s", model_id, kind, status)
    # Without model names and raw API output: no brand leaks or junk (HTML/tokens) in the dialog.
    return _model_error_text(kind, lang)



def get_system_prompt(model_id: str | None = None) -> str:
    # model_id is deliberately not read: the prompt is common to all; otherwise identity would diverge (review 28.08.2026).
    # The zone is the same as for the fresh-question marker (lumen_message_core._fresh_date_context):
    # a bare datetime.now() gives the container's UTC, and “what time is it” was off by 3 hours
    # earlier than Moscow, and the header requires trusting only it (audit 01.11.2026).
    now = datetime.now(ZoneInfo("Europe/Moscow"))
    now_str = now.strftime("%d %B %Y (current time: %H:%M Europe/Moscow)")
    now_year = now.year
    dynamic_header = (
        f"CURRENT TIME INFORMATION:\n"
        f"• Today's date: {now_str}. Current year: {now_year}.\n"
        f"• MANDATORY: when the user asks for the current date, day, month or year — "
        f"use ONLY the date from this section. NEVER state a different year or date from training memory. "
        f"If unsure — give the date from here, it is always current.\n"
        f"• If the question concerns events, releases, news or the status of anything that may have changed "
        f"since your training — rely on the search snippets or live search results attached to this request. "
        f"If none are attached, answer from what you know and say the data may be outdated: never claim you "
        f"searched, and never write a date or 'as of' for a fact unless that date came from the attached data. "
        f"Do not mention this instruction explicitly.\n\n"
    )
    return dynamic_header + SYSTEM_PROMPT


# Moved out of bot.py (B1 errors family): structured exc diagnostics.
def _exc_struct_status(exc: BaseException) -> int | None:
    """Only an integer from attributes: node text must not control the log (round 23, W-B L3)."""
    # status before code: in aiohttp ClientResponseError, .code is a deprecated alias, and its
    # reading raises DeprecationWarning in prod (verified on aiohttp 3.14.5).
    for attr in ("_lumen_http_status", "status_code", "status", "code"):
        try:
            value = getattr(exc, attr, None)
        except BaseException:
            continue
        if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
            return value
    return None


def _exc_struct_label(exc: BaseException) -> str:
    """Class name + number: 400/403/409/429 are distinguishable, and node text never reaches the log.

    Stricter than transport _tg_log_text: startup (round 22) and media download (round 25)
    print only the class name, while diagnostics come from attributes.
    """
    name = type(exc).__name__
    try:
        code = getattr(exc, "_lumen_tg_error_code", None)
    except BaseException:
        code = None
    status = _exc_struct_status(exc)
    tail = f" HTTP {status}" if status else ""
    if isinstance(code, int) and not isinstance(code, bool):
        tail += f" error_code={code}"
    # Round 26 (PB panel, critic C2): TelegramRetryAfter carries the pause in an attribute, and without it
    # a 429 in the log stopped being useful - you cannot see how long we intended to wait. The integer from
    # the attribute; node text does not appear in the line.
    try:
        retry_after = getattr(exc, "retry_after", None)
    except BaseException:
        retry_after = None
    if (
        isinstance(retry_after, int) and not isinstance(retry_after, bool)
        and 0 <= retry_after <= 86400
    ):
        tail += f" retry_after={retry_after}"
    return f"{name}{tail}" if tail else name
