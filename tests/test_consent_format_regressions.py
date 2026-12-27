"""Regression tests for consent migration, formatting and finalization."""

import time
from unittest.mock import patch

from lumen import chat_state as lumen_chat_state
from lumen import quotas as lq
from lumen import transport_calls as lumen_transport_calls


def test_merge_consent_maps_keeps_newer_local_optout():
    # During a quota outage the person can turn collection on and then off again:
    # local holds optout=now, clean=now-10, while the last remote snapshot still
    # has an older optout. The merge must keep the newer opt-out, not the older
    # remote one that the clean-after pass then lifts.
    now = time.time()
    local = {
        lumen_chat_state.TRACE_OPTOUT_KEY: {"42": now},
        lumen_chat_state.TRACE_CLEAN_AFTER_KEY: {"42": now - 10},
    }
    with patch.dict(lq.GLOBAL_QUOTA, {
        lumen_chat_state.TRACE_OPTOUT_KEY: {"42": now - 20},
        lumen_chat_state.TRACE_CLEAN_AFTER_KEY: {},
    }, clear=True):
        lq._merge_consent_maps(local)
        assert lq.GLOBAL_QUOTA[lumen_chat_state.TRACE_OPTOUT_KEY].get("42") == now


def test_startup_consent_migration_sees_chat_mirror(monkeypatch, tmp_path):
    # The pending-migration journal is drained at startup. It used to run before
    # chat snapshots were restored, so an opt-out that survived only in the chat
    # mirror was copied to nowhere and the journal line was dropped.
    import json

    old_id, new_id = -100900, -100901
    mirror_ts = 1_700_000_000.0
    journal = tmp_path / "migrations.jsonl"
    journal.write_text(json.dumps({"old": old_id, "new": new_id}) + "\n", encoding="utf-8")
    snapshot = lumen_chat_state._serialize_chat_state(
        {"history": [], "recent_media_ids": {}}, trace_optout=mirror_ts,
    )

    def _read(key, path):
        if key == lumen_chat_state.CHAT_INDEX_KEY:
            return json.dumps([old_id])
        if key == lumen_chat_state._chat_storage_key(old_id):
            return json.dumps(snapshot)
        return None

    def _load_quota():
        lq.GLOBAL_QUOTA.clear()
        return True

    monkeypatch.setattr(lumen_chat_state, "_PENDING_MIGRATIONS_FILE", journal)
    monkeypatch.setattr(lumen_chat_state, "_load_replacement_journal", lambda: True)
    monkeypatch.setattr(lumen_chat_state, "_restore_pending_replacement_chats", lambda: set())
    monkeypatch.setattr(lumen_chat_state, "_startup_read_text", _read)
    monkeypatch.setattr(lumen_chat_state, "_save_quota_payload", lambda *a, **k: True)
    monkeypatch.setattr(lumen_chat_state, "_finish_interrupted_chat_deletions", lambda pending: set())
    monkeypatch.setattr(lq, "load_global_quota", _load_quota)
    with patch.dict(lumen_chat_state.chat_state, {}, clear=True):
        lumen_chat_state._load_state_from_disk()
        assert str(new_id) in lumen_chat_state._trace_optout_map()


def test_empty_telegram_base_url_means_default():
    # TELEGRAM_API_BASE_URL= in .env used to become a relative aiogram base
    # "/bot{token}/{method}", so every Telegram call failed.
    normalize = lumen_transport_calls._normalize_telegram_base_url
    assert normalize("") == "https://api.telegram.org"
    assert normalize("   ") == "https://api.telegram.org"


def test_export_reason_ignores_provably_missing_chat_snapshot(monkeypatch):
    # An index id whose per-chat key is provably absent has nothing to back up.
    # Counting it as "not loaded" blocked /export_state forever, stopping the
    # daily backup workflow.
    from lumen import admin as lumen_admin

    monkeypatch.setattr(lumen_chat_state, "_chat_snapshot_unloaded", set())
    monkeypatch.setattr(lumen_chat_state, "_legacy_migration_pending_ids", set())
    monkeypatch.setattr(lumen_chat_state, "_pending_chat_deletions", set())
    monkeypatch.setattr(lumen_chat_state, "_deleting_chat_ids", set())
    monkeypatch.setattr(lumen_chat_state, "_index_extra_ids", {42})
    monkeypatch.setattr(lumen_chat_state, "_chat_snapshot_missing", {42})
    with patch.dict(lumen_chat_state.chat_state, {}, clear=True):
        assert lumen_admin._export_snapshot_incomplete_reason() is None


