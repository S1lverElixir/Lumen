"""lumen/agent_gemini.py — agentic search on the Gemini fallback: the model writes queries, and the bot executes web_search."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from typing import Any

from google.genai import types

from lumen.agent import (
    AgentTurnResult,
    WEB_SEARCH_TOOL,
    _MAX_STEPS,
    _MIN_STEP_BUDGET_SEC,
    _STEP_CALL_MAX_SEC,
    _clean_preamble,
    _norm_query,
    _parse_arguments,
    _safe_query_text,
)
from lumen.search import (fetch_web_snippets, format_snippets_for_prompt,
                         search_marker_requested, strip_search_marker,
                         web_search_agent_max_results, web_search_timeout_sec)

log = logging.getLogger("bot")


def gemini_agent_enabled() -> bool:
    """Disabled by default: the function-calling shape is confirmed by the SDK, but no live run has been done on the reserve head. Enabled by a Space variable."""
    return (os.getenv("GEMINI_AGENT_TURN_ENABLED", "0") or "").strip().lower() in ("1", "true", "on")


def _search_declaration() -> types.FunctionDeclaration:
    """Build the same tool schema as Munito.

    Name, description, and fields match so the prompt and model behavior do not
    depend on the provider.
    """
    fn = WEB_SEARCH_TOOL["function"]
    return types.FunctionDeclaration(
        name=fn["name"],
        description=fn["description"],
        parameters_json_schema=fn["parameters"],
    )


def _config(effort: str | None, model_id: str, *, memory_summary: str = "") -> types.GenerateContentConfig:
    from lumen import errors as lumen_errors
    from lumen import memory as lumen_memory
    from lumen.router_config import gemini_thinking_for

    kwargs: dict[str, Any] = {
        "tools": [types.Tool(function_declarations=[_search_declaration()])],
        "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
        "system_instruction": lumen_memory.system_prompt_with_memory(
            lumen_errors.get_system_prompt(model_id), {"memory_summary": memory_summary},
        ),
    }
    param, value = gemini_thinking_for(model_id, effort)
    if param == "thinking_level":
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=value)
    elif param == "thinking_budget":
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=value)
    return types.GenerateContentConfig(**kwargs)


def _call_query(call: Any) -> str:
    args = getattr(call, "args", None)
    if not isinstance(args, dict):
        args = _parse_arguments(args)
    query = args.get("query") or args.get("q") or ""
    return " ".join(strip_search_marker(query).split())[:200].strip() if isinstance(query, str) else ""


async def run_search_turn(
    *, chat_id: int, user_prompt: str, clean_prompt: str, model_id: str, effort: str | None,
    max_searches: int, status: Any = None, deadline: float | None = None,
    history_meta: dict | None = None, previous: str = "",
) -> AgentTurnResult:
    """Fallback Gemini loop: the model requests web_search, the bot searches, and the
    model refines. Evidence goes into the answering prompt as text (as with
    Munito): heads ignore a transcript containing function_call without the same
    tools.

    Graceful degradation is an invariant: any failure returns what was gathered
    with failed=True, and the call never causes the answer to the user to fail."""
    from lumen.app_context import APP
    from lumen import route_execution as lumen_routes
    from lumen import streaming as lumen_streaming

    result = AgentTurnResult()
    if max_searches <= 0 or not gemini_agent_enabled():
        return result
    meta = dict(history_meta or {})
    meta["attach_past"] = False
    try:
        contents = await lumen_routes._build_gemini_turn_contents(chat_id, user_prompt, history_meta=meta)
    except Exception as exc:
        log.warning("[agent-gemini] contents build failed: %s", exc.__class__.__name__)
        result.failed = True
        return result

    config = None
    from lumen import chat_state as lumen_chat_state
    memory_summary = lumen_chat_state._prompt_memory_summary(lumen_chat_state.get_state(chat_id))
    searches_left = max_searches
    empty_retries_left = 2
    by_query: dict[str, list[dict]] = {}
    while result.steps < _MAX_STEPS and searches_left > 0:
        if lumen_streaming._stream_stop_requested(chat_id):
            log.info("[agent-gemini] stopped by the user during the evidence phase")
            result.failed = True
            break
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        # Subtract the network fallback from planning, as in the Munito path: otherwise
        # the planning call consumed the entire budget and search started past the deadline
        # (review 17.11.2026).
        net_reserve = web_search_timeout_sec()
        if remaining is not None and remaining < _MIN_STEP_BUDGET_SEC + net_reserve:
            result.failed = True
            break
        config = config or _config(effort, model_id, memory_summary=memory_summary)
        timeout = (_STEP_CALL_MAX_SEC if remaining is None
                   else min(_STEP_CALL_MAX_SEC, max(1.0, remaining - net_reserve)))
        started = time.monotonic()
        from lumen import quotas as lumen_quotas
        lumen_quotas._record_stats_event("model_attempts")
        try:
            response = await asyncio.wait_for(
                APP.client.aio.models.generate_content(
                    model=model_id, contents=contents, config=config,
                ),
                timeout=max(1.0, timeout),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            lumen_quotas._record_stats_event("model_failures")
            log.warning("[agent-gemini] planning call failed (%s): %s", model_id, exc.__class__.__name__)
            result.failed = True
            break
        result.planning_ms += int((time.monotonic() - started) * 1000)
        _gpt, _gct, _gtt = lumen_routes._usage_from_gemini_response(response)
        lumen_routes._log_llm_usage(
            chat_id=chat_id, provider="gemini", model_id=model_id,
            prompt=_gpt, completion=_gct, total=_gtt, phase="planner",
        )
        if lumen_streaming._stream_stop_requested(chat_id):
            # Stop during planning must not launch an already obtained search.
            log.info("[agent-gemini] stopped by the user after planning")
            result.failed = True
            break
        calls = list(getattr(response, "function_calls", None) or [])
        raw_text = getattr(response, "text", None) or ""
        preamble = _clean_preamble(raw_text)
        if preamble and preamble not in result.preambles:
            result.preambles.append(preamble)
            if status is not None and len(result.preambles) == 1:
                with contextlib.suppress(Exception):
                    await status.set_action(preamble, timed=False)
        if not calls:
            # Bare [[SEARCH]] instead of a tool call: one direct fetch, no re-plan
            # (audit 11.12.2026, T1b; same contract as the Munito planner).
            if (not result.marker_fetch_done and searches_left > 0
                    and search_marker_requested(raw_text)):
                result.marker_fetch_done = True
                marker_query = " ".join((clean_prompt or "").split())[:200].strip()
                if marker_query:
                    if status is not None:
                        shown = _safe_query_text(marker_query)
                        with contextlib.suppress(Exception):
                            if shown:
                                await status.set_phase("progress_search_query", query=shown)
                            else:
                                await status.set_phase("progress_searching")
                    budget_left = float("inf") if deadline is None else max(0.0, deadline - time.monotonic())
                    step_budget = min(web_search_timeout_sec(), budget_left)
                    try:
                        items = await fetch_web_snippets(
                            marker_query, timeout_sec=max(0.5, step_budget),
                            max_results=web_search_agent_max_results(), context=previous or clean_prompt)
                    except Exception as exc:
                        log.warning("[agent-gemini] marker fetch failed: %s", exc.__class__.__name__)
                        items = []
                    if not isinstance(items, list):
                        items = []
                    result.steps += 1
                    result.searches += 1
                    if items:
                        searches_left = max(0, searches_left - 1)
                        result.searched = True
                    if marker_query not in result.queries:
                        result.queries.append(marker_query)
                    by_query[_norm_query(marker_query)] = items
                    diag = getattr(items, "diagnostics", None)
                    if isinstance(diag, dict):
                        for name, count in diag.items():
                            result.diagnostics[name] = result.diagnostics.get(name, 0) + int(count or 0)
                    for item in items:
                        url = (item.get("url") or "").strip() or f"no-url-{len(result.by_url)}"
                        result.by_url.setdefault(url, item)
                    result.snippets = list(result.by_url.values())
            break
        # Filter empty entries BEFORE slicing: otherwise the first empty call consumed the budget
        # and a valid second option was not tried (review 17.11.2026).
        planned = [
            (call, _call_query(call)) for call in calls
            if getattr(call, "name", None) in (None, "web_search")
        ]
        planned = [(call, query) for call, query in planned if query]
        if not planned:
            result.failed = True
            break
        seen_queries: set[str] = set(by_query)
        deduped: list = []
        for call, query in planned:
            normalized = _norm_query(query)
            if normalized in seen_queries:
                continue
            seen_queries.add(normalized)
            deduped.append((call, query))
        # A slice after deduplication: identical calls do not consume the budget
        # the next unique request (RG-03, audit 26.11.2026).
        planned = deduped[:searches_left]
        if not planned:
            # Every requested query was already executed: another planning call
            # cannot add evidence, so close the loop without marking a failure.
            break
        if status is not None:
            shown = _safe_query_text(planned[0][1])
            with contextlib.suppress(Exception):
                if shown:
                    await status.set_phase("progress_search_query", query=shown)
                else:
                    await status.set_phase("progress_searching")
        budget_left = float("inf") if deadline is None else max(0.0, deadline - time.monotonic())
        step_budget = min(web_search_timeout_sec(), budget_left)
        if lumen_streaming._stream_stop_requested(chat_id):
            log.info("[agent-gemini] stopped by the user before search execution")
            result.failed = True
            break
        per_query = step_budget / len(planned) if len(planned) > 1 else step_budget
        got = await asyncio.gather(
            *(fetch_web_snippets(query, timeout_sec=max(0.5, per_query),
                                 max_results=web_search_agent_max_results(), context=previous or clean_prompt)
              for _call, query in planned),
            return_exceptions=True,
        )
        contents.append(types.Content(role="model", parts=[
            types.Part.from_function_call(name="web_search", args={"query": query})
            for _call, query in planned
        ]))
        contents.append(types.Content(role="user", parts=[
            types.Part.from_function_response(name="web_search", response={
                # The same untrusted-data frame and the same cleanup as Munito:
                # a raw snippet could close the frame and bring in invisible characters
                # (review 17.11.2026).
                "results": format_snippets_for_prompt(snippets, expanded=True) or "no results",
            })
            for (_call, query), snippets in zip(planned, [
                found if isinstance(found, list) else [] for found in got
            ], strict=True)
        ]))
        found_count = 0
        empty_count = 0
        for (_call, query), snippets in zip(planned, [
            found if isinstance(found, list) else [] for found in got
        ], strict=True):
            by_query[_norm_query(query)] = snippets
            if query not in result.queries:
                result.queries.append(query)
            diag = getattr(snippets, "diagnostics", None)
            if isinstance(diag, dict):
                for name, count in diag.items():
                    result.diagnostics[name] = result.diagnostics.get(name, 0) + int(count or 0)
            if snippets:
                found_count += 1
            else:
                empty_count += 1
            for item in snippets:
                url = (item.get("url") or "").strip() or f"no-url-{len(result.by_url)}"
                result.by_url.setdefault(url, item)
            if snippets:
                result.searched = True
        result.steps += 1
        searches_left = max(0, searches_left - found_count)
        if empty_count:
            covered = min(empty_count, empty_retries_left)
            empty_retries_left -= covered
            searches_left = max(0, searches_left - (empty_count - covered))
        result.searches += len(planned)
        result.snippets = list(result.by_url.values())

    result.snippets = list(result.by_url.values())
    result.searches_left = searches_left
    log.info(
        "[agent-gemini] chat=%s model=%s steps=%d searches=%d queries=%d snippets=%d planning_ms=%d failed=%s",
        chat_id, model_id, result.steps, result.searches, len(result.queries),
        len(result.snippets), result.planning_ms, result.failed,
    )
    return result
