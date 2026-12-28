"""Regressions for the Cuba chat of 28.12.2026: slang, context, planner failover, citations and status retry."""
import asyncio

from lumen import agent as lumen_agent
from lumen import agent_gemini as lumen_agent_gemini
from lumen import chat_state as lumen_chat_state
from lumen import formatting as lumen_formatting
from lumen import message_core as lumen_message_core
from lumen import route_execution as lumen_routes
from lumen import search as lumen_search
from lumen import status as lumen_status


def test_prompt_scopes_what_is_happening_and_empty_results():
    from lumen import system_prompt

    prompt = system_prompt.SYSTEM_PROMPT
    assert "what is happening today" in prompt
    assert "general world-news roundup" in prompt
    assert "current situation could not be confirmed" in prompt
    assert "do not switch to an unrelated round-up" in prompt


def test_colloquial_shchas_is_a_freshness_signal():
    assert lumen_message_core._wants_web_search("что щас в кубе") is True
    assert lumen_search.normalize_colloquial("что щас в кубе") == "что сейчас в кубе"


def test_search_command_uses_previous_topic_and_drops_profanity():
    assert lumen_search.plan_search_queries("ищи") == []
    assert lumen_search.plan_search_queries("ищи", context="что щас в кубе")[0] == "что сейчас в кубе"
    assert lumen_search.plan_search_queries("суука что в кубе сейчас происходит")[0] == "что в кубе сейчас происходит"
    # A bare "what is happening today?" continues the concrete previous question.
    forms = lumen_search.plan_search_queries(
        "что щас происходит сегодня", context="что в кубе сейчас происходит",
    )
    assert forms[0] == "что в кубе сейчас происходит"


def test_previous_user_text_skips_a_bare_search_command():
    state = {"history": [
        {"role": "user", "content": "что щас в кубе", "addressed": True},
        {"role": "assistant", "content": "ответ"},
        {"role": "user", "content": "ищи", "addressed": True},
    ]}
    assert lumen_message_core._previous_user_text(state) == "что щас в кубе"


def test_citation_filter_keeps_only_this_turns_article_links():
    article = "https://www.reuters.com/world/americas/us-strikes-cuba-what-we-know-so-far-2026-12-28/"
    text = (
        "Удар по Гаване ([Reuters](https://www.reuters.com/world/americas/"
        "us-strikes-cuba-what-we-know-so-far-2026-12-28/)). "
        "Ещё на [interfax.ru](https://www.interfax.ru/) и https://coingecko.com/. "
        "Код: `https://example.org/inside-code`."
    )
    out = lumen_formatting.filter_links_to_evidence(text, [article, "https://www.interfax.ru/"])
    assert f"[Reuters]({article})" in out
    # A site root never stays clickable, even when it came from the evidence list.
    assert "(https://www.interfax.ru/)" not in out
    assert "interfax.ru" in out
    assert "https://coingecko.com" not in out
    assert "`https://example.org/inside-code`" in out


def test_provider_filter_skips_grounded_gemini_links():
    provenance = {"allowed_urls": ["https://www.reuters.com/story"]}
    cleaned = lumen_routes._filter_evidence_links(
        "[Reuters](https://www.reuters.com/story) и [fake](https://fake.example/page)",
        provenance, provider="munito", model_id="m",
    )
    assert "[Reuters](https://www.reuters.com/story)" in cleaned
    assert "https://fake.example" not in cleaned
    grounded = "[x](https://fake.example/page)"
    assert lumen_routes._filter_evidence_links(
        grounded, provenance, provider="gemini", model_id="gemini-2.5-flash-lite",
    ) == grounded


def test_failed_turn_keeps_the_user_question_for_the_next_turn(monkeypatch):
    async def no_trim(history, state):
        return None

    monkeypatch.setattr(lumen_chat_state, "mark_state_dirty", lambda chat_id: None)
    monkeypatch.setattr(lumen_chat_state, "_trim_history", no_trim)
    state = {"history": [{"role": "user", "content": "old question"}]}
    meta = {"sender": "@owner", "sender_id": 1, "addressed": True}
    asyncio.run(lumen_message_core._remember_unanswered_user_turn(
        state, chat_id=1, history_text="что щас в кубе", fallback_prompt="",
        history_meta=meta, baseline_len=1, is_continuation=False,
    ))
    assert state["history"][-1]["role"] == "user"
    assert state["history"][-1]["content"] == "что щас в кубе"
    # Re-entry with the same baseline must not duplicate the question.
    asyncio.run(lumen_message_core._remember_unanswered_user_turn(
        state, chat_id=1, history_text="что щас в кубе", fallback_prompt="",
        history_meta=meta, baseline_len=1, is_continuation=False,
    ))
    assert len(state["history"]) == 2


