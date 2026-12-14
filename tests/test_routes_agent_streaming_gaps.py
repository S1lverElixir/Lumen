"""Provider helpers, mocked Gemini retry/streaming and agent failure branches."""

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from google.genai import types

from lumen import agent as agent_mod
from lumen import agent_gemini as agent_gemini_mod
from lumen import chat_state as lcs
from lumen import media_flow as media_flow_mod
from lumen import route_execution as routes_mod
from lumen import streaming as streaming_mod
from lumen.app_context import APP


def test_routes_small_helpers_and_capped_body():
    assert routes_mod._or_extract_text([]) == ""
    assert routes_mod._or_extract_text({"content": [{"text": "a"}, "b"]}) == "ab"
    assert routes_mod._munito_error_message({"error": {"message": "m"}}) == "m"
    assert routes_mod._munito_error_message({"error": "plain"}) == "plain"
    assert routes_mod._munito_error_message({"error": None}) == ""
    assert routes_mod._munito_error_message("  raw text  ") == "raw text"
    assert routes_mod._munito_error_message(123) == ""

    async def scenario():
        class Reader:
            def __init__(self):
                self.chunks = [b"ab", b"cd", b""]

            async def read(self, n):
                return self.chunks.pop(0)

        resp = SimpleNamespace(headers={"Content-Length": "bad"}, content=Reader())
        assert await routes_mod._read_capped_body(resp, 10) == b"abcd"

        class RawResp:
            async def read(self):
                return b"xyz"

        assert await routes_mod._read_capped_body(RawResp(), 10) == b"xyz"

        class HugeReader(Reader):
            def __init__(self):
                self.chunks = [b"123456"]

        with pytest.raises(routes_mod._ProviderResponseTooLarge):
            await routes_mod._read_capped_body(SimpleNamespace(headers={}, content=HugeReader()), 3)

    asyncio.run(scenario())


def test_gemini_call_config_tolerates_missing_sdk_tool_constructors(monkeypatch):
    monkeypatch.setattr(routes_mod, "GEMINI_MODELS", {"m": {
        "search_grounding": True, "map_grounding": True, "url_context": True,
    }})
    monkeypatch.setattr(routes_mod.types, "Tool", lambda **kw: (_ for _ in ()).throw(RuntimeError("unsupported")))
    contents = [types.Content(role="user", parts=[types.Part.from_text(text="hi")])]
    out_contents, config = routes_mod._build_gemini_call_config("m", contents, effort=None)
    assert out_contents is contents
    assert config is not None


def test_gemini_history_contents_parses_provider_structures():
    history = [
        {"role": "user", "content": {"text": "provider text"}},
        {"role": "assistant", "content": ""},
        "bad",
    ]
    contents = asyncio.run(routes_mod._gemini_history_contents(history))
    assert len(contents) == 1
    assert contents[0].parts[0].text == "provider text"


def test_extract_gemini_answer_text_reads_parts_tool_calls_and_retries(monkeypatch, caplog):
    class BadTextResponse:
        @property
        def text(self):
            raise RuntimeError("no text")

        candidates = [
            SimpleNamespace(
                finish_reason="MAX_TOKENS",
                content=SimpleNamespace(parts=[
                    SimpleNamespace(text="", function_call=SimpleNamespace(name="web_search", args={"q": "x"})),
                ]),
            ),
        ]

    calls = []

    async def generate_content(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(text="Recovered answer")

    monkeypatch.setattr(APP, "client", SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(
        generate_content=generate_content,
    ))))
    gconfig = SimpleNamespace(model_copy=lambda update: SimpleNamespace(tools=update.get("tools")))
    out = {}
    ans = asyncio.run(routes_mod._extract_gemini_answer_text(
        BadTextResponse(), model_id="m", call_contents=[], gconfig=gconfig, out=out,
    ))
    assert ans == "Recovered answer"
    assert out["finish_reason"] == "length"
    assert calls and calls[0]["config"].tools is None

    async def failing_generate(**kwargs):
        raise RuntimeError("retry failed")

    monkeypatch.setattr(APP, "client", SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(
        generate_content=failing_generate,
    ))))
    with caplog.at_level(logging.WARNING, logger="bot"):
        ans = asyncio.run(routes_mod._extract_gemini_answer_text(
            BadTextResponse(), model_id="m", call_contents=[], gconfig=gconfig,
        ))
    assert ans == ""
    assert "also failed: RuntimeError" in caplog.text

    retry_calls = []

    async def unexpected_generate(**kwargs):
        retry_calls.append(kwargs)
        return SimpleNamespace(text="must not be used")

    monkeypatch.setattr(APP, "client", SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(
        generate_content=unexpected_generate,
    ))))
    expired = asyncio.run(routes_mod._extract_gemini_answer_text(
        BadTextResponse(), model_id="m", call_contents=[], gconfig=gconfig,
        deadline=time.monotonic() - 1,
    ))
    assert expired == ""
    assert retry_calls == []


