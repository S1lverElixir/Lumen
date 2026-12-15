"""tests/test_log_privacy_routes.py — log as a publication (AGENTS.md).

Lines about model/node failures must not carry free-form provider text: in google-genai
``str(APIError)`` equals ``"{code} {status}. {details}"``, where details is the raw response body,
i.e. prompt echo and third-party keys (round 20). Tests run real functions through the
real ``bot`` logger; there is no network.
"""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.genai import errors as genai_errors

import bot
from lumen.app_context import APP
from lumen import route_execution as lumen_routes
from lumen import transport_calls as lumen_transport
from lumen import quotas as lumen_quotas

MARKER = "MARKER-PROMPT-ECHO-7c1f"
LEAK_URL = "https://dl.example/f?token=sk-third-party-9"


def _provider_error() -> genai_errors.APIError:
    # The real class from installed google-genai: __init__ builds a str from the response body.
    return genai_errors.APIError(code=429, response_json={
        "error": {
            "code": 429,
            "status": "RESOURCE_EXHAUSTED",
            # The line break checks that a physical second line does not enter the log.
            "message": f"Echo of user input: {MARKER}\nalso {LEAK_URL}",
        }
    })


def _messages():
    return [{"role": "system", "content": "sys"}, {"role": "user", "content": "user"}]


def _chain_with(boom):
    with pytest.raises(genai_errors.APIError):
        asyncio.run(lumen_routes._chat_completion_chain(
            _messages(), ["model-a"], "model-a", request_fn=boom, provider="munito",
        ))


def test_chat_completion_chain_does_not_log_provider_body(caplog):
    async def boom(payload, deadline):
        raise _provider_error()

    with caplog.at_level(logging.WARNING, logger="bot"):
        _chain_with(boom)

    lines = [r.getMessage() for r in caplog.records]
    assert not any(MARKER in line for line in lines), lines
    assert not any(LEAK_URL in line for line in lines), lines
    # Diagnostics preserved: provider tag, model, failure kind, and numeric HTTP status.
    failed = [line for line in lines if "failed" in line and "model-a" in line]
    assert failed and "rate_limit/429" in failed[0], failed
    assert len(failed) == 1, failed


def test_chat_completion_chain_logs_class_when_status_unknown(caplog):
    async def boom(payload, deadline):
        raise RuntimeError(f"backend hiccup about {MARKER}")

    with pytest.raises(RuntimeError):
        with caplog.at_level(logging.WARNING, logger="bot"):
            asyncio.run(lumen_routes._chat_completion_chain(
                _messages(), ["model-a"], "model-a", request_fn=boom, provider="munito",
            ))

    lines = [r.getMessage() for r in caplog.records]
    assert not any(MARKER in line for line in lines), lines
    assert any("other/RuntimeError" in line for line in lines), lines


def test_chat_completion_chain_still_marks_rate_limit(monkeypatch, caplog):
    # The log is fixed — route behavior must not be touched: 429 still goes to cooldown.
    marks = []
    monkeypatch.setattr(lumen_quotas, "_mark_rate_limited", lambda p, m: marks.append((p, m)))

    async def boom(payload, deadline):
        raise _provider_error()

    with caplog.at_level(logging.WARNING, logger="bot"):
        _chain_with(boom)

    assert marks == [("munito", "model-a")]


def test_register_bot_profile_logs_class_not_exception_text(monkeypatch, caplog):
    class HostileTgError(Exception):
        def __str__(self):
            return f"- {MARKER} {LEAK_URL}"

    async def dying_call(method, *args, **kwargs):
        raise HostileTgError()

    monkeypatch.setattr(lumen_transport, "_tg_call", dying_call)
    monkeypatch.setattr(bot, "_profile_sleep", lambda *_a, **_k: asyncio.sleep(0))
    monkeypatch.setattr(
        APP, "bot",
        SimpleNamespace(**{m: AsyncMock() for m, _ in bot._profile_payloads()}),
    )
    bot._profile_queue.clear()
    try:
        with caplog.at_level(logging.INFO, logger="bot"):
            assert asyncio.run(bot._register_bot_profile(limit=1)) == 0
    finally:
        bot._profile_queue.clear()

    lines = [r.getMessage() for r in caplog.records]
    assert not any(MARKER in line for line in lines), lines
    assert not any(LEAK_URL in line for line in lines), lines
    assert any("HostileTgError" in line for line in lines), lines