def test_status_replaces_found_nothing_after_retry_finds_sources():
    status = lumen_status.StatusMessage(message=object(), lang="ru")
    status.add_done("progress_search_empty")
    assert status.replace_done("progress_search_done", "progress_search_empty") is False
    assert status.replace_done("progress_search_empty", "progress_search_done", count=6) is True
    assert any("6" in line for line in status._done)
    assert all("Поиск ничего не нашёл" not in line for line in status._done)
    assert status.replace_done("progress_search_empty", "progress_search_done", count=6) is False


def test_gemini_planner_runs_when_munito_planner_failed(monkeypatch):
    calls = []

    def make_turn(*, failed=False, snippets=None):
        turn = lumen_agent.AgentTurnResult()
        turn.failed = failed
        turn.snippets = list(snippets or [])
        turn.by_url = {(item["url"]): item for item in turn.snippets}
        return turn

    async def fake_munito(**kwargs):
        calls.append("munito")
        return make_turn(failed=True)

    async def fake_gemini(**kwargs):
        calls.append("gemini")
        return make_turn(snippets=[{
            "title": "US strikes Cuba", "url": "https://www.reuters.com/world/americas/test",
            "snippet": "strikes", "publisher": "Reuters",
        }])

    monkeypatch.setattr(lumen_message_core, "web_search_is_enabled", lambda: True)
    monkeypatch.setattr(lumen_message_core, "search_daily_budget_left", lambda: True)
    monkeypatch.setattr(lumen_message_core, "_munito_head", lambda route: "m-1")
    monkeypatch.setattr("lumen.router_config.agent_max_searches", lambda effort: 1)
    monkeypatch.setattr(lumen_agent, "agent_turn_enabled", lambda: True)
    monkeypatch.setattr(lumen_agent, "run_search_turn", fake_munito)
    monkeypatch.setattr(lumen_agent_gemini, "gemini_agent_enabled", lambda: True)
    monkeypatch.setattr(lumen_agent_gemini, "run_search_turn", fake_gemini)

    snippets, queries, used, stats = asyncio.run(lumen_message_core._gather_web_evidence(
        chat_id=1, user_prompt="x", clean_prompt="x", previous="",
        route=[("munito", "m-1"), ("gemini", "g-1")], effort="medium",
        status=None, deadline=None, history_meta=None,
        allow_fallback_fetch=False, zone2=True,
    ))
    assert calls == ["munito", "gemini"]
    assert used is True
    assert len(snippets) == 1
    assert stats["search_mode"] == "planner_gemini"

def test_failed_route_keeps_user_question_in_shared_history(rate_guard_setup, monkeypatch):
    from lumen import sending as lumen_rich
    from lumen import config as lumen_config
    from lumen import route_execution as lumen_routes
    from lumen import chat_state as lumen_chat_state

    message = rate_guard_setup()
    message.text = "что щас в кубе"
    monkeypatch.setattr(lumen_config, "MUNITO_API_KEY", "fake-key")
    state = {
        "history": [],
        "memory_summary": "",
        "memory_pending": [],
        "memory_epoch": 0,
        "memory_enabled": True,
        "recent_media_ids": {},
        "user_names": {},
        "last_activity": 0.0,
    }
    monkeypatch.setattr(lumen_chat_state, "get_state", lambda chat_id: state)
    monkeypatch.setattr(lumen_chat_state, "mark_state_dirty", lambda chat_id: None)

    async def no_trim(history, st):
        return None

    monkeypatch.setattr(lumen_chat_state, "_trim_history", no_trim)
    monkeypatch.setattr(lumen_message_core, "web_search_is_enabled", lambda: False)

    async def doomed_route(*args, **kwargs):
        raise lumen_routes.RouteBudgetExceededError([])

    monkeypatch.setattr(lumen_routes, "_run_route", doomed_route)
    asyncio.run(lumen_message_core._handle_message_core(message))
    assert state["history"], "the failed question must remain in history"
    assert state["history"][-1]["role"] == "user"
    assert state["history"][-1]["content"] == "что щас в кубе"
    assert lumen_rich._safe_reply.await_count >= 1

def test_streaming_filter_uses_evidence_allowlist():
    from lumen import streaming as lumen_streaming
    provenance = {"allowed_urls": ["https://www.reuters.com/story"]}
    out = lumen_streaming._filter_stream_evidence(
        "[R](https://www.reuters.com/story) [F](https://fake.example/)",
        "munito", "m", provenance,
    )
    assert "[R](https://www.reuters.com/story)" in out
    assert "https://fake.example" not in out
