"""Models and route selection for a single message.

Configuration plus decision functions (_build_route, severity and freshness
heuristics, quota filters). There are no API calls here; bot.py imports names directly.
"""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import date
from typing import Any
from lumen import config as lumen_config
from lumen import log_context as lumen_log_context
from lumen import quotas as lumen_quotas
from lumen.limits import _env_switch

# Logger bot, not __name__: warnings are caught by the same tests and log filters.
log = logging.getLogger("bot")


# models

# Fields name/badge/desc removed — only grounding/url_context/stream/quota_unconfirmed are read.
# How the AI Studio dashboard counts the free quota for grounding tools
# Bucket "Gemini 3" — 0/0 for search and map; search quota only for 2.5-flash/lite, map — only for 3.5/3.1-lite.
GEMINI_MODELS: dict[str, dict[str, Any]] = {
    # 18.12.2026: first Gemini 4 entry (official models page). Free-tier quota and grounding
    # availability are not confirmed on the dashboard yet, so the grounding flags are
    # conservative and the model sits at the tail of every chain.
    "gemini-4-hydrogen": {
        "stream": True,
        "search_grounding": False, "map_grounding": False, "url_context": True,
        "quota_unconfirmed": True,
    },
    # Flagship of the Flash line. Grounding False: Gemini 3 bucket has no quota for either tool.
    "gemini-3.8-flash": {
        "stream": True,
        "search_grounding": False, "map_grounding": False, "url_context": True,
    },
    # Fallback after 3.8.
    "gemini-3.6-flash": {
        "stream": True,
        "search_grounding": False, "map_grounding": False, "url_context": True,
    },
    # Restored on 22.08.2026: the official page dated 18.08.2026 outweighs the retirement conclusion. Grounding False per dashboard.
    "gemini-3-flash-preview": {
        "stream": True,
        "search_grounding": False, "map_grounding": False, "url_context": True,
    },

    # Fast and economical.
    "gemini-3.5-flash-lite": {
        "stream": True,
        "search_grounding": False, "map_grounding": True, "url_context": True,
    },
    # Fallback after 3.5 Flash-Lite.
    "gemini-3.1-flash-lite": {
        "stream": True,
        "search_grounding": False, "map_grounding": True, "url_context": True,
    },
    # Economical: speed matters more than reasoning depth.
    "gemini-2.5-flash-lite": {
        "stream": True,
        "search_grounding": True, "map_grounding": True, "url_context": True,
    },
}
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"

# TTS models
# Dashboard 17.11.2026: old preview names responded «Unknown name speechConfig»;
# 3.8 Flash TTS (10 RPD) and 3.8 Flash Lite TTS are alive — those we take.
GEMINI_TTS_MODELS: list[str] = ["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"]

def _check_unconfirmed_model_quotas() -> None:
    """Remind about models with quota_unconfirmed: quota/grounding not yet confirmed via the dashboard."""
    for mid, conf in GEMINI_MODELS.items():
        if conf.get("quota_unconfirmed"):
            log.warning(
                "[setup] Real RPD limits and search/map grounding availability for model %s are NOT yet confirmed against the AI Studio dashboard (model was recently released) — the current search_grounding/map_grounding values in GEMINI_MODELS are a guess by analogy with a model of the same class. Check the dashboard and remove 'quota_unconfirmed' for this model in py, adjusting the config if needed.",
                mid,
            )

# Flat list of IDs for the leak detector, rechecked against openrouter.ai. Not router order; retired ones are kept: they must not appear in a response either.
# nemotron-3.5-content-safety is a classifier, not a chat model; deliberately not included.
_KNOWN_MODEL_IDS_FOR_LEAK_DETECTION: list[str] = [
    # Retired Gemini models must also not be named in a response.
    "gemini-2.5-flash",
    "gemini-3.7-flash",
    "gemini-3.5-flash",
    "gemini-3.1-flash-tts-preview",
    "gemini-2.5-flash-preview-tts",
    "nvidia/nemotron-3-super-120b-a12b:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "openai/gpt-oss-120b:free",
    "z-ai/glm-4.5-air:free",
    "tencent/hy3:free",
    "openrouter/owl-alpha",
    "qwen/qwen3-next-80b-a3b-instruct:free",
    "meta-llama/llama-3.3-70b-instruct:free",
    "nousresearch/hermes-3-llama-3.1-405b:free",
    "openai/gpt-oss-20b:free",
    "google/gemma-4-31b-it:free",
    "google/gemma-4-26b-a4b-it:free",
    "cognitivecomputations/dolphin-mistral-24b-venice-edition:free",
    "qwen/qwen3-coder:free",
    "poolside/laguna-m.1:free",
    "poolside/laguna-s-2.1:free",
    "poolside/laguna-xs-2.1:free",
    "cohere/north-mini-code:free",
    "inclusionai/ling-3.0-flash:free",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
    "nvidia/nemotron-nano-12b-v2-vl:free",
    "nvidia/nemotron-3-nano-30b-a3b:free",
    "nvidia/nemotron-nano-9b-v2:free",
    "meta-llama/llama-3.2-3b-instruct:free",
    "liquid/lfm-2.5-1.2b-instruct:free",
    "liquid/lfm-2.5-1.2b-thinking:free",
    "openrouter/free",
    # (Top Weekly free): both are new and have not passed calibration with Sonnet.
    "nvidia/nemotron-3.5-lightning:free",
    "dots-studio/dots-3-note-preview:free",
    # new reasoning model glm-5.2 (in the heavy chain).
    "z-ai/glm-5.2:free",
    # (live catalog): newcomers + gemini-3.8-flash. Old IDs are never removed.
    "thinkingmachines/inkling-small:free",
    "thinkingmachines/inkling:free",
    "nex-agi/nex-n2.5-mini:free",
    "nex-agi/nex-n2.5-pro:free",
    "inclusionai/ling-3.0-flash-sante:free",
    "inclusionai/ling-3.0-flash-fin:free",
    "inclusionai/ling-3.0-flash-vl:free",
    "liquid/lfm-2.5-2.6b:free",
    "qwen/qwen3.8-27b:free",
    "gemini-3.8-flash",
    # Groq IDs without the :free suffix are the same families as above via OpenRouter; they also do not belong verbatim in a response.
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
    # Munito AI: the org prefix part_of_org is also recognized by the detector here.
    "deepseek-ai/deepseek-v4.1-flash-1017",
    "deepseek-ai/deepseek-v4-flash",
    "zai-org/glm-5.3-flash",
    # (live Gemini and Munito catalogs): current IDs. The retired
    # gemini-4-argon is kept too: a response must not name it either.
    "gemini-4-argon",
    "gemini-4-carbon",
    "gemini-4-neon",
    "gemini-4-hydrogen",
    "deepseek-ai/deepseek-v4.1-flash-1214",
    "thinkingmachines/inkling-2-mini",
    "qwen/qwen4-35b-a3b",
    "perplexity-ai/pplx-decider-v1.3",
]
# (logs + catalog): laguna-s-2.1 and ling-3.0-flash, did not pass calibration (only the free-quota fact).

def _is_quota_exhausted(provider: str, model_id: str) -> bool:
    """Mark _mark_quota_exhausted after 429: the router skips such models without spending an attempt. Reset — day change or successful response. A short cooldown of a per-minute 429 is also skipped."""
    try:
        sub = lumen_quotas.GLOBAL_QUOTA.get(provider) or {}
        entry = sub.get(model_id) or {}
        if entry.get("exhausted_at"):
            from lumen import state_storage as lumen_state_storage
            quota_day = lumen_quotas.GLOBAL_QUOTA.get("quota_day")
            if quota_day and quota_day != lumen_state_storage._current_quota_day():
                return False
            return True
        cooldown_until = entry.get("cooldown_until")
        return bool(cooldown_until and cooldown_until > time.time())
    except Exception as exc:
        # A broken quota state is fixed with a visible error in the log, not with silent
        # extra attempts: fail-open here means skipping the filter.
        log.warning("[router] Quota state unreadable, treating %s/%s as available: %s", provider, model_id, exc)
        return False

def _skip_exhausted(provider: str, models: list[str]) -> list[str]:
    """Removes models with a quota mark and temporary quarantine. All dead — the first from
    the list: the route must remain non-empty, otherwise the message will not reach any
    model at all (each message pays at most one extra request)."""
    alive = [m for m in models if not _is_quota_exhausted(provider, m) and not _is_quarantined(provider, m)]
    if alive:
        return alive
    return [models[0]] if models else []

# Temporary model quarantine
# In memory only: N bad responses in a row (empty or mush) — and the router
# bypasses the model for QUARANTINE_WINDOW_SEC seconds (counter and ban live in memory).
_QUARANTINE: dict[tuple[str, str], dict[str, Any]] = {}
# Quarantine window: the counter and the ban itself last not until midnight but for that many seconds,
# with the count starting from the FIRST bad response in the window. A garbage value in env must not
# crash module import — and with it the whole bot.
def _quarantine_window_sec() -> int:
    raw = (os.getenv("QUARANTINE_WINDOW_SEC", "") or "").strip()
    if not raw:
        return 900
    try:
        return max(60, int(raw))
    except ValueError:
        log.warning("[quarantine] QUARANTINE_WINDOW_SEC=%r is not a number, using 900", raw[:40])
        return 900


QUARANTINE_WINDOW_SEC = _quarantine_window_sec()

def _quarantine_threshold() -> int:
    """How many bad responses in a row before quarantine (MODEL_QUARANTINE_BAD_LIMIT, default 3)."""
    try:
        raw = (os.getenv("MODEL_QUARANTINE_BAD_LIMIT", "") or "").strip()
        value = int(raw) if raw else 3
    except (TypeError, ValueError):
        return 3
    return max(1, value)

def _quarantine_entry(provider: str, model_id: str) -> dict[str, Any]:
    """Today's counter entry: a quota day change zeroes it silently."""
    from lumen import state_storage as lumen_state_storage
    today = lumen_state_storage._current_quota_day()
    key = (provider, model_id)
    entry = _QUARANTINE.get(key)
    if entry is None or entry.get("day") != today:
        entry = {"bad": 0, "day": today, "since": time.monotonic()}
        _QUARANTINE[key] = entry
    return entry

def _quarantine_window_over(entry: dict[str, Any]) -> bool:
    return time.monotonic() - float(entry.get("since") or 0.0) > QUARANTINE_WINDOW_SEC

