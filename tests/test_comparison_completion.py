"""Completion of explicit comparisons in the web evidence phase."""

import asyncio
import time
from types import SimpleNamespace

from lumen import agent as lumen_agent
from lumen import message_core as lumen_message_core
from lumen import router_config as lumen_router_config
from lumen import streaming as lumen_streaming


class _Results(list):
    def __init__(self, items=(), diagnostics=None):
        super().__init__(items)
        self.diagnostics = diagnostics or {}


def _turn(*, queries, snippets, searches=1, has_evidence=True):
    return SimpleNamespace(
        steps=1, planning_ms=0, searches=searches, failed=False, pages=[], reads=0,
        queries=list(queries), snippets=list(snippets), diagnostics={"web": searches},
        has_evidence=has_evidence,
    )


def _run(monkeypatch, *, turn, clean_prompt, fetch, max_searches=3, deadline=None, chat_id=41):
    async def fake_turn(**kwargs):
        return turn

    calls = []

    async def fake_fetch(text, *, timeout_sec=None, max_results=None, context=""):
        calls.append({"text": text, "timeout_sec": timeout_sec, "max_results": max_results, "context": context})
        return fetch(text)

    monkeypatch.setattr(lumen_agent, "run_search_turn", fake_turn)
    monkeypatch.setattr(lumen_message_core, "fetch_web_snippets", fake_fetch)
    monkeypatch.setattr(lumen_message_core, "web_search_is_enabled", lambda: True)
    monkeypatch.setattr(lumen_message_core, "search_daily_budget_left", lambda: 10)
    monkeypatch.setattr(lumen_message_core, "web_search_timeout_sec", lambda: 5.0)
    monkeypatch.setattr(lumen_message_core, "web_search_max_results", lambda: 4)
    monkeypatch.setattr(lumen_router_config, "_munito_model_supports", lambda *a: True)
    monkeypatch.setattr(lumen_router_config, "agent_max_searches", lambda effort: max_searches)

    result = asyncio.run(lumen_message_core._gather_web_evidence(
        chat_id=chat_id,
        user_prompt=clean_prompt,
        clean_prompt=clean_prompt,
        previous="previous topic",
        route=[("munito", "m-1")],
        effort="medium",
        status=None,
        deadline=deadline,
        history_meta=None,
    ))
    return result, calls


def test_comparison_completion_fetches_missing_object_and_merges_diagnostics(monkeypatch):
    turn = _turn(
        queries=["Shure SM58"],
        snippets=[{"title": "Shure", "url": "https://example.com/shure", "snippet": "specs"}],
    )

    def fetch(text):
        assert text == "Rode PodMic"
        return _Results([
            {"title": "Rode", "url": "https://example.com/rode", "snippet": "specs"},
            {"title": "Duplicate", "url": " https://example.com/shure ", "snippet": "dup"},
        ], diagnostics={"web": 2, "bytes": 1234})

    (snippets, queries, used, stats), calls = _run(
        monkeypatch, turn=turn, clean_prompt="сравни Shure SM58 и Rode PodMic", fetch=fetch,
    )

    assert used is True
    assert len(calls) == 1
    assert calls[0]["context"] == "previous topic"
    assert calls[0]["max_results"] == 4
    assert queries == ["Shure SM58", "Rode PodMic"]
    assert [item["url"] for item in snippets] == [
        "https://example.com/shure", "https://example.com/rode",
    ]
    assert snippets[0]["snippet"] == "specs"
    assert stats["searches"] == 2
    assert stats["diagnostics"] == {"web": 3, "bytes": 1234}


def test_comparison_completion_stops_immediately_when_stream_stop_requested(monkeypatch):
    turn = _turn(
        queries=["Shure SM58"],
        snippets=[{"title": "Shure", "url": "https://example.com/shure", "snippet": "specs"}],
    )
    monkeypatch.setattr(lumen_streaming, "_stream_stop_requested", lambda chat_id: True)

    def fetch(text):
        raise AssertionError("fetch must not run after Stop")

    (snippets, queries, used, stats), calls = _run(
        monkeypatch, turn=turn, clean_prompt="сравни Shure SM58 и Rode PodMic", fetch=fetch,
    )

    assert used is True
    assert calls == []
    assert queries == ["Shure SM58"]
    assert len(snippets) == 1
    assert stats["searches"] == 1


def test_comparison_completion_breaks_when_less_than_one_second_remains(monkeypatch):
    turn = _turn(
        queries=["Shure SM58"],
        snippets=[{"title": "Shure", "url": "https://example.com/shure", "snippet": "specs"}],
    )

    def fetch(text):
        raise AssertionError("fetch must not run without phase budget")

    (snippets, queries, used, stats), calls = _run(
        monkeypatch, turn=turn, clean_prompt="сравни Shure SM58 и Rode PodMic", fetch=fetch,
        deadline=time.monotonic() + 0.1,
    )

    assert calls == []
    assert queries == ["Shure SM58"]
    assert len(snippets) == 1


def test_comparison_completion_continues_after_one_fetch_failure(monkeypatch, caplog):
    turn = _turn(
        queries=["Shure SM58"],
        snippets=[{"title": "Shure", "url": "https://example.com/shure", "snippet": "specs"}],
    )
    calls = []

    def fetch(text):
        calls.append(text)
        if text == "Rode PodMic":
            raise RuntimeError("provider down")
        return _Results([{"title": "Sennheiser", "url": "https://example.com/sennheiser", "snippet": "specs"}])

    (snippets, queries, used, stats), _ = _run(
        monkeypatch,
        turn=turn,
        clean_prompt="сравни Shure SM58, Rode PodMic и Sennheiser e835",
        fetch=fetch,
    )

    assert calls == ["Rode PodMic", "Sennheiser e835"]
    assert queries == ["Shure SM58", "Sennheiser e835"]
    assert [item["url"] for item in snippets] == [
        "https://example.com/shure", "https://example.com/sennheiser",
    ]
    assert stats["searches"] == 2
    assert "comparison object fetch failed: RuntimeError" in caplog.text


def test_comparison_completion_skips_fetch_when_queries_cover_every_object(monkeypatch):
    turn = _turn(
        queries=["Shure SM58", "Rode PodMic"],
        snippets=[{"title": "Shure", "url": "https://example.com/shure", "snippet": "specs"}],
        searches=2,
    )

    def fetch(text):
        raise AssertionError("all comparison objects are already covered")

    (snippets, queries, used, stats), calls = _run(
        monkeypatch, turn=turn, clean_prompt="сравни Shure SM58 и Rode PodMic", fetch=fetch,
    )

    assert calls == []
    assert queries == ["Shure SM58", "Rode PodMic"]
    assert len(snippets) == 1
    assert stats["searches"] == 2


def test_comparison_completion_respects_remaining_search_limit(monkeypatch):
    turn = _turn(
        queries=["Shure SM58"],
        snippets=[{"title": "Shure", "url": "https://example.com/shure", "snippet": "specs"}],
    )
    calls = []

    def fetch(text):
        calls.append(text)
        return _Results([{"title": "Rode", "url": "https://example.com/rode", "snippet": "specs"}])

    (snippets, queries, used, stats), _ = _run(
        monkeypatch,
        turn=turn,
        clean_prompt="сравни Shure SM58, Rode PodMic и Sennheiser e835",
        fetch=fetch,
        max_searches=2,
    )

    assert calls == ["Rode PodMic"]
    assert queries == ["Shure SM58", "Rode PodMic"]
    assert stats["searches"] == 2
    assert len(snippets) == 2