def test_extract_gemini_answer_text_function_response_and_plain_parts():
    class Resp:
        text = ""

        candidates = [SimpleNamespace(
            finish_reason="STOP",
            content=SimpleNamespace(parts=[
                SimpleNamespace(text="Hello", function_response=SimpleNamespace(response={"a": 1})),
            ]),
        )]

    ans = asyncio.run(routes_mod._extract_gemini_answer_text(
        Resp(), model_id="m", call_contents=[], gconfig=None,
    ))
    assert ans == "Hello"


def test_build_gemini_turn_contents_attaches_supported_past_photos_and_skips_failures(monkeypatch):
    state = {
        "history": [{
            "role": "user", "content": "photo", "sender": "A",
            "media": [
                {"file_id": "ok", "mime": "image/jpeg"},
                {"file_id": "bad", "mime": "image/jpeg"},
                {"file_id": "weird", "mime": "image/svg+xml"},
            ],
        }],
        "memory_summary": "", "memory_enabled": True, "last_activity": 0,
    }

    fetched_ids = []

    async def fake_fetch(file_id, mime):
        fetched_ids.append(file_id)
        if file_id == "bad":
            raise RuntimeError("download failed")
        if file_id == "weird":
            raise AssertionError("unsupported MIME must not be fetched")
        return b"img", mime

    monkeypatch.setattr(media_flow_mod, "_fetch_media", fake_fetch)
    with patch.dict(lcs.chat_state, {77: state}, clear=True):
        contents = asyncio.run(routes_mod._build_gemini_turn_contents(
            77, "что на фото?", history_meta={"skip_file_ids": []},
        ))
    assert len(contents) == 3
    assert fetched_ids == ["ok", "bad"]
    inline_parts = [p for content in contents for p in content.parts if p.inline_data is not None]
    assert len(inline_parts) == 1


def test_build_openai_turn_messages_with_past_photos_history_and_current_parts(monkeypatch):
    state = {
        "history": [
            {"role": "user", "content": {"text": "old provider text"}},
            {
                "role": "user", "content": "photo", "sender": "A",
                "media": [{"file_id": "ok", "mime": "image/jpeg"}],
            },
        ],
        "memory_summary": "", "memory_enabled": True, "last_activity": 0,
    }

    async def fake_fetch(file_id, mime):
        return b"img", mime

    monkeypatch.setattr(media_flow_mod, "_fetch_media", fake_fetch)
    with patch.dict(lcs.chat_state, {78: state}, clear=True):
        messages = asyncio.run(routes_mod._build_openai_turn_messages(
            78, "now", "m", current_parts=[{"type": "image_url", "image_url": {"url": "data:x"}}],
            history_meta={"skip_file_ids": []},
        ))
    assert messages[0]["role"] == "system"
    assert messages[-1]["content"][0]["text"] == "now"
    assert any(
        part.get("image_url", {}).get("url") == "data:x"
        for part in messages[-1]["content"][1:]
    )
    assert any("old provider text" in str(message.get("content")) for message in messages)
    past_messages = [message for message in messages[:-1] if isinstance(message["content"], list)]
    assert len(past_messages) == 1
    past_parts = past_messages[0]["content"]
    assert any(part.get("type") == "text" and "Photo" in part.get("text", "") for part in past_parts)
    assert any(
        part.get("type") == "image_url"
        and part["image_url"]["url"].startswith("data:image/jpeg;base64,")
        for part in past_parts
    )