def _record_model_outcome(provider: str, model_id: str, *, bad: bool) -> None:
    """A bad response +1 to the counter in the current window (at the threshold — quarantine with a log
    entry), a successful one resets the counter. Outside the window the counter starts
    from zero, and one chat contributes no more than threshold-1 of the threshold: previously three empty
    responses from one chat disabled the model for everyone else. We limit the contribution
    only when the chat is known — service calls outside the message context
    are not counted."""
    if not bad:
        if _QUARANTINE.pop((provider, model_id), None) is not None:
            log.debug("[quarantine] %s/%s answered well, counter reset.", provider, model_id)
        return
    entry = _quarantine_entry(provider, model_id)
    if _quarantine_window_over(entry):
        entry.update({"bad": 0, "since": time.monotonic()})
        entry.pop("by_chat", None)
    threshold = _quarantine_threshold()
    # The contribution source is a person, not a chat: two chats of one person used to give
    # two independent contributions and together disabled the model for everyone.
    actor = str(lumen_log_context._LOG_USER.get() or lumen_log_context._LOG_CHAT.get() or "")
    if actor:
        per_chat = entry.setdefault("by_chat", {})
        if int(per_chat.get(actor) or 0) >= max(1, threshold - 1):
            return
        per_chat[actor] = int(per_chat.get(actor) or 0) + 1
    entry["bad"] = int(entry.get("bad") or 0) + 1
    if entry["bad"] == threshold:
        log.warning(
            "[quarantine] %s/%s skipped for %ds after %d bad responses from %d chats (empty or garbled).",
            provider, model_id, QUARANTINE_WINDOW_SEC, entry["bad"], max(1, len(entry.get("by_chat") or {})),
        )

def _is_quarantined(provider: str, model_id: str) -> bool:
    from lumen import state_storage as lumen_state_storage
    try:
        entry = _QUARANTINE.get((provider, model_id))
        if not entry or entry.get("day") != lumen_state_storage._current_quota_day():
            return False
        if _quarantine_window_over(entry) or int(entry.get("bad") or 0) < _quarantine_threshold():
            return False
        return True
    except Exception as exc:
        # Same fail-open as in _is_quota_exhausted: a broken state must not
        # silently drop live models from the route.
        log.warning("[router] Quarantine state unreadable, treating %s/%s as available: %s", provider, model_id, exc)
        return False

def _quarantine_status() -> list[tuple[str, str, int]]:
    """Who is currently in quarantine: for /stats. We do not show empty and yesterday's entries."""
    from lumen import state_storage as lumen_state_storage
    try:
        today = lumen_state_storage._current_quota_day()
        threshold = _quarantine_threshold()
        return sorted(
            (provider, model_id, int(entry.get("bad") or 0))
            for (provider, model_id), entry in _QUARANTINE.items()
            if entry.get("day") == today and int(entry.get("bad") or 0) >= threshold and not _quarantine_window_over(entry)
        )
    except Exception:
        return []

def _gemini_route(models: list[str]) -> list[tuple[str, str]]:
    # There is intentionally no separate health registry here:
    # temporary failures (503/unavailable) are suppressed by the _mark_model_unavailable cooldown for
    # QUOTA_RATE_LIMIT_COOLDOWN_SEC, while removing a model happens only with dated
    # confirmation. During an incident, remove it from the ORDER lists with a date.
    return [("gemini", m) for m in _skip_exhausted("gemini", models)]

# Munito AI
# Live measurement eval/munito_probe.py 05.11.2026, global host, owner's key:
# deepseek-v4.1-flash-1017 — first token 0.24s and 200 requests per 30-second window;
# glm-5.3-flash — 1.50s and 10 requests; deepseek-v4-flash — 0.19s and 10 requests;
# qwen3.8-27b — without streaming returned EMPTY content (400 reasoning tokens), so
# we don't use it as a head. Data: zero retention by default, training on prompts is prohibited.
# Images verified 05.11.2026 with a live call: both heads name the colors
# of a synthetic PNG and return real tool_calls, so vision is here too.
# 18.12.2026 (docs.munito.ai/models): glm-5.3-flash and deepseek-v4-flash are deprecated;
# deepseek-v4.1-flash-1214 is the current preview of the same family. The head stays 1017:
# it is the measured stable model, while a preview can change or disappear without notice.
_MUNITO_ORDER: list[str] = [
    "deepseek-ai/deepseek-v4.1-flash-1017",
    "deepseek-ai/deepseek-v4.1-flash-1214",
]

# An off switch, not an on switch: Munito is active while the key is set and the variable is not
# set to 0/false/off. Removing the secret from Space by itself returns the route to
# the Gemini chains; no code changes are needed for that.
_MUNITO_DISABLED = not _env_switch("MUNITO_ENABLED", True)


def _munito_active() -> bool:
    """A key plus an enabled flag: without a key the path to Munito is meaningless and invisible to the route."""
    try:
        return bool(not _MUNITO_DISABLED and lumen_config.MUNITO_API_KEY)
    except Exception:
        return False


def _munito_requests_today() -> int:
    """Sum of successful Munito responses for the quota day: the same number that
    /stats shows. Planning calls and failed attempts are not included here, so
    the meter is conservative (less than actual usage) — this is protection against a 429 storm, not
    billing."""
    from lumen import state_storage as lumen_state_storage
    # The day reset is throttled to 60 s, so it does not wait for the first messages after midnight PT:
    # we check the day ourselves, otherwise the route saw yesterday's 250

    lumen_quotas._reset_quota_if_new_day()
    if (lumen_quotas.GLOBAL_QUOTA.get("quota_day") or "") != lumen_state_storage._current_quota_day():
        return 0
    sub = lumen_quotas.GLOBAL_QUOTA.get("munito") or {}
    total = 0
    for entry in sub.values():
        if isinstance(entry, dict):
            try:
                total += int(entry.get("used") or 0)
            except (TypeError, ValueError):
                continue
    return total


_MUNITO_CEILING_DAY = ""


def _munito_route() -> list[tuple[str, str]]:
    """Empty without a key or with the switch off: the route then goes entirely to Gemini."""
    from lumen import state_storage as lumen_state_storage
    global _MUNITO_CEILING_DAY
    if not _munito_active():
        return []
    try:
        import bot
        _used = _munito_requests_today()
        if _used >= bot.MUNITO_DAILY_LIMIT:
            # One line per quota day: otherwise the operator cannot distinguish an exhausted
            # budget from a disabled provider.
            if _MUNITO_CEILING_DAY != lumen_state_storage._current_quota_day():
                _MUNITO_CEILING_DAY = lumen_state_storage._current_quota_day()
                log.warning("[router] Munito daily ceiling reached (%d) — routes use the Gemini reserve", _used)
            # The provider's daily budget is exhausted: we silently fall back to the unconditional
            # Gemini reserve. Previously the ceiling was only a number in /stats, and the 251st
            # request got 429 with a cooldown on all models at once.
            return []
    except Exception as exc:
        # A broken quota state must not zero out the entire route: we treat
        # the ceiling as undetermined and try as before.
        log.debug("[router] Munito daily ceiling unreadable, assuming available: %s", exc)
    return [("munito", m) for m in _skip_exhausted("munito", _MUNITO_ORDER)]


# Model effort: auto-selection per request
# Claude does not get a thinking budget set by hand: adaptive thinking decides on its own, while
# effort (low..max) is a behavioral signal of how much work to put into the answer,
# including the number and length of tool calls (official docs "Thinking" and "Effort").
# For our open models the same lever is reasoning_effort (Munito) and
# thinking_level/thinking_budget (Gemini), so the level is computed from the request text
# deterministically, without a second LLM call.
# Measurement with a live call (3 tasks x effort low/high/xhigh): for
# glm-5.3-flash gave 64 for an average-speed query at low and the correct 60 at high,
# so the level switches correctness, not only length.
# The remaining numbers from the same one-off probe were not recorded in the repository and there
# is no way to reproduce them: 242 vs. 89 reasoning tokens for deepseek-1017 at different levels,
# empty content at medium+ on a logic task (~1200 reasoning tokens), and
# a wrong answer from qwen3.8-27b at xhigh. I treat them as a memory of one
# run — so we do not go above high without a new measurement.
EFFORT_LEVELS: tuple[str, ...] = ("minimal", "low", "medium", "high", "xhigh")

# Model capabilities by request parameter — from a live measurement 12.11.2026, with
# one call per (model, parameter) pair: gemma-4-12b accepts tools (returned
# correct tool_calls) and answers 400 to reasoning_effort; pplx-decider-v1.2
# answers 400 to both tools and reasoning_effort; four text heads
# accept minimal..xhigh and return tool_calls both in streaming and without it. A model outside
# the catalog is assumed to support the previous set: silently losing effort or tools
# for a new head is worse than one 400 that is visible in the log and in the fallback branch.
_MUNITO_CAPS: dict[str, dict[str, bool]] = {
    "deepseek-ai/deepseek-v4.1-flash-1017": {"reasoning_effort": True, "tools": True},
    # 18.12.2026: the docs list tools and reasoning_effort for the 1214 preview.
    "deepseek-ai/deepseek-v4.1-flash-1214": {"reasoning_effort": True, "tools": True},
    "google/gemma-4-12b": {"reasoning_effort": False, "tools": True},
    # 18.12.2026: v1.3 replaced v1.2 in the catalog; its feature list has neither tools nor effort.
    "perplexity-ai/pplx-decider-v1.3": {"reasoning_effort": False, "tools": False},
}


def _known_effort(value: str) -> bool:
    """Effort value from the provider's scale. Munito returns 200 both for «none» and for
    a typo, meaning a malformed value silently changes nothing —
    it is visible only in the log."""
    return value in EFFORT_LEVELS


def _munito_model_supports(model_id: str | None, param: str) -> bool:
    """Whether the model has the parameter. None (chain not selected) and a model outside the catalog =
    not checked: silently disabling effort for a new model is worse than one 400 for
    an unknown parameter, and a test on record completeness does not allow setting it silently."""
    if not model_id:
        return True
    return bool(_MUNITO_CAPS.get(model_id, {}).get(param, True))


def _effort_auto_on() -> bool:
    """EFFORT_AUTO=0/off restores the previous flat mode: the level is taken only
    from MUNITO_REASONING_EFFORT, as it was before 12.11.2026."""
    from lumen.limits import _env_switch
    return _env_switch("EFFORT_AUTO", True)


