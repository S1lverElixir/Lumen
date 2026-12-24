"""tests/test_reliability_routing.py — the route keeps a slot for the reserve.

A provider that accepts the request and never answers used to burn the whole
route budget (the streaming attempt plus the regular-call fallback), so the
documented failover to the reserve provider never happened: the person waited
the full budget and got "the service is overloaded" although the reserve was
healthy. Measured with the production budgets on 24.12.2026.
"""
import asyncio
import time

import pytest

from lumen import limits as lumen_limits
from lumen import route_execution as lumen_routes


def test_reserve_provider_gets_a_turn_when_the_first_provider_hangs(monkeypatch):
    """The first provider may not use the whole route budget."""
    monkeypatch.setattr(lumen_limits, "ROUTE_RESERVE_FOR_NEXT_PROVIDER_SEC", 2)
    chat_id = 999501
    tried = []

    async def hanging_munito(*args, **kwargs):
        tried.append("munito")
        deadline = kwargs.get("deadline")
        # The provider never answers: it waits for its slice of the budget.
        await asyncio.sleep(max(0.05, (deadline or 0) - time.monotonic() + 0.05))
        raise TimeoutError("the provider did not answer")

    async def answering_gemini(cid, prompt, media=None, youtube_url=None, model_chain=None,
                               deadline=None, provenance=None, **kwargs):
        tried.append("gemini")
        return "Reserve answer."

    original_munito_text = lumen_routes.ask_munito_text
    original_ask_gemini = lumen_routes.ask_gemini
    lumen_routes.ask_munito_text = hanging_munito
    lumen_routes.ask_gemini = answering_gemini
    try:
        route = [("munito", "deepseek-ai/deepseek-v4.1-flash-1017"), ("gemini", "gemini-3.1-flash-lite")]
        answer, sent = asyncio.run(lumen_routes._run_route(
            chat_id, "привет", route, message=None, allow_stream=False,
            deadline=time.monotonic() + 6,
        ))
        assert tried == ["munito", "gemini"], (
            f"the reserve provider was never tried: {tried}"
        )
        assert answer == "Reserve answer."
        assert sent is False
    finally:
        lumen_routes.ask_munito_text = original_munito_text
        lumen_routes.ask_gemini = original_ask_gemini


def test_provider_deadline_keeps_the_reserve(monkeypatch):
    """The helper leaves the reserve free and gives the last provider everything."""
    monkeypatch.setattr(lumen_limits, "ROUTE_RESERVE_FOR_NEXT_PROVIDER_SEC", 15)
    now = time.monotonic()
    route_deadline = now + 40
    first = lumen_routes._provider_deadline(route_deadline, has_next_provider=True)
    last = lumen_routes._provider_deadline(route_deadline, has_next_provider=False)
    assert last == route_deadline
    assert route_deadline - first == pytest.approx(15, abs=0.5)


def test_provider_deadline_gives_everything_when_the_budget_is_tiny(monkeypatch):
    """A reserve that cannot answer anything is worse than no reserve."""
    monkeypatch.setattr(lumen_limits, "ROUTE_RESERVE_FOR_NEXT_PROVIDER_SEC", 15)
    now = time.monotonic()
    route_deadline = now + 1.5
    assert lumen_routes._provider_deadline(route_deadline, has_next_provider=True) == route_deadline


def test_provider_deadline_never_reserves_more_than_half(monkeypatch):
    """A small route budget must still be split: the reserve gets a real slice."""
    monkeypatch.setattr(lumen_limits, "ROUTE_RESERVE_FOR_NEXT_PROVIDER_SEC", 15)
    now = time.monotonic()
    route_deadline = now + 15
    first = lumen_routes._provider_deadline(route_deadline, has_next_provider=True)
    assert route_deadline - first == pytest.approx(7.5, abs=0.5)
