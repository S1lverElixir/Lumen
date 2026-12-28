"""test_twin_streaming.py - end-to-end streaming scenarios over loopback HTTP doubles.

Unlike the unit-level streaming tests, these run the real aiogram HTTP session against a
fake Bot API and the real SSE parser against a fake provider; assertions read the
outbound journal, plus the durable turn state where the wire cannot show it.
"""
import asyncio
import contextlib
import json

import pytest

from lumen import chat_state as lumen_chat_state
from lumen import config as lumen_config
from lumen import router_config as lumen_router_config
from lumen import streaming as lumen_streaming
from lumen.app_context import APP
from tests.twin_stand import TelegramCall, Twin


def _shown_text(call: TelegramCall) -> str:
    """Text the user would see for send/edit calls, including the Rich Message payload."""
    rich = call.payload.get("rich_message")
    if rich:
        return json.loads(rich).get("html", "")
    return call.payload.get("text", "")


@contextlib.asynccontextmanager
async def _munito_twin(twin):
    """Point the Munito and Telegram seams at the loopback doubles, then restore them."""
    saved_key = lumen_config.MUNITO_API_KEY
    saved_url = lumen_config.MUNITO_BASE_URL
    saved_bot = APP.bot
    saved_session = APP.http_session
    APP.bot = twin.bot
    APP.http_session = None
    lumen_config.MUNITO_API_KEY = "twin-key"
    lumen_config.MUNITO_BASE_URL = twin.munito.base_url
    try:
        yield
    finally:
        if APP.http_session is not None:
            await APP.http_session.close()
        APP.http_session = saved_session
        APP.bot = saved_bot
        lumen_config.MUNITO_API_KEY = saved_key
        lumen_config.MUNITO_BASE_URL = saved_url


def test_munito_stream_reaches_fake_telegram():
    async def scenario():
        async with Twin() as twin, _munito_twin(twin):
            twin.munito.enqueue(["Привет", ", как ", "дела?"])
            incoming = twin.message(999001)
            answer, placeholder = await lumen_streaming._try_munito_streaming(
                999001, "Привет!", incoming, "twin-model",
            )
            return twin, answer, placeholder

    twin, answer, placeholder = asyncio.run(scenario())

    assert answer == "Привет, как дела?"
    assert placeholder is None
    assert len(twin.telegram.calls_of("sendMessage")) == 1
    edits = twin.telegram.calls_of("editMessageText")
    assert edits, "the growing answer must be edited in place"
    assert _shown_text(edits[-1]) == "Привет, как дела?"
    assert twin.munito.requests[0]["stream"] is True
    assert twin.munito.requests[0]["model"] == "twin-model"


@pytest.mark.parametrize("status", [429, 503])
def test_munito_http_error_reuses_the_bubble_for_the_next_attempt(status):
    async def scenario():
        async with Twin() as twin, _munito_twin(twin):
            twin.munito.enqueue([], status=status)
            twin.munito.enqueue(["Ответ", " после", " сбоя"])
            incoming = twin.message(999002)
            first, placeholder = await lumen_streaming._try_munito_streaming(
                999002, "Привет!", incoming, "twin-model",
            )
            assert first is None
            assert placeholder is not None, "a failed attempt before display must hand over its bubble"
            second, second_placeholder = await lumen_streaming._try_munito_streaming(
                999002, "Привет!", incoming, "twin-model", reuse_placeholder=placeholder,
            )
            return twin, second, second_placeholder

    twin, second, second_placeholder = asyncio.run(scenario())

    assert second == "Ответ после сбоя"
    assert second_placeholder is None
    assert len(twin.telegram.calls_of("sendMessage")) == 1, "the retry must not open a second bubble"
    edits = twin.telegram.calls_of("editMessageText")
    assert edits
    assert _shown_text(edits[-1]) == "Ответ после сбоя"
    assert len(twin.munito.requests) == 2


def test_long_answer_splits_into_more_bubbles():
    long_text = "Длинный ответ. " * 400

    async def scenario():
        async with Twin() as twin, _munito_twin(twin):
            twin.munito.enqueue([long_text[:3000], long_text[3000:]])
            incoming = twin.message(999005)
            answer, placeholder = await lumen_streaming._try_munito_streaming(
                999005, "Привет!", incoming, "twin-model",
            )
            return twin, answer, placeholder

    twin, answer, placeholder = asyncio.run(scenario())

    assert placeholder is None
    assert answer == long_text.strip()
    sends = twin.telegram.calls_of("sendMessage")
    assert len(sends) >= 2, "a >TG_MAX_LEN answer must open a continuation bubble"