def test_single_video_probe_wait_is_bounded_by_the_message_budget(monkeypatch):
    # The single-video path waited for the shared ffprobe/ffmpeg semaphore and ran both
    # subprocesses without the message budget, unlike the slideshow path: after /stop or
    # the deadline it kept the chat lock for up to 30 more seconds.
    import asyncio
    import contextlib
    from types import SimpleNamespace

    import pytest

    import bot
    from lumen import app_context, streaming
    from lumen import tiktok as lumen_tiktok
    from lumen import tiktok_flow
    from lumen import transport_calls as lumen_transport_calls

    async def scenario():
        semaphore = bot._tiktok_probe_semaphore
        permits = max(1, int(getattr(semaphore, "_value", 1)))
        for _ in range(permits):
            await semaphore.acquire()

        async def _release_later():
            await asyncio.sleep(1.0)
            for _ in range(permits):
                semaphore.release()

        release = asyncio.create_task(_release_later())
        monkeypatch.setattr(
            tiktok_flow, "_tiktok_video_candidates",
            lambda media: [{"key": "play", "label": "normal", "url": "https://cdn.example/v.mp4", "size": 0}],
        )

        async def _fake_download(*args, **kwargs):
            return b"video"

        async def _fake_probe(path):
            return 7, 640, 360

        async def _fake_thumb(path, duration):
            return None

        async def _fake_tg_call(*args, **kwargs):
            return None

        monkeypatch.setattr(lumen_tiktok, "_download_url_bin", _fake_download)
        monkeypatch.setattr(lumen_tiktok, "_probe_video_dimensions", _fake_probe)
        monkeypatch.setattr(lumen_tiktok, "_generate_video_thumbnail", _fake_thumb)
        monkeypatch.setattr(lumen_transport_calls, "_tg_call", _fake_tg_call)
        monkeypatch.setattr(app_context.APP, "bot", SimpleNamespace(send_video=lambda **kwargs: None))
        message = SimpleNamespace(chat=SimpleNamespace(id=-555), message_id=1)
        token = streaming._MSG_DEADLINE.set(time.monotonic() + 0.2)
        started = time.monotonic()
        try:
            with pytest.raises(Exception):
                await tiktok_flow._send_tiktok_single_video(
                    object(), {}, message, None, "author", {},
                )
        finally:
            elapsed = time.monotonic() - started
            streaming._MSG_DEADLINE.reset(token)
            release.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await release
        assert elapsed < 0.7, elapsed

    asyncio.run(scenario())


def test_truncated_code_fence_content_stays_literal():
    # The unclosed fence was closed only after its content had gone through the
    # markdown/HTML phases: raw HTML inside truncated code was rewritten.
    from lumen.formatting import _md_to_html, _md_to_rich_html

    for convert in (_md_to_html, _md_to_rich_html):
        html = convert("\u0060\u0060\u0060python\nx = <b>a</b> ** b")
        assert "&lt;b&gt;a&lt;/b&gt; ** b" in html


def test_nested_code_placeholder_is_restored():
    # A <pre> pair around inline code saves the inner code first and the wrapping
    # fence second: restoring in insertion order left the inner \x00CB0\x00 in the HTML.
    from lumen.formatting import _md_to_html, _md_to_rich_html

    for convert in (_md_to_html, _md_to_rich_html):
        html = convert("<pre>\n\u0060x\u0060\n</pre>")
        assert "\x00" not in html
        assert "<code>x</code>" in html


def test_split_text_chunks_reopens_a_truncated_code_fence():
    from lumen.formatting import _md_to_html, _split_text_chunks

    chunks = _split_text_chunks("\u0060\u0060\u0060python\n" + "result = a ** b\n" * 400)
    assert len(chunks) > 1
    for chunk in chunks[1:]:
        html = _md_to_html(chunk)
        assert "<pre>" in html
        assert "<b>" not in html


def test_split_text_chunks_does_not_break_inline_code_lists():
    from lumen.formatting import _md_to_html, _split_text_chunks

    text = "\u00601. one two three 2. four five six 3. seven eight nine\u0060"
    chunks = _split_text_chunks(text)
    assert chunks == [text]
    assert "<code>" in _md_to_html(chunks[0])


def test_split_image_variants_keeps_meaningful_leading_punctuation():
    from lumen.message_parse import _split_image_variants

    assert _split_image_variants("2 pictures -5 degrees") == (2, "-5 degrees")
    assert _split_image_variants("3 versions of .NET 8 logo") == (3, ".NET 8 logo")
    assert _split_image_variants("2 options, cat") == (2, "cat")


