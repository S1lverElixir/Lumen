"""Memory formatting, Rich send/edit fallbacks and error classification edge cases."""

import asyncio
from types import SimpleNamespace

from lumen import errors as lumen_errors
from lumen import limits as lumen_limits
from lumen import memory as lumen_memory
from lumen import message_parse as lumen_message_parse
from lumen import sending as lumen_rich
from lumen import route_execution as lumen_routes
from lumen import transport_calls as lumen_transport
from lumen.app_context import APP


def test_errors_edge_classification_and_broken_exception_attributes():
    assert lumen_errors._is_empty_like(0) is True
    assert lumen_errors._is_empty_like(object()) is False
    assert lumen_errors._classify_model_error(None, "payment required") == "paid"

    class Weird(Exception):
        @property
        def status_code(self):
            raise RuntimeError("no status")

        @property
        def _lumen_tg_error_code(self):
            raise RuntimeError("no code")

        @property
        def retry_after(self):
            raise RuntimeError("no retry")

    exc = Weird()
    assert lumen_errors._exc_struct_status(exc) is None
    assert lumen_errors._exc_struct_label(exc) == "Weird"


def test_memory_time_markers_and_plain_value_edges(monkeypatch):
    assert lumen_memory._ts(True) is None
    assert lumen_memory._ts("123") is None
    assert lumen_memory._clock(1e20) == ""
    marker = lumen_memory._media_marker([
        {"mime": "image/jpeg"}, {"mime": "image/webp"}, {"mime": "video/mp4"},
        {"mime": "audio/ogg"}, {"mime": "application/pdf"},
    ])
    assert marker == "[фото/стикер/видео/аудио/файл ×5]"
    assert lumen_memory._media_marker([None]) == "[вложение]"
    assert lumen_memory._media_marker("bad") == ""

    monkeypatch.setattr(lumen_routes, "_or_extract_text", lambda value: " extracted ")
    assert lumen_memory._plain_value({"content": "x"}) == "extracted"
    monkeypatch.setattr(lumen_routes, "_or_extract_text", lambda value: (_ for _ in ()).throw(RuntimeError("x")))
    assert lumen_memory._plain_value([{"text": "x"}]) == ""
    assert lumen_memory.entry_plain_text("not-a-dict") == ""


def test_memory_photo_context_limit_falls_back_when_reference_checker_raises(monkeypatch):
    monkeypatch.setattr(
        lumen_message_parse, "_looks_like_media_reference",
        lambda text: (_ for _ in ()).throw(RuntimeError("checker")),
    )
    assert lumen_memory.photo_context_limit("это фото") == lumen_memory.PHOTO_CONTEXT_MAX


def test_memory_format_entry_and_summary_line_empty_variants():
    assert lumen_memory.format_entry("bad") == ""
    assert lumen_memory.format_entry({"role": "assistant", "content": ""}) == ""
    assert lumen_memory.format_entry({"role": "user", "content": ""}) == ""
    assert lumen_memory.format_entry({"role": "user", "content": "", "media": [{"mime": "image/jpeg"}]}) == "[фото]"
    assert lumen_memory.format_summary_line("bad") == ""
    assert lumen_memory.format_summary_line({"role": "assistant", "content": ""}) == ""
    assert lumen_memory.format_summary_line({"role": "user", "content": ""}) == ""
    assert lumen_memory.format_summary_line({"role": "user", "content": "hi", "sender": "A"}) == "user (A): hi"


def test_memory_media_ref_null_and_error_branches(monkeypatch):
    assert lumen_memory.media_ref(None) is None
    monkeypatch.setattr(lumen_memory, "_media_file_id_and_mime", lambda source: (_ for _ in ()).throw(RuntimeError("bad")))
    assert lumen_memory.media_ref(object()) is None
    monkeypatch.setattr(lumen_memory, "_media_file_id_and_mime", lambda source: ("", "image/jpeg", None))
    assert lumen_memory.media_ref(object()) is None
    monkeypatch.setattr(lumen_memory, "_media_file_id_and_mime", lambda source: ("file-1", "IMAGE/JPEG", None))
    assert lumen_memory.media_ref(object()) == {"file_id": "file-1", "mime": "image/jpeg"}


def test_memory_append_repairs_non_list_history():
    state = {"history": "broken"}
    lumen_memory.append_user(state, "hello")
    assert state["history"][0]["content"] == "hello"
    state2 = {"history": "broken"}
    lumen_memory.append_assistant(state2, "answer")
    assert state2["history"][0]["content"] == "answer"


def test_memory_recent_media_skips_malformed_entries_and_filters_sender():
    history = [
        "not-a-dict",
        {"role": "assistant", "media": [{"file_id": "a1", "mime": "image/jpeg"}]},
        {"role": "user", "sender_id": 5, "media": "not-a-list"},
        {"role": "user", "sender_id": 5, "media": [
            {"file_id": "old", "mime": "image/jpeg"},
        ]},
        {"role": "user", "sender_id": 5, "media": [
            {"file_id": "new", "mime": "image/jpeg"},
            {"file_id": "old", "mime": "image/jpeg"},
            "bad-ref",
        ]},
    ]
    state = {"history": history}
    assert lumen_memory.recent_media(state, "photo", max_items=0) == []
    assert lumen_memory.recent_media(state, "photo", max_items=5, any_sender=False, sender_id=None) == []
    assert lumen_memory.recent_media(state, "photo", max_items=5, any_sender=False, sender_id=6) == []
    found = lumen_memory.recent_media(state, "photo", max_items=5, any_sender=False, sender_id=5)
    assert [ref["file_id"] for _entry, ref in found] == ["new", "old"]