def test_stop_keeps_the_partial_answer_for_continuation():
    async def scenario():
        async with Twin() as twin, _munito_twin(twin):
            chat_id = 999006
            incoming = twin.message(chat_id)

            async def pieces():
                yield "Первая часть"
                lumen_streaming._request_stream_stop(chat_id, user_id=111)
                yield " не должна появиться"

            answer, placeholder = await lumen_streaming._run_streaming_reply(
                chat_id, "Привет!", incoming, provider="munito", model_id="twin-model",
                piece_agen=pieces(),
            )
            return twin, answer, placeholder, incoming

    twin, answer, placeholder, incoming = asyncio.run(scenario())

    # The stop path finalizes the shown part and returns no placeholder
    # (lumen/streaming.py: except _StoppedByUser falls through to return ..., None).
    assert placeholder is None
    assert answer is not None and answer.startswith("Первая часть")
    assert "не должна появиться" not in answer
    edits = twin.telegram.calls_of("editMessageText")
    assert edits and "Первая часть" in _shown_text(edits[-1])
    assert all(call.error is None for call in edits), "the stop must not edit a message the bot does not own"
    edit_ids = {int(call.payload["message_id"]) for call in edits}
    assert edit_ids == set(twin.telegram.messages), "every edit targets a bubble the bot sent"
    assert incoming.message_id not in edit_ids
    visible = edits + twin.telegram.calls_of("sendMessage")
    assert all("не должна появиться" not in _shown_text(call) for call in visible)


def test_munito_midstream_error_keeps_the_shown_part():
    async def scenario():
        async with Twin() as twin, _munito_twin(twin):
            twin.munito.enqueue(["Начало ответа"], error_chunk="gateway exploded")
            incoming = twin.message(999003)
            answer, placeholder = await lumen_streaming._try_munito_streaming(
                999003, "Привет!", incoming, "twin-model",
            )
            return twin, answer, placeholder

    twin, answer, placeholder = asyncio.run(scenario())

    assert placeholder is None
    assert answer is not None and answer.startswith("Начало ответа")
    assert len(twin.telegram.calls_of("sendMessage")) == 1
    # A swallowed in-stream error would look like a clean end: the interruption flags
    # and the painted note are the contract that says it was not.
    state = lumen_chat_state.chat_state[999003]
    assert state["interrupted"] is True
    assert state["stream_interrupted"] is True
    edits = twin.telegram.calls_of("editMessageText")
    assert edits and _shown_text(edits[-1]).startswith("Начало ответа")
    assert _shown_text(edits[-1]) != "Начало ответа"


def test_gemini_stream_through_real_sdk():
    from google import genai
    from google.genai import types

    async def scenario():
        async with Twin() as twin:
            saved_client = APP.client
            saved_bot = APP.bot
            saved_session = APP.http_session
            twin.gemini.enqueue(["Привет", ", мир"])
            client = genai.Client(
                api_key="twin-key",
                http_options=types.HttpOptions(base_url=twin.gemini.base_url, api_version="v1beta"),
            )
            APP.client = client
            APP.bot = twin.bot
            APP.http_session = None
            incoming = twin.message(999004)
            try:
                answer, placeholder = await lumen_streaming._try_gemini_streaming(
                    999004, "Привет!", incoming, lumen_router_config.DEFAULT_GEMINI_MODEL,
                )
            finally:
                if APP.http_session is not None:
                    await APP.http_session.close()
                # The SDK keeps one aiohttp session per event loop; without this the
                # loop closes and the session is stranded.
                await client.aio.aclose()
                APP.http_session = saved_session
                APP.bot = saved_bot
                APP.client = saved_client
            return twin, answer, placeholder

    twin, answer, placeholder = asyncio.run(scenario())

    assert answer == "Привет, мир"
    assert placeholder is None
    assert twin.gemini.requests, "the fake Gemini endpoint must receive the SDK request"
    assert "streamGenerateContent" in twin.gemini.requests[0]["path"]
    edits = twin.telegram.calls_of("editMessageText")
    assert edits
    assert _shown_text(edits[-1]) == "Привет, мир"