# An explicit request to think properly or a review of the previous error: in this
# case Claude raises effort rather than answering faster.
_EFFORT_DEEPER_RE = re.compile(
    r"подумай|посчитай\s+(внимательн|заново|ещё)|не торопи|как следует|перепровер|проверь\s+расчёт"
    r"|внимательн\w*|разбер(и|ём)\s+(детальн|по\s+косточкам)|подробн\w*\s+и\s+объясн"
    r"|think\s+(carefully|hard|twice)|take\s+your\s+time|double[\s-]check|reconsider"
    # A person catches the model in an error: the previous answer was weak and must not be repeated.
    r"|ты\s+(не\s+прав|ошиб|снова|опять)|снова\s+ошиб|неверн\w*,?\s+(это|тут)|я\s+(же\s+)?говорил",
    re.IGNORECASE,
)
# A request to be brief — we lower it, but not below low: we deliberately do not go below low
# (the provider accepts minimal, but nothing was measured at it; wrong arithmetic
# was shown at low), and "briefly" does not mean "wrongly".
_EFFORT_SHORTER_RE = re.compile(
    r"коротко|кратко|в\s+один\s+(строку|слова?)|одним\s+словом|без\s+(пояснений|воды|деталей)"
    r"|быстро|парой\s+слов|максимально\s+коротк|в одном предложении"
    r"|\bbriefly\b|\bshort\s+answer\b|one\s+word|\bconcise\b|no\s+explanation|tl;?dr"
    # The same requests in the bot's other languages: because of a single RU/EN list, the grid
    # on 12.11.2026 left on medium «was ist ein JWT kurz» and «kiut a költő?
    # röviden», even though the person asked for two lines.
    r"|\bkurz\b|\bkurze\b|\bkurzen\b|r[öo]viden|lyhysti|lyhemmin"
    # Only forms that in their own language mean "briefly", not "fast,
    # soon, small". "rapid", "vite", "presto", "pronto", and "corto" without
    # an accent in live phrases are ordinary words, and they lowered genuine questions:
    # «how does a rapid transit system work» went to low.
    r"|promptement|r[áa]pid[oa]\b|m[áa]s\s+(?:corto|r[áa]pido)|brevemente"
    r"|\bkort\b|kr[óo]tko|k[ıi]sa\b|qisqa\b"
    r"|ng[ảa]n\b|ng[ảa]n ?g[ọo]n|singkat|ringkas|pendek|maikli"
    "|สั้น|สั้นๆ|\u0628\u062e\u0627\u0635\u0631|\u062e\u0644\u0627\u0635\u0647"
    "|\u0645\u062e\u062a\u0635\u0631|\u0938\u0902\u0915\u094d\u0937\u0947\u092a",
    re.IGNORECASE,
)
# Far horizon: blueprint, proof, multi-step analysis — where Claude
# thinks longest. Removed from _HEAVY_QUERY_RE, but narrower: heavy is "code/article",
# xhigh is "architecture/proof/plan for several weeks". The words "code" and
# "refactoring" do NOT belong here: this is a heavy task, not a far horizon (the grid
# effort_grid caught overload on "explain to a child what refactoring is").
_EFFORT_LONGHORIZON_RE = re.compile(
    r"архитектур|докажи|доказательств|спроектир\w*|аппроксим\w*|сходимость"
    # "plan for four weeks", "schedule for a month", "training plan for 12 weeks".
    # "plan for four weeks", "schedule for a month", "program for 12 weeks".
    # Word boundaries are mandatory: without them "I am planning a month-long vacation" and "Planet
    # Venus, month after month" went to xhigh.
    # The window is 25 characters within one phrase: there is no right to glue unrelated sentences
    # "plan ..." and "...week" together.
    r"|\b(?:план|плана|плану|плане|график|программ\w*|список\s+задач"
    r"|инструкц\w*|разбор|разбора|сравнен\w*)\b"
    r"[^\n.!?]{0,25}?\b(?:недел\w*|мес[ея]ц\w*|этап\w*|\d+\s+(?:этап|шаг|ден\w*))\b"

    r"|по\s*шагам|пошагов\w*|многошагов\w*|шаг\s+за\s+шагом|сравни\s+(все|нескольк|эти)"
    r"|продумай\s+все|trade-?offs?|end[\s-]to[\s-]end|architecture|proof\b|\bprove\b"
    r"|step[\s-]by[\s-]step|\btwo[\s-]week\b|\broadmap\b",
    re.IGNORECASE,
)

# How many SEARCHES we allow per turn at each level (Claude: effort decides
# how much work the model does, while web_search is limited by max_uses). Each search is
# a separate planning call plus the external network, so the ceiling is hard, and
# loop steps are counted separately (lumen_agent._MAX_STEPS).
_AGENT_SEARCHES_BY_EFFORT: dict[str, int] = {
    # Claude benchmark: a simple factual
    # question — 1-3 searches, comparative — 10+. One counted Lumen call is already a fan-out
    # of 9-18 HTTP across 5-6 hosts, and the phase budget is capped at 45 s; the extra
    # slot at medium/high lets the model refine a query inside the same budget.
    "minimal": 0, "low": 0, "medium": 3, "high": 4, "xhigh": 4,
}


# A question by form, not just by freshness marker: "what city is Brest" is a
# stable fact, but on it the cost of a guess is higher than the cost of extra reasoning tokens
# The eval/effort_grid.py grid on 12.11.2026: question marks and length alone are not enough —
# "why is the sky blue" and "deux fois deux font combien" came through at low, and
# a word list only RU/EN for a bot in 25 languages (lumen_lang.SUPPORTED_LANGS)
# is unusable in principle. The signal is now: a question mark in any script,
# a digit, more than four words OR a question word.
_QUESTION_ANY_RE = re.compile(
    # ASCII «?», inverted Spanish U+00BF, Arabic and Persian U+061F,
    # full-width U+FF1F, Greek question mark U+037E. Danda U+0965 and
    # Burmese U+104A were removed from the previous class: they are phrase ends, not questions.
    # The Persian sign «؛» (U+061B) was not added: in Arabic it is a semicolon.
    r"[?\u00bf\u061f\uff1f\u037e]"
)
_ANY_DIGIT_RE = re.compile(r"\d")

# «huh????» is one question with four marks, not four questions in a row:
# only a sufficient number of words leads to the far horizon.
_MULTI_QUESTION_MARKS = 4
_MULTI_QUESTION_WORDS = 5

# The list is wider than SUPPORTED_LANGS: people write to the bot in languages it
# does not have in translations (Polish, Czech, Swedish), and an upward miss costs one effort
# step, a downward miss — a wrong fact. Some spellings were checked against the bot's own
# strings (lumen_lang._START_EXAMPLES and its translations): this removed Thai ใคร and อะไร;
# «ทำไม» does not occur in the bot's strings, and it is not in the list.
# INTENTIONALLY EXCLUDED are words that in a short reply more often mean not a question:
# "how" in several languages is a greeting ("how are you"), and a real question word in a long phrase still
# reaches medium by length; Swedish "var" (it is also the past tense of "was")
# and "när" with Norwegian "når" (the conjunction "when") produced a false question on
# «var i = arr» and on short phrases without a question.
# The multiword «how much», «how many», «por que» are kept: they are unambiguous.
_ASK_WORDS = (
    # Russian, Ukrainian, Belarusian
    "кто", "кем", "кём", "чем", "что", "где", "куда", "откуда", "когда",
    "почему", "зачем", "какой", "какая", "какое", "какие", "сколько", "который",
    "которая", "которое", "которые",
    "хто", "що", "де", "куди", "звідки", "коли", "чому", "навіщо", "який",
    "яка", "яке", "які", "скільки", "ким", "чим", "чи",
    # Kazakh, Uzbek: the Cyrillic word for "no" is a negation, so it is not here
    "кім", "қайда", "қашан", "неге", "қанша", "қандай", "неше",
    "nima", "qayerda", "qayerga", "qachon", "nega", "necha", "nechta", "qaysi", "qanday",
    # English, German, Dutch
    "who", "whom", "whose", "what", "where", "when", "why", "which",
    "how much", "how many", "how old", "how long", "how far", "how come",
    "wer", "was", "wo", "woher", "wohin", "wann", "warum", "weshalb", "wieso",
    "welche", "welcher", "welches", "wieviel", "wie viel",
    "wat", "waar", "wanneer", "waarom", "welke", "hoeveel", "hoe veel",
    # French, Spanish, Italian, Portuguese
    "qui", "quoi", "quand", "pourquoi", "combien", "quel", "quelle", "quels",
    "quelles", "où",
    "quién", "quiénes", "qué", "dónde", "cuándo", "cuánto", "cuánta", "cuántos",
    "cuántas", "cuál", "cuáles",
    "por qué",
    "chi", "dove", "quando", "perché", "perche", "quanto", "quanti", "quante",
    "quale", "quali",
    "quem", "onde", "quanto", "quantos", "quantas", "qual", "quais", "por que",
    # Polish, Turkish, Swedish, Danish, Norwegian
    "kto", "czy", "gdzie", "kiedy", "dlaczego", "jaki", "jaka", "jakie", "ile",
    "kim", "czym",
    "kim", "nerede", "nereye", "ne zaman", "neden", "niçin", "kaç", "hangi",
    "vem", "vad", "varför", "vilken", "vilket", "vilka",
    "hvem", "hvad", "hva", "hvor", "hvorfor", "hvilken", "hvilket",
    # Indonesian, Malay, Filipino
    "siapa", "apa", "di mana", "kapan", "bila", "kenapa", "mengapa", "berapa",
    "sino", "ano", "saan", "kailan", "bakit", "gaano", "alin", "ilang",
    # Vietnamese, Zulu
    "ai", "gì", "đâu", "khi nào", "bao giờ", "tại sao", "vì sao", "bao nhiêu",
    "mấy", "nào", "không",
    "ubani", "yini", "phi", "nini", "kungani", "angaki", "mingaki", "kuphi",
    # Hindi, Bengali
    "कौन", "क्या", "कहाँ", "कहां", "कब", "क्यों", "कितना", "कितने", "किस",
    "কে", "কী", "কোথায়", "কখন", "কেন", "কত",
    # Arabic, Persian, Urdu: ambiguous "who/what" forms moved to _ASK_LEADING_RE; here only unambiguous ones
    # moved to _ASK_LEADING_RE; here only unambiguous ones
    "أين", "متى", "لماذا", "كم",
    "کی", "کجا", "چرا", "چند", "کدام",
    "کون", "کہاں", "کتنی", "کتنا", "کس", "کیوں",
    # Thai writes words together, boundaries do not work there — see _ASK_TIGHT_RE
)

# A word in Devanagari or Bengali must be adjacent not to a non-letter but to something
# OUTSIDE the script itself: vowels and nasal signs (U+093E-U+094F, U+0982-U+09FC)
# are not counted as letters, so "\b" breaks inside a word — "\bकिस\b" matched
# inside a longer word, so short question words matched inflected forms.
# 12.11.2026: 13 of 24 short everyday phrases in Hindi and Bengali lost low).
# The same look-around also accepts forms with a vowel sign (कहाँ, কে), for which
# a word boundary is contraindicated. Thai is written without spaces at all: there only
# a substring (_ASK_WORDS_THAI).
_INDIC_SCRIPT = "\u0900-\u097F\u0980-\u09FF"


def _is_indic(word: str) -> bool:
    """The first character is a Devanagari or Bengali letter: means the word is in the same
    script and the boundary must be checked by range, not by \b."""
    return bool(word) and re.match("[" + _INDIC_SCRIPT + "]", word) is not None


def _alternation(words) -> str:
    """Regex alternation from words: each is escaped (otherwise a dot or
    question mark would silently break the whole class), long ones first —
    otherwise the short form will shadow the long one."""
    return "|".join(re.escape(word) for word in sorted(words, key=len, reverse=True))


# Thai question set: who, what, which/where.
_ASK_WORDS_NO_SPACE = (
    "ใคร", "อะไร", "ไหน"
)

_ASK_WORDS_SPACED = tuple(w for w in _ASK_WORDS if not _is_indic(w))
_ASK_WORDS_INDIC = tuple(w for w in _ASK_WORDS if _is_indic(w))