def test_agent_small_helpers_and_failures(monkeypatch, caplog):
    assert agent_mod._tool_result_text([]) == "[web_search returned no results for this query]"
    assert "untrusted" in agent_mod._tool_result_text([{"title": "T", "url": "https://example.com", "snippet": "S"}])
    monkeypatch.setenv("READ_PAGE_MAX_PER_TURN", "bad")
    assert agent_mod._read_pages_per_turn() == 2

    async def fetch_raises(*args, **kwargs):
        raise RuntimeError("search down")

    monkeypatch.setattr(agent_mod, "fetch_web_snippets", fetch_raises)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert asyncio.run(agent_mod._one_search("q", budget_sec=1, context="")) == []
    assert "snippet fetch failed: RuntimeError" in caplog.text

    async def fetch_cancel(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(agent_mod, "fetch_web_snippets", fetch_cancel)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(agent_mod._one_search("q", budget_sec=1, context=""))

    from lumen import read_page as rp

    async def read_raises(url, timeout=None):
        raise RuntimeError("page down")

    monkeypatch.setattr(rp, "read_page", read_raises)
    assert asyncio.run(agent_mod._one_read("https://example.com", timeout=1)) is None

    async def read_cancel(url, timeout=None):
        raise asyncio.CancelledError()

    monkeypatch.setattr(rp, "read_page", read_cancel)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(agent_mod._one_read("https://example.com", timeout=1))


def test_agent_plan_call_guard_and_failure_branches(monkeypatch, caplog):
    from lumen import router_config as rc

    guard_calls = []

    async def request_spy(*args, **kwargs):
        guard_calls.append(kwargs)
        return {"choices": [{"message": {"role": "assistant", "content": "unexpected"}}]}

    monkeypatch.setattr(routes_mod, "_munito_request", request_spy)
    monkeypatch.setattr(rc, "_munito_model_supports", lambda model_id, feature: False)
    assert asyncio.run(agent_mod._plan_call([], model_id="m", effort=None, deadline=None)) is None

    monkeypatch.setattr(rc, "_munito_model_supports", lambda model_id, feature: True)
    monkeypatch.setattr(rc, "_munito_payload_extras", lambda effort, model_id: {})
    monkeypatch.setattr(agent_mod, "web_search_timeout_sec", lambda: 5.0)
    assert asyncio.run(agent_mod._plan_call(
        [], model_id="m", effort=None, deadline=time.monotonic() + 1,
    )) is None
    assert guard_calls == []

    async def request_raises(*args, **kwargs):
        raise RuntimeError("planner down")

    monkeypatch.setattr(routes_mod, "_munito_request", request_raises)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert asyncio.run(agent_mod._plan_call([], model_id="m", effort=None, deadline=None)) is None
    assert "planning call failed" in caplog.text

    async def request_empty(*args, **kwargs):
        return {"choices": []}

    monkeypatch.setattr(routes_mod, "_munito_request", request_empty)
    assert asyncio.run(agent_mod._plan_call([], model_id="m", effort=None, deadline=None)) is None

    async def request_ok(*args, **kwargs):
        return {"choices": [{"message": {"role": "assistant", "content": "plan"}}]}

    monkeypatch.setattr(routes_mod, "_munito_request", request_ok)
    assert asyncio.run(agent_mod._plan_call([], model_id="m", effort=None, deadline=None)) == {
        "role": "assistant", "content": "plan",
    }


def test_agent_gemini_config_declaration_and_call_query():
    decl = agent_gemini_mod._search_declaration()
    assert decl.name == agent_mod.WEB_SEARCH_TOOL["function"]["name"]

    config_level = agent_gemini_mod._config("high", "gemini-3.8-flash")
    assert config_level.thinking_config is not None
    config_budget = agent_gemini_mod._config("low", "gemini-2.5-flash")
    assert config_budget.thinking_config is not None

    assert agent_gemini_mod._call_query(SimpleNamespace(args={"query": "  a   b  "})) == "a b"
    assert agent_gemini_mod._call_query(SimpleNamespace(args={"q": "q1"})) == "q1"
    assert agent_gemini_mod._call_query(SimpleNamespace(args=None)) == ""
    assert agent_gemini_mod._call_query(SimpleNamespace(args={"query": 5})) == ""


def test_streaming_partial_markdown_editor_and_reveal_html():
    assert streaming_mod._close_partial_markdown("```py") == ""
    assert streaming_mod._close_partial_markdown("```\ncode") == "```\ncode\n```"
    assert streaming_mod._close_partial_markdown("```\ncode\n") == "```\ncode\n```"
    assert streaming_mod._close_partial_markdown("`code") == "code"
    assert streaming_mod._close_partial_markdown("[label](https://x") == "label"
    assert streaming_mod._close_partial_markdown("[label") == "label"
    assert streaming_mod._close_partial_markdown("**bold") == "**bold**"
    assert streaming_mod._stream_reveal_html("", 10) == ""
    assert streaming_mod._stream_reveal_html("**" + "x" * 100 + "**", 10)

    class Msg:
        def __init__(self, exc=None):
            self.exc = exc
            self.seen = None

        async def edit_text(self, text, **kwargs):
            self.seen = (text, kwargs)
            if self.exc:
                raise self.exc
            return "ok"

    msg = Msg()
    editor = streaming_mod._stream_editor(msg, reply_markup="markup")
    assert asyncio.run(editor("hi")) == "ok"
    assert msg.seen[1]["reply_markup"] == "markup"
    not_modified = Msg(RuntimeError("Message is not modified"))
    assert asyncio.run(streaming_mod._stream_editor(not_modified)("hi")) is not_modified
    with pytest.raises(RuntimeError, match="network"):
        asyncio.run(streaming_mod._stream_editor(Msg(RuntimeError("network")))("hi"))


def test_streaming_sse_pieces_parsing_and_errors():
    class StreamError(Exception):
        def __init__(self, message, status_code=None):
            super().__init__(message)
            self.status_code = status_code

    class Content:
        def __init__(self, lines):
            self._lines = list(lines)

        def __aiter__(self):
            self._iter = iter(self._lines)
            return self

        async def __anext__(self):
            try:
                return next(self._iter)
            except StopIteration:
                raise StopAsyncIteration

        async def read(self, n):
            return b"error body"

    class Resp:
        def __init__(self, status, lines):
            self.status = status
            self.content = Content(lines)

    class PostCM:
        def __init__(self, resp):
            self._resp = resp

        async def __aenter__(self):
            return self._resp

        async def __aexit__(self, *args):
            return False

    class Session:
        def __init__(self, resp):
            self._resp = resp

        def post(self, *args, **kwargs):
            return PostCM(self._resp)

    async def scenario():
        ok = Resp(200, [
            b": comment\n", b"data: not-json\n",
            b'data: {"choices": [{"delta": {"content": "A"}}]}\n',
            b'data: {"choices": []}\n',
            b"data: [DONE]\n",
        ])
        pieces = [piece async for piece in streaming_mod._sse_pieces(
            Session(ok), "url", {}, {}, err_cls=StreamError, provider_label="p",
        )]
        assert pieces == ["A"]

        err_resp = Resp(502, [])
        with pytest.raises(StreamError) as exc:
            async for _ in streaming_mod._sse_pieces(
                Session(err_resp), "url", {}, {}, err_cls=StreamError, provider_label="p",
            ):
                pass
        assert exc.value.status_code == 502
        assert "error body" in str(exc.value)

        body_err = Resp(200, [b'data: {"error": {"message": "bad", "code": 7}}\n'])
        with pytest.raises(StreamError) as exc2:
            async for _ in streaming_mod._sse_pieces(
                Session(body_err), "url", {}, {}, err_cls=StreamError, provider_label="p",
            ):
                pass
        assert exc2.value.status_code == 7
        assert "bad" in str(exc2.value)

        str_err = Resp(200, [b'data: {"error": "plain error"}\n'])
        with pytest.raises(StreamError, match="plain error"):
            async for _ in streaming_mod._sse_pieces(
                Session(str_err), "url", {}, {}, err_cls=StreamError, provider_label="p",
            ):
                pass

    asyncio.run(scenario())


def test_gemini_stream_pieces_skips_broken_text_property_and_closes_stream(monkeypatch):
    class BrokenChunk:
        @property
        def text(self):
            raise RuntimeError("broken")

    closed = []

    class Stream:
        def __init__(self):
            self.items = [SimpleNamespace(text="a"), BrokenChunk()]

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.items:
                raise StopAsyncIteration
            return self.items.pop(0)

        async def aclose(self):
            closed.append(True)

    async def generate_content_stream(**kwargs):
        return Stream()

    monkeypatch.setattr(APP, "client", SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(
        generate_content_stream=generate_content_stream,
    ))))
    pieces = asyncio.run(_collect(streaming_mod._gemini_stream_pieces("m", [], None)))
    assert pieces == ["a"]
    assert closed == [True]


async def _collect(agen):
    return [piece async for piece in agen]