def test_stream_holds_back_unterminated_tool_call_span():
    # An opening tool-call marker used to be stripped while its payload stayed visible;
    # when the closing marker arrived the visible text shrank below the frozen boundary
    # and the rest of the answer was never shown. The span is held back instead.
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from lumen import router_config as lumen_router_config
    from lumen import streaming as lumen_streaming
    from lumen.app_context import APP
    from tests.bot_test_helpers import _FakeIncomingMessage, _FakeSentMessage

    class _RecordingBot:
        def __init__(self):
            self.sent = []

        async def send_message(self, **kwargs):
            message = _FakeSentMessage()
            self.sent.append((kwargs, message))
            return message

    chat_id = 999331
    pieces = [
        "Intro sentence. ",
        "<|tool_call_start|>",
        "payload with dots. " * 400,
        "<|tool_call_end|> TAILMARKER ",
        "final answer text. " * 200,
    ]

    async def _stream(*, model, contents, config=None):
        async def gen():
            for piece in pieces:
                yield SimpleNamespace(text=piece)
        return gen()

    fake_client = MagicMock()
    fake_client.aio.models.generate_content_stream = _stream
    incoming = _FakeIncomingMessage(chat_id)
    original_client, original_bot = APP.client, APP.bot
    APP.client = fake_client
    APP.bot = _RecordingBot()
    try:
        asyncio.run(lumen_streaming._try_gemini_streaming(
            chat_id, "question", incoming, lumen_router_config.DEFAULT_GEMINI_MODEL))
        displayed = [edit[0] for m in incoming.sent for edit in m.edits]
        displayed += [str(kw.get("text", "")) for kw, _m in APP.bot.sent]
        displayed += [edit[0] for _kw, m in APP.bot.sent for edit in m.edits]
        blob = "\n".join(displayed)
        assert "payload with dots" not in blob
        assert "TAILMARKER" in blob
    finally:
        APP.client, APP.bot = original_client, original_bot
        lumen_chat_state.chat_state.pop(chat_id, None)


def test_self_model_question_suppresses_search_for_all_possessives():
    from lumen.message_core import _wants_web_search

    for text in (
        "что нового в твоем движке",
        "какая последняя версия у твоего движка",
        "что нового в вашем движке",
        "в твоей модели",
        "в вашей модели",
    ):
        assert _wants_web_search(text) is False, text


def test_english_astronomy_questions_count_as_fresh():
    # The docs promise date-dependent astronomy (sunrise, sunset, moon) as freshness
    # triggers, but only the Russian words were in the trigger set.
    from lumen.message_core import _wants_web_search

    assert _wants_web_search("sunrise in Moscow") is True
    assert _wants_web_search("what time is sunset") is True
    assert _wants_web_search("moon phase") is True
    assert _wants_web_search("full moon tonight") is True
    # A scene description is not a freshness question.
    assert _wants_web_search("a beautiful sunset over the sea") is False


def test_city_case_form_matches_its_known_city():
    # "Mogilev" is not in the city form table, so it used to stay an unknown token:
    # the geocoder got the inflected form and the same-city filter dropped the
    # correct Mogilev snippet as "another city".
    from lumen.search import _cities_in, _filter_other_city

    assert _cities_in("погода в Могилёве") == ["Могилёв"]
    items = [{"title": "Могилёв: прогноз", "snippet": "Погода", "kind": "web", "url": "https://b"}]
    assert _filter_other_city(items, "погода в Могилёве") == items