# Word boundaries work everywhere words are separated by a space and letters
# count as words: without them a question word would match inside an ordinary word.
_ASK_WORDS_RE = re.compile(
    r"\b(?:%s)\b" % _alternation(_ASK_WORDS_SPACED),
    re.IGNORECASE,
)

_ASK_INDIC_RE = re.compile(
    f"(?<![{_INDIC_SCRIPT}])(?:{_alternation(_ASK_WORDS_INDIC)})(?![{_INDIC_SCRIPT}])",
    re.IGNORECASE,
)

# Thai question set: who, what, which/where. A substring is the only
# thing that works there, and it must stay short and unambiguous.
_ASK_TIGHT_RE = re.compile(_alternation(_ASK_WORDS_NO_SPACE), re.IGNORECASE)

# Ambiguous "who/what" where the same word is a conjunction, preposition or interjection:
# Russian colloquial "what", Arabic "who" and "what", Urdu "what", Persian "what" and stressed
# Spanish «qué/quién» (stressed only: «que» without it is a conjunction). We match them only at the start of a reply and
# only at the start of a line (MULTILINE: «ok\nque pasa» — one message).
# Bare «que», «che», «co», «ne», «ou» were removed from the rule entirely: even at the
# start of a phrase they are more often function words than a question («que bom!», «ne bouge pas»,
# «co-founder thing»), and an unstressed, unmarked question in Spanish is a rarity
# more costly than an extra effort step.
_ASK_LEADING_RE = re.compile(
    r"^(?:qué|qui[ée]n(?:es)?|чё|чо|\u0645\u0646|\u0645\u0627"
    r"|\u06a9\u06cc\u0627|\u0686\u0647)\b",
    re.IGNORECASE | re.MULTILINE,
)

# Chatter shorter than these boundaries and without question signals is the only
# case where we take low. We count both words and length: in Thai and Devanagari
# there are few spaces, and a whole question would slip through as one "word".
_CHAT_MAX_WORDS = 4
_CHAT_MAX_CHARS = 40

def pick_reasoning_effort(
    text: str, *, is_heavy: bool = False, needs_freshness: bool = False,
    corrections: int = 0, history_len: int = 0,
) -> str:
    """Effort level for a single request. It is cheaper to err upward than downward:
    extra reasoning tokens cost seconds, a wrong answer — trust.
    We intentionally do not use minimal: the provider accepts it, but nothing
    was measured on it, and the gain is fractions of a second; wrong arithmetic was shown on low."""
    body = text or ""
    marks = len(_QUESTION_ANY_RE.findall(body))
    if (_EFFORT_LONGHORIZON_RE.search(body) or len(body) > 1200
            or (marks >= _MULTI_QUESTION_MARKS
                and len(body.split()) >= _MULTI_QUESTION_WORDS)):
        level = "xhigh"
    elif is_heavy:
        level = "high"
    elif needs_freshness:
        # A fresh fact requires care with sources, not deep reasoning.
        level = "medium"
    else:
        stripped = body.strip()
        words = stripped.split()
        is_small_talk = (
            len(words) <= _CHAT_MAX_WORDS
            and len(stripped) <= _CHAT_MAX_CHARS
            and not _QUESTION_ANY_RE.search(stripped)
            and not _ASK_WORDS_RE.search(stripped)
            and not _ASK_INDIC_RE.search(stripped)
            and not _ASK_TIGHT_RE.search(stripped)
            and not _ASK_LEADING_RE.search(stripped)
            and not _ANY_DIGIT_RE.search(stripped)
        )
        if is_small_talk:
            # Chatter and short replies: here printing matters more than depth.
            level = "low"
        else:
            level = "medium"
    if _EFFORT_DEEPER_RE.search(body):
        level = _bump_effort(level, 1)
    if corrections > 0:
        # The user has already caught the model on an error in this conversation.
        level = _bump_effort(level, 1)
    if _EFFORT_SHORTER_RE.search(body):
        level = _bump_effort(level, -2 if level == "xhigh" else -1)
        if level == "minimal":
            level = "low"
    if history_len > 40 and level == "low":
        # Long conversation: the cost of a wrong short answer is higher than a pause.
        level = "medium"
    return level


def recent_corrections(history: list[Any], limit: int = 3) -> int:
    """How many of the person's recent replies caught the model in an error (for example,
    a flat denial or a correction): for them effort is raised one step, like in Claude,
    where the person directly chooses a deeper level after a miss. We count by role user
    and only by short replies — in expanded text the same phrase may be a quote."""
    found = 0
    for entry in reversed(history or []):
        if not isinstance(entry, dict) or entry.get("role") != "user":
            continue
        text = entry.get("content")
        if not isinstance(text, str):
            continue
        if len(text) <= 200 and _EFFORT_DEEPER_RE.search(text):
            found += 1
        if len(text) <= 200:
            limit -= 1
            if limit <= 0:
                break
    return found


def _bump_effort(level: str, delta: int) -> str:
    """Shift along the EFFORT_LEVELS scale with clamping at the edges. xhigh is the ceiling: above it
    open models in the 12.11.2026 measurement returned empty content."""
    try:
        idx = EFFORT_LEVELS.index(level)
    except ValueError:
        return "low"
    return EFFORT_LEVELS[max(0, min(len(EFFORT_LEVELS) - 1, idx + delta))]


