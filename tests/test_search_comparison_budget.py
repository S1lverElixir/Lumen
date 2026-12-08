"""The comparison follow-up must not spend searches beyond the turn cap."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from lumen import agent as lumen_agent
from lumen import message_core as lumen_message_core
from lumen import router_config as lumen_router_config
from lumen import search as lumen_search


def test_comparison_follow_up_respects_the_search_cap(monkeypatch):
    turn = SimpleNamespace(
        steps=1, planning_ms=0, searches=1, failed=False, pages=[], reads=0,
        queries=["Shure SM58"], snippets=[
            {"title": "Shure", "url": "https://example.com/shure", "snippet": "specs"}],
        diagnostics={"web": 1}, has_evidence=True,
    )

    async def fake_turn(**kwargs):
        return turn

    calls: list[str] = []

    async def fake_fetch(text, *, timeout_sec=None, max_results=None, context=""):
        calls.append(text)
        return lumen_search.SearchResults([])

    monkeypatch.setattr(lumen_agent, "run_search_turn", fake_turn)
    monkeypatch.setattr(lumen_message_core, "fetch_web_snippets", fake_fetch)
    monkeypatch.setattr(lumen_message_core, "web_search_is_enabled", lambda: True)
    monkeypatch.setattr(lumen_message_core, "search_daily_budget_left", lambda: True)
    monkeypatch.setattr(lumen_router_config, "_munito_model_supports", lambda *a: True)
    monkeypatch.setattr(lumen_router_config, "agent_max_searches", lambda effort: 1)

    snippets, queries, used, stats = asyncio.run(lumen_message_core._gather_web_evidence(
        chat_id=1,
        user_prompt="сравни Shure SM58 и Rode PodMic",
        clean_prompt="сравни Shure SM58 и Rode PodMic",
        previous="",
        route=[("munito", "m-1")],
        effort="medium",
        status=None,
        deadline=None,
        history_meta=None,
    ))

    assert used is True
    assert queries == ["Shure SM58"]
    assert stats["searches"] == 1
    assert calls == []
    assert snippets[0]["url"] == "https://example.com/shure"