def test_active_album_keeps_message_order_around_the_caption(monkeypatch):
    # The caption may be on the second photo, but the model must see the album in
    # message order: the file sent before the caption used to be appended after it.
    import asyncio
    from types import SimpleNamespace

    import bot
    from lumen import chat_state as lumen_chat_state
    from lumen import media_flow as lumen_media_flow
    from lumen import message_core as lumen_message_core
    from tests.bot_test_helpers import _FakeChat

    def album_message(file_id, caption=None):
        msg = SimpleNamespace(
            chat=_FakeChat(999985, bot.ChatType.PRIVATE),
            text=None, caption=caption,
            from_user=SimpleNamespace(id=777), reply_to_message=None, message_id=999985,
        )
        if file_id is not None:
            msg.photo = [SimpleNamespace(file_id=file_id, mime_type="image/jpeg")]
        return msg

    async def fake_fetch(file_id, mime):
        return (file_id.encode(), mime)

    async def allow_all(message):
        return False

    seen = {}

    async def fake_core(message, extra_media=None, **kwargs):
        seen["extra"] = extra_media
        seen["before"] = kwargs.get("media_before_main")

    monkeypatch.setattr(lumen_media_flow, "_fetch_media", fake_fetch)
    monkeypatch.setattr(lumen_message_core, "_reject_rate_limited_message", allow_all)
    monkeypatch.setattr(lumen_message_core, "_handle_message_core", fake_core)
    chat_id = 999985
    try:
        asyncio.run(lumen_message_core._process_media_group_buffers_locked([
            album_message("f1"),
            album_message("f2", caption="опиши"),
            album_message("f3"),
        ]))
        assert seen["before"] == [(b"f1", "image/jpeg")]
        assert seen["extra"] == [(b"f3", "image/jpeg")]
        assert lumen_message_core._ordered_media_list(
            seen["before"], (b"f2", "image/jpeg"), seen["extra"],
        ) == [
            (b"f1", "image/jpeg"),
            (b"f2", "image/jpeg"),
            (b"f3", "image/jpeg"),
        ]
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)
        lumen_chat_state._dirty_chat_ids.discard(chat_id)


def test_env_switch_accepts_both_spellings(monkeypatch):
    # Before this, each switch parsed its own way: RICH_MESSAGES_ENABLED compared to
    # "1", so "true" silently disabled rich messages, and TIKTOK_GROUP_REQUIRE_MENTION
    # ignored "true" entirely.
    import inspect

    import bot
    from lumen import limits as lumen_limits

    for value in ("1", "true", "YES", "on"):
        monkeypatch.setenv("LUMEN_TEST_SWITCH", value)
        assert lumen_limits._env_switch("LUMEN_TEST_SWITCH", False) is True, value
    for value in ("0", "false", "No", "off"):
        monkeypatch.setenv("LUMEN_TEST_SWITCH", value)
        assert lumen_limits._env_switch("LUMEN_TEST_SWITCH", True) is False, value
    monkeypatch.setenv("LUMEN_TEST_SWITCH", "typo")
    assert lumen_limits._env_switch("LUMEN_TEST_SWITCH", True) is True
    monkeypatch.delenv("LUMEN_TEST_SWITCH")
    assert lumen_limits._env_switch("LUMEN_TEST_SWITCH", False) is False
    # The switches that used to accept only the literal "1" go through the shared grammar.
    assert "_env_switch(\"RICH_MESSAGES_ENABLED\", True)" in inspect.getsource(lumen_limits)
    bot_source = inspect.getsource(bot)
    assert "_env_switch(\"PICK_BUTTONS_ENABLED\", True)" in bot_source
    assert "_env_switch(\"TIKTOK_GROUP_REQUIRE_MENTION\", False)" in bot_source


def test_stream_strips_search_marker_from_text():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from lumen import router_config as lumen_router_config
    from lumen import streaming as lumen_streaming
    from lumen.app_context import APP
    from tests.bot_test_helpers import _FakeIncomingMessage, _FakeSentMessage

    class _RecordingBot:
        def __init__(self):
            self.sent = []

        async def send_message(self, **kwargs):
            message = _FakeSentMessage()
            self.sent.append((kwargs, message))
            return message

    chat_id = 999332
    pieces = ["[[SEARCH]] Hello world. ", "tail text. " * 20]

    async def _stream(*, model, contents, config=None):
        async def gen():
            for piece in pieces:
                yield SimpleNamespace(text=piece)
        return gen()

    fake_client = MagicMock()
    fake_client.aio.models.generate_content_stream = _stream
    incoming = _FakeIncomingMessage(chat_id)
    original_client, original_bot = APP.client, APP.bot
    APP.client = fake_client
    APP.bot = _RecordingBot()
    try:
        answer, _ = asyncio.run(lumen_streaming._try_gemini_streaming(
            chat_id, "question", incoming, lumen_router_config.DEFAULT_GEMINI_MODEL))
        blob = "\n".join(edit[0] for m in incoming.sent for edit in m.edits)
        assert "[[SEARCH]]" not in blob
        assert "Hello world" in blob
        assert "[[SEARCH]]" not in (answer or "")
        history = "\n".join(str(item.get("content", "")) for item in lumen_chat_state.chat_state[chat_id]["history"])
        assert "[[SEARCH]]" not in history
    finally:
        APP.client, APP.bot = original_client, original_bot
        lumen_chat_state.chat_state.pop(chat_id, None)