def test_memory_pending_instruction_branches(monkeypatch):
    assert lumen_memory.pending_instruction({"history": "bad"}, 5) is None
    now = 1000.0
    old_state = {"history": [{"role": "user", "sender_id": 5, "ts": 500, "content": "скину фото"}]}
    assert lumen_memory.pending_instruction(old_state, 5, now=now, window_sec=100) is None

    mixed = {"history": [
        {"role": "user", "sender_id": 5, "ts": 990, "content": "что мне больше идёт?"},
        "not-a-dict",
        {"role": "user", "sender_id": 5, "ts": 995, "content": 123},
        {"role": "user", "sender_id": 5, "ts": 995, "content": "   "},
        {"role": "user", "sender_id": 9, "ts": 995, "content": "скину фото"},
        {"role": "user", "sender_id": 5, "ts": 995, "media": [{"file_id": "f"}], "content": "скину фото"},
        {"role": "assistant", "ts": 995, "content": "скину фото"},
    ]}
    assert lumen_memory.pending_instruction(mixed, 5, now=now, window_sec=100, window_msgs=20) == "что мне больше идёт?"


def test_memory_summary_batch_slices_single_oversized_line():
    text, consumed = lumen_memory.summary_batch("", [{"role": "user", "content": "x" * 200}], max_chars=30)
    assert consumed == 1
    assert "…" in text
    assert len(text.splitlines()[-1]) == 30


def test_rich_guest_helpers_and_missing_editor_branches(monkeypatch):
    assert lumen_rich.is_guest_message({}) is False
    assert lumen_rich.is_guest_message({"guest_query_id": "q"}) is True
    guest_calls = []

    async def fake_answer_guest(message, text):
        guest_calls.append(text)

    original_answer_guest = lumen_rich._answer_guest_text
    monkeypatch.setattr(lumen_rich, "_answer_guest_text", fake_answer_guest)
    asyncio.run(lumen_rich._send_text({"guest_query_id": "q"}, "hello"))
    assert guest_calls == ["hello"]
    asyncio.run(original_answer_guest(SimpleNamespace(guest_query_id=None), "hello"))

    monkeypatch.setattr(lumen_limits, "RICH_MESSAGES_ENABLED", True)
    old_bot = APP.bot
    APP.bot = SimpleNamespace()
    try:
        assert asyncio.run(lumen_rich._try_send_rich(SimpleNamespace(), "<b>x</b>", is_first_chunk=True)) is None
        assert asyncio.run(lumen_rich._try_edit_rich(None, "<b>x</b>")) is False
        normal_msg = SimpleNamespace(chat=SimpleNamespace(id=1, type="private"), message_id=2)
        assert asyncio.run(lumen_rich._try_edit_rich(normal_msg, "<b>x</b>")) is False
    finally:
        APP.bot = old_bot


def test_rich_send_text_plain_fallbacks_for_first_and_later_chunks(monkeypatch):
    monkeypatch.setattr(lumen_limits, "RICH_MESSAGES_ENABLED", False)
    monkeypatch.setattr(lumen_limits, "TG_MAX_LEN", 10)
    calls = []

    async def fake_tg_call(fn, *args, **kwargs):
        calls.append((fn, args, kwargs))
        return None

    async def fake_typing_sleep(sec):
        return None

    monkeypatch.setattr(lumen_transport, "_tg_call", fake_tg_call)
    sent = []

    class FakeMessage:
        chat = SimpleNamespace(id=1, type="group")

        async def reply(self, text, **kwargs):
            sent.append((text, kwargs))
            return "reply-sent"

    old_bot = APP.bot
    APP.bot = SimpleNamespace(send_message=lambda **kw: sent.append(("send_message", kw)))
    try:
        asyncio.run(lumen_rich._send_text(FakeMessage(), "**one** two three four", parse_html=True))
    finally:
        APP.bot = old_bot
    # Each chunk tries HTML (None) and then the plain fallback.
    assert len(calls) >= 4 and len(calls) % 2 == 0
    for html_call, plain_call in zip(calls[0::2], calls[1::2]):
        assert html_call[2]["parse_mode"].value == "HTML"
        assert plain_call[2]["parse_mode"] is None


def test_rich_edit_message_quietly_plain_fallback(monkeypatch):
    monkeypatch.setattr(lumen_limits, "RICH_MESSAGES_ENABLED", False)
    calls = []

    async def fake_tg_call(fn, *args, **kwargs):
        calls.append((fn, args, kwargs))
        return None if len(calls) == 1 else SimpleNamespace(message_id=1)

    monkeypatch.setattr(lumen_transport, "_tg_call", fake_tg_call)

    class FakeMsg:
        async def edit_text(self, text, **kwargs):
            return SimpleNamespace(message_id=1)

    assert asyncio.run(lumen_rich._edit_message_quietly(FakeMsg(), "**bold** text")) is True
    assert calls[0][2]["parse_mode"].value == "HTML"
    assert calls[1][2]["parse_mode"] is None
    assert calls[1][1][0] == "bold text"


def test_error_status_survives_throwing_response_property():
    class Hostile(Exception):
        @property
        def response(self):
            raise RuntimeError("boom")

    exc = Hostile("timeout")
    assert lumen_errors._error_status(exc, "") is None
    assert isinstance(lumen_errors._or_error_msg(exc, "en"), str)