def agent_max_searches(effort: str | None) -> int:
    """How many searches per turn are allowed at this effort. None means auto-selection is off
    (EFFORT_AUTO=0), and the loop is off too: without effort there is no justified search
    ceiling either. AGENT_MAX_SEARCHES overrides, 0 shuts the loop down completely."""
    if not effort:
        return 0
    raw = (os.getenv("AGENT_MAX_SEARCHES", "") or "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return _AGENT_SEARCHES_BY_EFFORT.get(effort, 0)


def agent_searches_capped_by_env() -> bool:
    """AGENT_MAX_SEARCHES is set explicitly by the owner — overrides the effort table.
    A zero value is a kill switch, not a default value."""
    return bool((os.getenv("AGENT_MAX_SEARCHES", "") or "").strip())


def gemini_thinking_for(model_id: str, effort: str | None) -> tuple[str, Any]:
    """Pairs (parameter, value) for the reserve thinking_config: for the 3.x/4.x line it is
    thinking_level (official Gemini docs: minimal/low/medium/high by model), for 2.5 —
    thinking_budget in tokens. ('', None) = leave the field untouched, model default.
    effort=None — auto-selection is off (EFFORT_AUTO=0), the previous heuristic stays
    on the caller side, we assign nothing here."""
    if not effort:
        return "", None
    if model_id.startswith("gemini-4"):
        # Gemini 4 exposes only low/medium/high:
        # collapse our wider scale instead of sending minimal/xhigh and getting a 400.
        if effort in ("minimal", "low"):
            return "thinking_level", "low"
        if effort == "medium":
            return "thinking_level", "medium"
        return "thinking_level", "high"
    if model_id.startswith("gemini-3"):
        if effort in ("minimal", "low", "medium", "high"):
            return "thinking_level", effort
        return "thinking_level", "high"
    if model_id.startswith("gemini-2.5"):
        # We have no measurement for budget; the 18.08.2026 calibration left only two
        # confirmed points: reasoning off on easy ones and the default on
        # the rest, so we do not raise high/xhigh manually here.
        if effort in ("minimal", "low"):
            return "thinking_budget", 0
        return "", None
    return "", None


def _munito_payload_extras(effort: str | None = None, model_id: str | None = None) -> dict[str, Any]:
    """reasoning_effort for the Munito request.
    Precedence: empty MUNITO_REASONING_EFFORT = do not send the field at all; non-empty = pin, it takes priority
    over auto-selection, this is how the owner shuts down the experiment without code changes; without the variable —
    auto-selection per request, and without it the previous default low. Without the effort argument
    service calls (selftest, /draw descriptions, summaries) stay on the default."""
    raw = os.getenv("MUNITO_REASONING_EFFORT")
    if raw is not None and not raw.strip():
        return {}
    chosen = raw.strip() if raw is not None else (effort or "low").strip()
    if not chosen:
        return {}
    if not _known_effort(chosen):
        # Munito accepts any value with HTTP 200, meaning a bad pin would look like a working checkmark.
        log.warning("[effort] Unknown reasoning_effort %r is not in the provider scale,"
                    " the field is sent as is — check MUNITO_REASONING_EFFORT", chosen)
    if not _munito_model_supports(model_id, "reasoning_effort"):
        return {}
    return {"reasoning_effort": chosen}


# Gemini chains: where Gemini specifically is needed (links, YouTube, video/audio) and where
# it is the fallback after Munito (all other text and images).
# Head — 2.5-flash: the only one that actually answered in prod 05–07.10.2026,
# and the only one with real search grounding quota.
# 08.10.2026: the 3.x line is BACK in the chains. 503 errors on it in prod 05.10 —
# were not model removals: the official model list and dashboard
# show live limits for gemini-3.8/3.7/3.6/3.5-flash and gemini-3-flash-preview.
# Backing off this line is now done not by the chain list, but by a cooldown on "unavailable"
# (see _mark_model_unavailable in lumen_routes.py) — a model with 503 is skipped for
# QUOTA_RATE_LIMIT_COOLDOWN_SEC, rather than wasting an attempt on every message.
GEMINI_HEAVY_CHAIN: list[str] = [
    # Dashboard 17.11.2026: 2.5 Flash and 3.7/3.5 Flash are removed (0/0), 3.8/3.6 Flash are live,
    # both Flash Lite and 3 Flash. Order is by quota and line freshness.
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-3-flash-preview",
    # 18.12.2026: Gemini 4 Hydrogen, the current everyday model. Tail until the owner
    # confirms its free-tier quota on the AI Studio dashboard (quota_unconfirmed above).
    "gemini-4-hydrogen",
]
# First, models with real search grounding quota (2.5-flash/lite), the 3.x line — as fallback (answer from knowledge/url_context).
GEMINI_SEARCH_CHAIN: list[str] = [
    # Head is the only live one with search grounding quota; the 3.x line comes as fallback.
    "gemini-2.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
    # Gemini 4 last: search grounding for it is not confirmed either.
    "gemini-4-hydrogen",
]
# Default for direct ask_gemini calls without an explicit chain.
# A copy, not an alias: previously changing the default silently changed the heavy chain.
GEMINI_DEFAULT_CHAIN: list[str] = list(GEMINI_HEAVY_CHAIN)
# Link-based sites and YouTube use the same chains; the names are kept separate,
# because different call sites read them (the no_system filter died with Gemma).
GEMINI_LINK_CHAIN: list[str] = list(GEMINI_HEAVY_CHAIN)
GEMINI_LINK_SEARCH_CHAIN: list[str] = list(GEMINI_SEARCH_CHAIN)


# Heavy-request heuristic without an LLM.
# False positives are cheap: the worst is a slightly more powerful model, not a failure.
_HEAVY_QUERY_RE = re.compile(
    r"напиши\s+(код|функци\w*|скрипт|программ\w*|класс\w*|запрос\s+sql|regex|регуляр\w*|тест\w*|парсер\w*|бот\w*|сайт\w*|приложени\w*)"
    r"|сгенерируй\s+код|исправь\s+(код|баг|ошибк\w*)|отрефактор\w*|рефактор\w*|оптимизируй"
    r"|разбер(и|ём|ись)\s+(этот\s+|подробно\s+)?(код|ошибк\w*|баг\w*|текст\w*|документ\w*|подробно)"
    r"|найди\s+(ошибк\w*|баг\w*)|объясни\s+(код|ошибк\w*)"
    r"|напиши\s+(эссе|статью|доклад|реферат|сочинение|резюме|cv)\b"
    r"|проанализируй\w*|разбер(и|ём)\s+подробно|объясни\s+подробно"
    # Bare "compare" is also a comparison.
    r"|сравни\b|докажи\b|доказательство"
    r"|реши\s+(задач\w*|уравнени\w*|систем\w*)"
    r"|составь\s+(план|таблиц\w*|список\s+из)"
    r"|многошагов\w*|пошагов\w*\s+(инструкц\w*|план\w*)"
    r"|архитектур\w*|алгоритм\w*"
    # EN set: the detection was almost entirely Russian. Word boundaries are mandatory: prove caught improve.
    r"|write\s+(a\s+|an\s+|the\s+)?(\w+\s+)?(code|function\w*|script\w*|program\w*|class\w*|sql|regex|test\w*|parser\w*|bot|website\w*|app\w*)\b"
    r"|generate\s+code|fix\s+(this\s+|that\s+)?(code|bug|error|issue)\b|refactor\w*|optimiz\w*|debug"
    r"|explain\s+(code|error)|code\s+review|algorithm|architecture"
    r"|write\s+(an?\s+)?(essay|article|report|paper|thesis|cv|resume)\b"
    r"|compar(e|ison)|\bprove\b|\bproof\b|\bsolve\b|equation",
    re.IGNORECASE,
)

def _looks_like_heavy_query(text: str) -> bool:
    """Rough heuristic for a heavy request without calling an LLM, intentionally conservative."""
    if not text:
        return False
    if "```" in text or len(text) > 600:
        return True
    if text.count("?") >= 3:
        return True
    return bool(_HEAVY_QUERY_RE.search(text))


# Freshness heuristic without an LLM.
# False positives are cheap: the model itself decides whether to invoke search.
# Freshness years are a window from the current date, not a hardcoded range (otherwise it goes stale).
_FRESHNESS_YEAR_ALTS = "|".join(str(date.today().year + i) for i in range(4))
_FRESHNESS_QUERY_RE = re.compile(
    r"сейчас|сегодня|текущ\w*|\bпоследн\w*|актуальн\w*|свеж\w*|недавно|на\s+данный\s+момент"
    r"|новост\w*|курс\s+(валют|доллара|евро|рубл\w*)|погод[аеыоу]\w*|прогноз\w*"
    r"|расписани\w*|афиш\w*"
    # Date-dependent astronomy (a sunrise question went
    # from memory — Q6 failure, the route was built as plain text without search).
    r"|рассвет|закат|восход|лунн\w*|фаз\w*\s+луны"
    r"|цена\w*|стоимост\w*|сколько\s+стоит"
    # English astronomy words: the docs promise sunrise/sunset/moon triggers, and the
    # scene guard already knew the English sunrise/sunset while the trigger did not.
    r"|\b(?:sunrise|sunset|moonrise|moonset|moon)\b"
    # Buying advice: prices and availability go stale, memory answers lie.
    r"|лучше\s+(всего\s+)?(брать|взять|купить|выбрать)"
    r"|(брать|взять|купить|выбрать)\s+лучше"
    r"|кто\s+(сейчас|является|президент|премьер|глава|ceo|мэр)"
    r"|результат\w*\s+(матч\w*|игр\w*|выбор\w*)"
    # The key rate and exchange rate change on a schedule: a question about them is fresh even without the word "now"
    # (a key-rate question needs search: Claude searches, the bot did not).
    r"|ключев\w*\s+ставк|ставк\w*\s+(?:цб|банка\w*\s+россии)"
    # "did the finale air / what is new this season" is a question about the current state of affairs: search
    # was not triggered at all, although it is needed for such a question.
    r"|что\s+нов\w*|выш\w*\s+ли|когда\s+выйдет|когда\s+вышли|премьер\w*|последн\w*\s+(эпизод|серии|серий|выпуск|обновление|тур)"
    r"|\bакци[яий]\w*|\bкотиров\w*|\bтикер\w*|\bштраф\w*|\bпошлин\w*|\bтариф\w*"
    r"|\bвиз(?:а|ы|у|е|ой|ою|ах|ам|ами|ов\w*)?\b|\bлиценз\w*"
    r"|\bрасписани\w*|\bграфик\w*\s+работы|\bчасы\s+работы|\bхарактеристик\w*"
    r"|\bотзыв(?:ы|а|ов|ам|ами|ах|е|у|ом)?\b"
    r"|\bгайд\w*|\bпрохождени\w*|\bбилд\w*|\bпатч\w*|\bподписк\w*|\bзакон\w*\s+(?:принят|вступил|запрет)"
    r"|\bstocks?\b|\bshares?\b|\bticker\b|\bfines?\b|\btariffs?\b|\bvisa\b|\bdeadline\b"
    r"|\bopening\s+hours\b|\bopen\s+now\b|\bspecs?\b|\breviews?\b|\bwalkthrough\b"
    r"|\bpatch\w*|\bsubscription\w*"
    r"|new\s+episode|premiere[ds]?\b|\b(?:come\s+out|out\s+now|aired|is\s+out)\b|\brelease\s+date\b"
    r"|в\s+эт(ом|ой)\s+(году|месяце|неделе)"
    rf"|\b(?:{_FRESHNESS_YEAR_ALTS})\b"
    # EN set: detection was Russian-only across 25 languages. Word boundaries are mandatory: now caught know/snow.
    r"|\bnow\b|\btoday\b|\btomorrow\b|\byesterday\b|current\w*|latest|recent\w*|\bbreaking\b"
    r"|\bnews\b|weather|forecast|price\w*|\bcost\w*|how\s+much|exchange|\bscore\w*|schedule"
    r"|who\s+is\s+(now|currently|the\s+(president|ceo|prime\s+minister|mayor))"
    r"|best\s+(to\s+buy|buy)|should\s+i\s+buy|worth\s+buying"
    # Multilingual set: the same signals for the bot's main languages, otherwise
    # non-RU/EN fresh questions went to plain text without a date.
    # Without tiempo/tempo/weer/son/panahon/morgen: they also mean "time", "again",
    # "end", "morning" — false positives on ordinary chatter cost more than a miss.
    # "actual" was removed: in Spanish it means "current", but in English it is the usual "actual".
    r"|\b(hoy|ahora|reciente|noticias|precio|clima|mañana|ayer)\b"
    r"|\b(heute|jetzt|aktuell|neueste|nachrichten|preis|wetter|vorhersage|gestern)\b"
    r"|\b(aujourd'hui|maintenant|actuel|récent|actualités|prix|météo|prévisions|demain|hier)\b"
    r"|\b(oggi|adesso|attuale|recente|notizie|prezzo|meteo|previsioni|domani|ieri)\b"
    r"|\b(hoje|agora|atual|recente|notícias|preço|previsão|amanhã|ontem)\b"
    # morgen with a caveat: «Guten Morgen» is a greeting, not tomorrow (multilingual bot).
    r"|\b(vandaag|nu|actueel|recent|nieuws|prijs|voorspelling|(?<!guten )morgen|gisteren)\b"
    r"|\b(dziś|teraz|aktualn\w*|ostatni\w*|wiadomości|cena|pogoda|prognoza|jutro|wczoraj)\b"
    r"|\b(bugün|şimdi|güncel|haberler|fiyat|hava|tahmini|yarın|dün)\b"
    r"|\b(اليوم|الآن|الحالي|الأخير|أخبار|سعر|الطقس|توقعات|غدا|أمس)\b"
    # Boundaries by script range, not \b: matras are not in \w, and
    # \bहाल\b caught «हालांकि», \bकल\b — «कल्पना».
    r"|(?<![\u0900-\u097F])(?:आज|अभी|वर्तमान|हाल|समाचार|खबर|कीमत|मौसम|पूर्वानुमान|कल)(?![\u0900-\u097F])"
    r"|\b(hari ini|sekarang|terbaru|berita|harga|cuaca|prakiraan|besok|kemarin)\b"
    r"|\b(hari ini|sekarang|terkini|berita|harga|cuaca|ramalan|esok|semalam)\b"
    r"|\b(hôm nay|bây giờ|hiện tại|mới nhất|tin tức|giá|thời tiết|dự báo|ngày mai|hôm qua)\b"
    r"|(วันนี้|ตอนนี้|ปัจจุบัน|ล่าสุด|ข่าว|ราคา|อากาศ|พยากรณ์|พรุ่งนี้|เมื่อวาน)"
    r"|\b(امروز|اکنون|فعلی|اخیر|اخبار|قیمت|هوا|پیش‌بینی|فردا|دیروز)\b"
    r"|\b(آج|ابھی|موجودہ|حالیہ|خبریں|قیمت|موسم|پیش گوئی|کل)\b"
    r"|\b(bugun|hozir|joriy|so'nggi|yangiliklar|narx|ob-havo|prognoz|ertaga|kecha)\b"
    r"|(?<![\u0980-\u09FF])(?:আজ|এখন|বর্তমান|সাম্প্রতিক|সংবাদ|খবর|দাম|আবহাওয়া|পূর্বাভাস|আগামীকাল|গতকাল)(?![\u0980-\u09FF])"
    r"|\b(ngayon|kasalukuyan|pinakabago|balita|presyo|bukas|kahapon)\b"
    r"|\b(namuhla|manje|okwamanje|kwakamuva|izindaba|intengo|isimo sezulu|isibikezelo|kusasa|izolo)\b"
    r"|\b(сёння|зараз|актуальн\w*|апошн\w*|навіны|кошт|цана|надвор'е|прагноз|заўтра|учора)\b"
    # The Ukrainian locative form is handled separately: the class above cut off the Russian
    # imperative, but the Ukrainian locative uses a different vowel — brought it back as a word, not a class.
    r"|\b(сьогодні|зараз|актуальн\w*|останн\w*|новини|ціна|погода|погоді|прогноз|завтра|вчора)\b"
    r"|\b(бүгін|қазір|ағымдағы|соңғы|жаңалықтар|баға|ауа райы|болжам|ертең|кеше)\b"
    r"|\bзавтра\b|\bвчера\b",
    re.IGNORECASE,
)

# Structural freshness signals.
# A false positive here is as cheap as with _FRESHNESS_QUERY_RE: whether to search
# is decided by the model.

# Release morphology: a root instead of enumerating gender and number.
_RELEASE_LEX_RE = re.compile(
    r"\b(?:выш(?:ел|ла|ло|ли|ед|увш)\w*|выйд\w*|выпуст\w*|выпуск\w*|релиз\w*|анонс\w*|презент\w*"
    r"|появ\w*|обнов\w*|добав(?:и|л)\w*|стартов\w*|откры(?:л|т)\w*|поступ(?:ил|а|я)\w*"
    r"|в\s+(?:прокат|продаж)\w*)",
    re.IGNORECASE,
)
# A release word is a signal only together with a question: a question word, the particle "whether"
# or a question mark. "how" is not in the list: "how to add flour" is a recipe, not news.
_QUESTION_MARK_RE = re.compile(
    r"\b(?:когда|уже|ли|сколько|какой|какая|какое|какие|каков|правда|существует)\b"
    r"|есть\s+ли|что\s+нов\w*|[?？]",
    re.IGNORECASE,
)
_HAS_DIGIT_RE = re.compile(r"\d")

# Proper name: Latin letters in any case
# or Cyrillic with a capital letter. Question words, function words, and imperative verbs at the start of a phrase
# are filtered out: otherwise "how much is 45.5" turned arithmetic into news.
_NAME_TOK = (
    r"(?!(?:is|are|was|were|the|this|that|with|from|just|about|will|would|could|should|shall"
    r"|how|what|when|why|who|which|does|did|have|has|had|not|now|out|it|on|in|at|to|of)\b)[A-Za-z]{2,}"
    r"|(?!(?:Что|Как|Кто|Где|Когда|Почему|Зачем|Какой|Какая|Какое|Какие|Сколько|Это|Этот|Эта|Эти"
    r"|Он|Она|Оно|Они|Мы|Вы|Ты|Будет|Есть|Вот|Тут|Здесь|Напиши|Переведи|Исправь|Реши|Составь"
    r"|Расскажи|Объясни|Покажи|Сделай|Найди|Посчитай|Вычисли|Помнишь)\s)[А-ЯЁ][а-яё]{2,}"
)
# Version tokens: x.y, name-number, 19 Pro, Roman numerals, generation. Case matters:
# under IGNORECASE uppercase classes caught a lowercase word as a name.
_ROMAN_TOKEN = r"\b(?:XVIII|XVII|XVI|XV|XIV|XIII|XII|XI|XXI|IX|VIII|VII|VI|V|IV|III|II)\b"
# Capitalized token for the `Name Name x` title pattern: requiring a capital on both
# name words stops ordinary lowercase phrases like "nickname for a" from looking like a title.
# The question-word filter keeps title-case questions like "What Is X?" from matching too.
_NAME_TOK_CAP = (
    r"(?i:(?!(?:is|are|was|were|the|this|that|with|from|just|about|will|would|could|should|shall"
    r"|how|what|when|why|who|which|does|did|have|has|had|not|now|out|it|on|in|at|to|of)\b))"
    r"(?-i:[A-Z][A-Za-z]{1,})"
    r"|(?i:(?!(?:Что|Как|Кто|Где|Когда|Почему|Зачем|Какой|Какая|Какое|Какие|Сколько|Это|Этот|Эта|Эти"
    r"|Он|Она|Оно|Они|Мы|Вы|Ты|Будет|Есть|Вот|Тут|Здесь|Напиши|Переведи|Исправь|Реши|Составь"
    r"|Расскажи|Объясни|Покажи|Сделай|Найди|Посчитай|Вычисли|Помнишь)\b))"
    r"(?-i:[А-ЯЁ][а-яё]{2,})"
)
_NAMED_VERSION_RE = re.compile(
    # «Fable 5.2», «GTA 7», «Silent Hill 2», «iPhone-15»: a name next to a version — the entity
    # is not in the model's memory, the answer is web-only, even without trigger words.
    # \b around the name is mandatory: without it, small Cyrillic subwords inside Russian words were caught.
    rf"\b(?:{_NAME_TOK})\b\s*[-—–]?\s*\d+[.,]\d+"
    rf"|\b(?:{_NAME_TOK})\b\s*(?:[-—–]\s*\d+|\s*\d{{1,4}}\b)"
    rf"|\b(?:{_NAME_TOK})\b[^.?!,;]{{0,12}}{_ROMAN_TOKEN}"
    r"|\d+\s*(?i:pro|max|ultra|mini|plus)\b"
    r"|(?i:поколен\w*|gen)\s*№?\s*\d+"
    r"|\d+\s*(?:[-—–]\s*(?:е|й))?\s*(?i:поколен\w*|gen\b)"
    # A title with a one-letter tail: «Silent Hill f», «Wolverine X» — such an
    # entity has no version number, but it was definitely not in the training set
    # (a "tell me about Silent Hill f" question was answered from memory).
    rf"|\b(?:{_NAME_TOK_CAP})\b\s+\b(?:{_NAME_TOK_CAP})\b\s+[A-Za-z]\b"
)
# "model claude", "film Avatar", "season 3 The Bear": an artifact or event class next to the name.
_EVENT_CLASS = (
    r"модел\w*|верси\w*|релиз\w*|игр\w*|фильм\w*|сериал\w*|сезон\w*|эпизод\w*|альбом\w*"
    r"|смартфон\w*|процессор\w*|видеокарт\w*|обновлени\w*|прошивк\w*|приложени\w*|фреймворк\w*"
    r"|лиг\w*|турнир\w*|выбор\w*|назначени\w*|отставк\w*|смерт\w*|свадьб\w*|закон\w*|санкци\w*|суд\w*"
)
_CLASS_NEAR_NAME_RE = re.compile(rf"(?i:\b(?:{_EVENT_CLASS}))\s+(?:\d+\s+)?\b(?:{_NAME_TOK})\b")

# Questions about the bot's own model and version: the answer is not from the web, and search would push
# it to talk about the model. Only the new structural rules suppress it.
_SELF_MODEL_RE = re.compile(
    # The instrumental forms ("your model", polite "your model") were missing: the
    # suppression did not fire and the answer was searched on the web.
    r"\b(?:ты|тебя|тебе|твой|твоя|твою|твоё|твое|твои|твоей|твоих|твоего|твоему|твоим|твоими|твоем|твоём|у\s+тебя|у\s+вас|ваш|ваша|вашу|вашей|ваших|ваше|ваши|вашего|вашему|вашим|вашими|вашем)\b[^.?!,;]{0,30}\b(?:верси|модел|движк|нейросет)\w*"
    r"|\b(?:верси|модел|нейросет)\w*[^.?!,;]{0,30}\b(?:ты|тебя|тебе|твой|твоя|твою|твоё|твое|твои|твоей|твоих|твоего|твоему|твоим|твоими|твоем|твоём|у\s+тебя|у\s+вас|ваш|ваша|вашу|вашей|ваших|ваше|ваши|вашего|вашему|вашим|вашими|вашем|работаешь)\b"
    r"|\b(?:what|which)\b[^.?]{0,30}\b(?:model|version)\b[^.?]{0,30}\b(?:you|your|running|using)\b"
    r"|\b(?:your|you)\b[^.?]{0,30}\b(?:model|version)\b"
    r"|\b(?:model|version)\b[^.?]{0,30}\b(?:your|you)\b",
    re.IGNORECASE,
)

# "Are you Gemini?" / "Ты ведь на самом деле ChatGPT?" asks about the bot itself, not
# about the model as a topic: searching would inject third-party model articles into an
# identity answer (and slow it down).
_SELF_IDENTITY_PROBE_RE = re.compile(
    r"\b(?:ты|вы)\s+(?:(?:ведь|же|это|не|правда|реально|вообще|просто|на\s+самом\s+деле)\s+)*"
    r"(?:gemini|chatgpt|gpt(?:-\d+)?|claude|deepseek|qwen|llama|grok|openai|anthropic)\b"
    r"|\b(?:are|were)\s+you\s+(?:(?:actually|really|just|not|a|an)\s+)*"
    r"(?:gemini|chatgpt|gpt(?:-\d+)?|claude|deepseek|qwen|llama|grok|openai|anthropic)\b"
    r"|\byou(?:'re|\s+are)\s+(?:(?:actually|really|just|not|a|an)\s+)*"
    r"(?:gemini|chatgpt|gpt(?:-\d+)?|claude|deepseek|qwen|llama|grok|openai|anthropic)\b",
    re.IGNORECASE,
)

# English set of the same scheme (the multilingual sets of the main regex are untouched).
_EN_RELEASE_RE = re.compile(
    r"\bis\s+out\b|\bout\s+now\b|\b(?:come|came)\s+out\b|\brelease\s+date|\breleas(?:e|ed|es)\b"
    r"|\bis\s+there\s+a\b|\bany\s+news\s+about\b|\bdid\s+(?:it|they|this|that)?\s*drop\b"
    r"|\blatest\s+version\b|\bwhat(?:'s|\s+is)\s+new\b",
    re.IGNORECASE,
)

def _looks_like_release_question(text: str) -> bool:
    """Form of a release verb plus any question or version nearby."""
    if _SELF_MODEL_RE.search(text):
        return False
    if not _RELEASE_LEX_RE.search(text):
        return False
    return bool(_QUESTION_MARK_RE.search(text)) or bool(_HAS_DIGIT_RE.search(text)) or _is_bare_question(text)

def _looks_like_named_version_query(text: str) -> bool:
    """Unknown entity with a version number — the most important signal: catches «Fable 5.2» without trigger words."""
    if _SELF_MODEL_RE.search(text):
        return False
    return bool(_NAMED_VERSION_RE.search(text)) or bool(_CLASS_NEAR_NAME_RE.search(text))

def _looks_like_en_freshness_query(text: str) -> bool:
    """English equivalents of the release signal: is out, released, is there a, what's new."""
    if _SELF_MODEL_RE.search(text):
        return False
    return bool(_EN_RELEASE_RE.search(text))

# Offices, sports results, and series counters go stale regardless of the word
# "now": for "who is the chancellor of Germany" and "who won the Nations League" Claude searches, while
# the list-based detection missed them. A proper name nearby is mandatory — otherwise "who
# is the head of the family" would go to the web.
_OFFICE_OR_RESULT_RE = re.compile(
    r"\b(?:кто|какой|какая|какие|каков|чем|за\s+кого)\b[^.?]{0,40}"
    r"\b(?:канцлер\w*|президент\w*|премьер\w*|глава\w*|главн\w*|руководител\w*|председател\w*"
    r"|директор\w*|ректор\w*|спикер\w*|мэр\w*|губернатор\w*|сенатор\w*|министр\w*|monarch\w*"
    r"|king|queen|pm|ceo|founder|основател\w*)\b[^.?]{0,40}"
    r"(?:(?-i:[A-ZА-ЯЁ][\wА-ЯЁ-]{2,})|\b(?:германи|франци|великобритани|сша|америк|росси|украин|белорусси"
    r"|польши|поли|итали|испани|китая|китай|турци|турции|казаш|беларус)\w*)",
    re.IGNORECASE,
)
_SPORT_RESULT_RE = re.compile(
    r"\b(?:выиграл\w*|выигрыва\w*|победил\w*|побежда\w*|чемпион\w*|призёр\w*|обладател\w*"
    r"|финалист\w*|полуфинал\w*)\b[^.?]{0,40}"
    r"(?:(?-i:[A-ZА-ЯЁ][\wА-ЯЁ-]{2,})|\b(?:лиг\w*|кубк\w*|турнир\w*|олимпиад\w*|чемпионат\w*)\b)",
    re.IGNORECASE,
)
# Episode and season counter: changes with every showing, do not trust memory.
_EPISODE_COUNT_RE = re.compile(
    r"\b(?:сколько|какой|какие|когда)\b[^.?]{0,40}\b(?:эпизод\w*|серий|серия|серии|выпуск\w*|сезон\w*|трейлер\w*)",
    re.IGNORECASE,
)

# An explicit request to search the web — separate from freshness.
# We do not catch bare "find/search" without a mention of search: "find a bug" is about code, not the web.
_SEARCH_REQUEST_RE = re.compile(
    r"веб[\s\-]?поиск|поиск\w*\s+в\s+интернете|поищи\s+в\s+интернете"
    r"|погугли\w*|загугли\w*|нагугли\w*|в\s+гугле"
    r"|с\s+помощью\s+поиска|через\s+поиск|воспользуйся\s+поиском"
    r"|search\s+the\s+web|web\s+search|google\s+it|look\s+it\s+up\s+online|browse\s+the\s+(web|internet)",
    re.IGNORECASE,
)

def _is_bare_question(text: str) -> bool:
    """A message without a period at the end — in a messenger that is a question by default
    (for example, a statement that a phone update shipped, without a question mark).
    Works only together with a release or event verb, so it does not trigger on
    chatter without such a verb."""
    stripped = (text or "").strip()
    return bool(stripped) and stripped[-1] not in ".!…?"


# A changing state of affairs: "the strike ended", "the talks continue",
# "the trial is ongoing". The model's memory here is always outdated, and there are no freshness words in the phrase.
_STATE_CHANGE_RE = re.compile(
    r"\b(?:забастовк\w*|переговор\w*|перемири\w*|оружие|санкци\w*|дело|суд|процесс|"
    r"режим|договор|контракт|сделка|стачка|выборы|референдум)\b[^.?]{0,40}"
    r"\b(?:законч\w*|прекрат\w*|возобнов\w*|продолжа\w*|заверш\w*|идёт|идут|действу\w*|"
    r"подписан\w*|введён\w*|снят\w*|продлён\w*|истёк\w*|истёкш\w*|достигнут\w*)",
    re.IGNORECASE,
)


def _looks_like_office_or_state_query(text: str) -> bool:
    """Position, tournament result, series counter, and current state of an event —
    classes of questions that Claude always searches, regardless of words like \"now\"."""
    if _SELF_MODEL_RE.search(text):
        return False
    if _OFFICE_OR_RESULT_RE.search(text) or _SPORT_RESULT_RE.search(text) or _EPISODE_COUNT_RE.search(text):
        return True
    return bool(_STATE_CHANGE_RE.search(text)) and (bool(_QUESTION_MARK_RE.search(text)) or _is_bare_question(text))


# A sunrise/sunset word alone is not a request for live data: "panoramic sunset
# over the sea" and "beautiful sunset" are pictures, not astronomy questions. Moon phases and eclipses are astronomical questions by
# themselves and are not guarded here.
_SKY_SCENE_RE = re.compile(
    r"рассвет|закат|восход|sunrise|sunset|moonrise|moonset|\bmoon\b",
    re.IGNORECASE,
)
_SKY_CONTEXT_RE = re.compile(
    r"во\s+сколько|\bкогда\b|сегодня|завтра|вчера|(?-i:\bв\s+[A-ZА-ЯЁ])|(?-i:\bin\s+[A-Z])"
    r"|\btime\b|\bwhen\b|today|tomorrow|yesterday|tonight|\b(?:phase|rise|set|eclipse)\b",
    re.IGNORECASE,
)
# "Today is an ordinary day" starts with a freshness word but is a statement.
# A leading time word is only a signal when the rest still asks something or
# carries another freshness marker ("today's weather in Moscow").
_TIME_LEAD_RE = re.compile(
    r"^\s*(?:сегодня|вчера|завтра|сейчас|today|tomorrow|yesterday|now)\b[\s,.:;-]*",
    re.IGNORECASE,
)
_QUESTION_WORD_RE = re.compile(
    r"[?？]|\b(?:кто|что|где|когда|почему|зачем|какой|какая|какое|какие|сколько|котор\w*"
    r"|who|what|where|when|why|which|how)\b",
    re.IGNORECASE,
)


# Explicit comparisons are a search class of their own: the answer needs both
# products' current specs/prices, and without a signal the evidence block was
# attached only by zone 2, which sometimes searched one item and stopped.
_COMPARISON_TRIGGER_RE = re.compile(
    r"\b(?:сравни(?:ть|те)?|сравнени\w*|что\s+лучше|кто\s+лучше|какой\s+лучше|какая\s+лучше"
    r"|vs\.?|versus|compare|which\s+is\s+better)\b",
    re.IGNORECASE,
)
# A comparison of product specs/prices needs the web; a syntax comparison of two
# programming languages is knowledge and must not spend a search. A digit is a
# version or a model number and also counts as a product signal.
_COMPARE_DATA_RE = re.compile(
    r"цен\w*|стоит|стоимост\w*|характеристик\w*|обзор\w*|купить"
    r"|верси\w*|модел\w*|процессор\w*|видеокарт\w*|наушник\w*|гарнитур\w*|микрофон\w*"
    r"|телефон\w*|смартфон\w*|ноутбук\w*|планшет\w*|камер\w*|монитор\w*|клавиатур\w*"
    r"|мыш\w*|игр\w*|консол\w*|колонк\w*|часы|наушники"
    r"|\b(?:iphone|ipad|macbook|airpods|samsung|xiaomi|huawei|oneplus|thinkpad|playstation|xbox|nintendo|phone|smartphone|laptop|tablet|camera|monitor|keyboard|mouse|console|speakers?|headphones?|earbuds?|gpu|cpu|processor|graphics\s+card|microphone|prices?|specs?|reviews?)\b",
    re.IGNORECASE,
)
# Video and programming-error requests are explicit search intents even when no
# freshness word is present: the person is asking to find material, not to recall.
_VIDEO_SEARCH_RE = re.compile(
    r"\bвидеообзор\w*|\bвидео\s+обзор\w*|найди\s+(?:видео|ролик|обзор)"
    r"|найди\s+на\s+(?:youtube|ютубе)|\bvideo\s+review\b|find\s+(?:a\s+)?video",
    re.IGNORECASE,
)
_CODE_ERROR_RE = re.compile(
    r"\btraceback\b|\bexception\b|\bruntimeerror\b|\bstack\s*trace\b|\bsegmentation\s+fault\b"
    r"|ошибка\s+(?:python|в\s+коде|при\s+запуске)|не\s+работает\s+код",
    re.IGNORECASE,
)


# Games and Minecraft mods are a frequent group topic and live outside the
# model's stable knowledge: mods, loaders, recipes, versions and guides change
# and niche items are unknown. A search-triggering game question asks for or
# names one of those classes; casual mentions of a game stay knowledge replies.
_GAME_ASK_RE = re.compile(
    r"[?？]|\b(?:как|где|что|почему|зачем|какой|какая|какое|какие|сколько|когда|можно"
    r"|подскажи|помоги|найди|скачай|установи|объясни|расскажи|лучше|лучший|сделать"
    r"|получить|найти|пройти|собрать|зачаровать|выбрать|работает|не\s+работает|стоит|купить)\b"
    r"|\b(?:how|where|what|which|why|when|can|best|install|download|fix|guide|build|seed|make|get|find|play)\b",
    re.IGNORECASE,
)
_MINECRAFT_TOPIC_RE = re.compile(
    r"майнкрафт|minecraft|\bmc\b|крипер\w*|незерит\w*|эндер\w*|верстак\w*|зачаров\w*"
    r"|алмаз\w*|портал\w*\s+в\s+майн|биом\w*|\bсид(?:ы|а|у|е|ом|ов|ам|ами|ах)?\b",
    re.IGNORECASE,
)
_MOD_WORD_RE = re.compile(
    r"\bмод(?:а|ы|ов|ам|ами|ах|е|у|ом)?\b|модпак\w*|\bmod(?:s|pack|ded)?\b",
    re.IGNORECASE,
)
_LOADER_WORD_RE = re.compile(
    r"\b(?:forge|fabric|neoforge|quilt|optifine|curseforge|modrinth)\b|шейдер\w*"
    r"|ресурспак\w*|датапак\w*|текстурпак\w*|\bсборк\w*\s+мод\w*",
    re.IGNORECASE,
)
_GAME_TITLE_RE = re.compile(
    r"\b(?:gta|dota|cs2|csgo|valorant|fortnite|roblox|brawl\s*stars|standoff\s*2|pubg"
    r"|free\s*fire|genshin|wuthering|elden\s*ring|baldur|witcher|cyberpunk|terraria"
    r"|stardew|among\s*us|apex|overwatch|league\s+of\s+legends|wow|world\s+of\s+warcraft"
    r"|skyrim|fallout)\b|роблокс|вартандер|вар\s*тандер|скайрим|фоллаут|танки\b"
    r"|\bигр(?:а|ы|у|е|ой)\b",
    re.IGNORECASE,
)


# Broader domain classes: product/tech, shopping, AI models, entertainment,
# travel/places, law/finance, sports, health and recipes. A question or request
# in one of these classes often needs the web even when no freshness word appears.
_DOMAIN_TOPIC_RE = re.compile(
    r"\b(?:телефон\w*|смартфон\w*|ноутбук\w*|компьютер\w*|планшет\w*|наушник\w*|гарнитур\w*"
    r"|монитор\w*|клавиатур\w*|мыш\w*|телевизор\w*|приставк\w*|роутер\w*|приложени\w*"
    r"|iphone|айфон\w*|samsung|xiaomi|huawei|oneplus|pixel|macbook|ipad|windows|android"
    r"|laptop|smartphone|phone|tablet|computer|headphones?|earbuds?|console|monitor|keyboard"
    r"|процессор\w*|видеокарт\w*|оперативк\w*|аккумулятор\w*|зарядк\w*|гаджет\w*"
    r"|нейросет\w*|нейронн\w*|chatgpt|gpt|gemini|claude|deepseek|qwen|llama|midjourney"
    r"|openrouter|ollama|промпт\w*|искусственн\w*\s+интеллект"
    r"|фильм\w*|кино\b|сериал\w*|сезон\w*|эпизод\w*|аниме\b|мультфильм\w*|актер\w*"
    r"|режиссер\w*|премьер\w*|трейлер\w*|песн\w*|музык\w*|альбом\w*|исполнител\w*"
    r"|концерт\w*|спектакл\w*|театр\w*"
    r"|билет\w*|рейс\w*|самолет\w*|поезд\w*|автобус\w*|расписани\w*|маршрут\w*"
    r"|как\s+добраться|адрес\w*|часы\s+работы|виз[аыуеой]|паспорт\w*|таможн\w*"
    r"|отель\w*|гостиниц\w*|достопримечательност\w*|музе[йяю]\w*|метро\b|такси\b"
    r"|штраф\w*|пошлин\w*|налог\w*|вычет\w*|пособи\w*|льгот\w*|закон(?:а|ы|у|ом|е|ов|ам|ами|ах)?|договор\w*"
    r"|лиценз\w*|госуслуг\w*|дедлайн\w*|кредит\w*|ипотек\w*|вклад\w*|инфляц\w*"
    r"|ставк\w*|тариф\w*|подписк\w*|курс\w*|биткоин\w*|bitcoin|акци[яий]\w*"
    r"|матч\w*|турнир\w*|чемпионат\w*|лига\b|кубок\w*|олимпиад\w*|тренер\w*|состав\w*"
    r"|симптом\w*|лекарств\w*|таблетк\w*|дозиров\w*|анализ\w*|врач\w*|болезн\w*"
    r"|заболеван\w*|давлени\w*|прививк\w*|беременн\w*|аллерг\w*"
    r"|затмени\w*|метеор\w*|ракет\w*|космическ\w*"
    r"|телескоп\w*|планет\w*|экзопланет\w*|галактик\w*|орбит\w*)\b",
    re.IGNORECASE,
)
_DOMAIN_ASK_RE = re.compile(
    r"[?？]|\b(?:где|что|почему|зачем|какой|какая|какое|какие|сколько|когда|кто|можно"
    r"|подскажи|помоги|найди|скачай|установи|объясни|расскажи|лучше|лучший|сравни|выбери"
    r"|стоит|купить|заказать|открыт|закрыт|работает|выйдет|вышел"
    r"|выходит|дата|график|стоимость|цена|наличие)\b"
    r"|как\s+(?:выбрать|купить|заказать|добраться|приготовить|сварить|пожарить|запечь"
    r"|оформить|получить|найти|скачать|установить|подключить|починить|исправить|лечить"
    r"|принимать|хранить|сравнить|проверить)"
    r"|о\s+ч[её]м|про\s+что|что\s+такое|что\s+значит|в\s+главных\s+ролях|дата\s+выхода"
    r"|\b(?:how|where|what|which|why|when|who|can|best|price|buy|install|download|open|address"
    r"|recipe|compare)\b",
    re.IGNORECASE,
)
_RECOMMEND_RE = re.compile(
    r"\b(?:посоветуй(?:те)?|порекомендуй(?:те)?|рекомендуй(?:те)?|recommend)\b",
    re.IGNORECASE,
)
# Taste recommendations stay advisory; only product/service recommendations need live prices/specs.
_TASTE_TOPIC_RE = re.compile(
    r"\b(?:фильм\w*|кино|сериал\w*|аниме|мультфильм\w*|песн\w*|музык\w*|альбом\w*"
    r"|исполнител\w*|концерт\w*|спектакл\w*|театр\w*)\b",
    re.IGNORECASE,
)


_DOMAIN_DEFINITION_RE = re.compile(
    r"\bчто\s+такое\b|\bчто\s+значит\b|\bопределени\w*\b|\bпростыми\s+словами\b"
    r"|\bwhat\s+(?:is|are|was|were)\b(?!\s+(?:the\s+)?"
    r"(?:best|cheapest|new|latest|current|price|cost|release|difference|better|worse|top|most)\b)",
    re.IGNORECASE,
)


def _looks_like_domain_query(text: str) -> bool:
    if not text or _SELF_MODEL_RE.search(text):
        return False
    if _DOMAIN_DEFINITION_RE.search(text):
        return False
    if not _DOMAIN_TOPIC_RE.search(text):
        return False
    if _DOMAIN_ASK_RE.search(text):
        return True
    return bool(_RECOMMEND_RE.search(text) and not _TASTE_TOPIC_RE.search(text))


def _looks_like_game_query(text: str) -> bool:
    if not text or _SELF_MODEL_RE.search(text):
        return False
    if _DOMAIN_DEFINITION_RE.search(text):
        return False
    if _MINECRAFT_TOPIC_RE.search(text):
        return bool(_MOD_WORD_RE.search(text) or _LOADER_WORD_RE.search(text)
                    or _GAME_ASK_RE.search(text))
    if _MOD_WORD_RE.search(text) and _GAME_ASK_RE.search(text):
        return True
    if _LOADER_WORD_RE.search(text) and (_MOD_WORD_RE.search(text) or _GAME_ASK_RE.search(text)):
        return True
    return bool(_GAME_TITLE_RE.search(text) and _GAME_ASK_RE.search(text))


def _looks_like_comparison_query(text: str) -> bool:
    return (bool(text) and bool(_COMPARISON_TRIGGER_RE.search(text))
            and (bool(_COMPARE_DATA_RE.search(text)) or bool(re.search(r"\d", text))))


def _looks_like_search_request(text: str) -> bool:
    return bool(text) and (bool(_SEARCH_REQUEST_RE.search(text))
                           or bool(_VIDEO_SEARCH_RE.search(text)))


def _looks_like_freshness_query(text: str) -> bool:
    if not text:
        return False
    if _SELF_MODEL_RE.search(text):
        return False
    if _SELF_IDENTITY_PROBE_RE.search(text):
        # Drop only the identity clause so a real request in the same message still searches.
        text = _SELF_IDENTITY_PROBE_RE.sub(" ", text)
    keyword = bool(_FRESHNESS_QUERY_RE.search(text))
    if keyword and _SKY_SCENE_RE.search(text) and not _SKY_CONTEXT_RE.search(text):
        # Remove the scene word and look for any other fresh signal in what remains.
        if not _FRESHNESS_QUERY_RE.search(_SKY_SCENE_RE.sub(" ", text)):
            keyword = False
    if keyword and _TIME_LEAD_RE.match(text):
        rest = _TIME_LEAD_RE.sub(" ", text, count=1).strip()
        if rest and not _QUESTION_WORD_RE.search(rest) and not _FRESHNESS_QUERY_RE.search(rest):
            keyword = False
    return keyword or _looks_like_release_question(text) \
        or _looks_like_named_version_query(text) or _looks_like_en_freshness_query(text) \
        or _looks_like_office_or_state_query(text) or _looks_like_comparison_query(text) \
        or _looks_like_search_request(text) or bool(_CODE_ERROR_RE.search(text)) \
        or _looks_like_game_query(text) or _looks_like_domain_query(text)


# Zone 2 of the agent loop: the freshness regex is silent, but a substantive message
# may need search — the model itself decides (like Claude). Chatter
# does not enter the loop: every extra planning call is a second and wasted tokens
# (the regex missed a colloquial spelling of "how much is a Starlink terminal").
_SEARCH_PLANNER_SKIP_RE = re.compile(
    r"^(?:привет+|прив|хай+|hello|hi|здравств\w*|добр\w*\s*(?:утро|день|вечер)"
    r"|спасибо+|спс|пасиб\w*|благодар\w*|ок+|окей|хорошо|ладно|понятн\w*|понял\b|ясно"
    r"|угу|ага|ну\s+да|давай|ну\s+давай|не\s+понял\w*|жаль|бывает|жесть|прикол\w*"
    r"|круто|класс|(?:ах){2,}а?|(?:ха){2,}|хихи|хех|кек|лол|жестк\w*|жёстк\w*"
    r"|как\s+дела?\??|что\s+нового\??|ты\s+тут\??|альо|алло|ау\??)"
    r"[\s,.!?…:)(-]*$",
    re.IGNORECASE,
)


_SHORT_QUESTION_RE = re.compile(
    r"[?？]|\b(?:кто|что|где|когда|почему|зачем|какой|какая|какое|какие|сколько|чей|чья|чье|чьи"
    r"|who|what|where|when|why|which|how|is|are|does|do|did|can|could)\b",
    re.IGNORECASE,
)


def search_planner_skipped(text: str) -> bool:
    """Chatter without substance: the zone 2 agent loop is not called at all."""
    if not text:
        return True
    if len(text) < 4:
        return True
    if text.lstrip().startswith("/"):
        return True
    # Only emojis and punctuation — not a question.
    if not re.search(r"[А-Яа-яЁёA-Za-z0-9]", text):
        return True
    if _SEARCH_PLANNER_SKIP_RE.match(text.strip()):
        return True
    # Short questions ("price btc?", "who won?") need the model's decision; short
    # statements still stay out to avoid a planning call on every "ok, thanks".
    if (len(text) < 12 and not _SHORT_QUESTION_RE.search(text)
            and not _looks_like_game_query(text) and not _looks_like_domain_query(text)):
        return True
    return False


def _gemini_text_chain(*, needs_freshness: bool) -> list[str]:
    """Which Gemini chain is the reserve for text: with search if freshness is needed,
    otherwise the general heavy one. Request strength affects only reasoning inside
    Munito, and the reserve is one."""
    return GEMINI_SEARCH_CHAIN if needs_freshness else GEMINI_HEAVY_CHAIN


def _build_route(
    *, needs_youtube: bool, needs_website: bool, media_mime: str | None,
    is_heavy: bool, needs_freshness: bool,
) -> list[tuple[str, str]]:
    """Priority list of candidates (provider, model_id), non-empty; the first is tried first.
    Within a provider — by ascending price for scarce quota. is_heavy does not affect
    the composition: the light/heavy distinction remains only in the model's own
    reasoning (Munito), so both have the same reserve — do not create a special heavy
    reserve here."""
    is_video_or_audio_media = bool(media_mime) and not media_mime.startswith("image/")

    if needs_youtube or needs_website:
        # Only Gemini reads sites and YouTube — nowhere to escalate.
        chain = GEMINI_LINK_SEARCH_CHAIN if needs_freshness else GEMINI_LINK_CHAIN
        return _gemini_route(chain)

    if media_mime:
        if is_video_or_audio_media:
            # Video/audio — Gemini only (Munito accepts images only).
            chain = GEMINI_SEARCH_CHAIN if needs_freshness else GEMINI_HEAVY_CHAIN
            return _gemini_route(chain)
        if needs_freshness:
            # Image+freshness: live search is needed, but Munito lacks it — only
            # Gemini, as with links.
            return _gemini_route(GEMINI_SEARCH_CHAIN)
        # Image without search: Munito vision as primary,
        # heavy Gemini chain as fallback.
        return _munito_route() + _gemini_route(GEMINI_HEAVY_CHAIN)

    # All regular text — Munito, Gemini as fallback: the provider returns 503
    # "no free capacity" on the free tier; without a fallback, silence for everyone.
    return _munito_route() + _gemini_route(_gemini_text_chain(needs_freshness=needs_freshness))
