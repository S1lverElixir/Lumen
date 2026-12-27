"""Regression tests for search, media and platform behavior."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import bot
from lumen import chat_state as lumen_chat_state
from lumen import message_core as lumen_message_core


def test_guest_removed_lang_command_never_reaches_core(monkeypatch):
    events = []
    fake_msg = SimpleNamespace(
        chat=SimpleNamespace(id=910001, type=bot.ChatType.PRIVATE),
        guest_query_id="g-lang",
        text="/lang",
        caption=None,
        from_user=SimpleNamespace(id=710001),
        sender_chat=None,
    )

    class _StubMessage:
        @staticmethod
        def model_validate(data, context=None):
            return fake_msg

    async def fake_core(message):
        events.append("core")

    async def fake_acquire(chat_id, timeout):
        events.append(("lock", chat_id))
        raise AssertionError("removed /lang must not take the chat lock")

    monkeypatch.setattr(lumen_message_core, "Message", _StubMessage)
    monkeypatch.setattr(lumen_message_core, "_handle_message_core", fake_core)
    monkeypatch.setattr(lumen_chat_state, "acquire_chat_lock", fake_acquire)

    asyncio.run(lumen_message_core._process_raw_update({
        "guest_message": {"message_id": 1, "guest_query_id": "g-lang"},
    }))

    assert events == []
    lumen_chat_state.chat_state.pop(910001, None)


def test_removed_lang_caption_poisons_the_rest_of_the_album(monkeypatch):
    from lumen import media_flow as lumen_media_flow

    chat_id = 910002
    mgid = "mg-lang-removed"
    user = SimpleNamespace(id=710002)

    def _photo_msg(caption=None):
        photo = SimpleNamespace(file_id="file_lang_album", mime_type=None, file_name=None)
        return SimpleNamespace(
            chat=SimpleNamespace(id=chat_id, type=bot.ChatType.PRIVATE), from_user=user,
            media_group_id=mgid, text=None, caption=caption, reply_to_message=None,
            photo=[photo], video=None, animation=None, video_note=None,
            voice=None, audio=None, document=None, sticker=None,
            entities=[], caption_entities=[],
            forward_origin=None, forward_from=None, forward_from_chat=None, forward_date=None,
            sender_chat=None,
        )

    downloaded, handled = [], []

    async def fake_fetch(file_id, mime):
        downloaded.append(file_id)
        return (b"x", "image/jpeg")

    async def fake_core(message, extra_media=None, **kwargs):
        handled.append(message)

    monkeypatch.setattr(lumen_media_flow, "_fetch_media", fake_fetch)
    monkeypatch.setattr(lumen_message_core, "_handle_message_core", fake_core)
    try:
        bot._mg_buffers[mgid] = [_photo_msg()]
        asyncio.run(bot._handle_message(_photo_msg(caption="/lang")))
        assert mgid in lumen_message_core._mg_poisoned
        asyncio.run(lumen_message_core._process_media_group_buffers(mgid))
        assert downloaded == []
        assert handled == []
        assert chat_id not in lumen_chat_state.chat_state
    finally:
        bot._mg_buffers.pop(mgid, None)
        bot._mg_tasks.pop(mgid, None)
        lumen_message_core._mg_poisoned.pop(mgid, None)
        lumen_chat_state.chat_state.pop(chat_id, None)



def test_search_monthly_usage_resyncs_after_quota_recovery():
    from lumen import quotas as lumen_quotas
    from lumen import search
    from lumen import state_storage

    day = state_storage._current_quota_day()
    month = day[:7]
    search.reset_search_counters_for_tests()
    lumen_quotas.GLOBAL_QUOTA.clear()
    lumen_quotas.GLOBAL_QUOTA.update({
        "quota_day": day,
        "gemini": {},
        "banned_users": {},
        "ban_meta": {},
        lumen_quotas.USER_DAILY_KEY: {},
        lumen_quotas.STATS_KEY: {field: 0 for field in lumen_quotas._STATS_FIELDS},
        lumen_quotas.SEARCH_USAGE_KEY: {"month": month, "calls": 1},
        "last_storage_write_ts": 0.0,
    })
    # One owner search ran during an outage, so the in-memory counter is 1.
    search._search_api_day = day
    search._search_api_calls = 1
    search._search_api_month = month
    search._search_api_month_calls = 1
    remote = {
        "quota_day": day,
        "gemini": {},
        "banned_users": {},
        "ban_meta": {},
        lumen_quotas.USER_DAILY_KEY: {},
        lumen_quotas.STATS_KEY: {field: 0 for field in lumen_quotas._STATS_FIELDS},
        lumen_quotas.SEARCH_USAGE_KEY: {"month": month, "calls": 900},
        "last_storage_write_ts": 0.0,
    }

    assert lumen_quotas._apply_recovered_quota(remote) is True
    assert lumen_quotas.GLOBAL_QUOTA[lumen_quotas.SEARCH_USAGE_KEY]["calls"] == 901
    assert search.search_api_calls_this_month() == 901
    assert search.search_api_budget_left() is False



def test_second_search_marker_removes_stale_status_bubble(rate_guard_setup, monkeypatch):
    from unittest.mock import AsyncMock
    from lumen import message_core as mc
    from lumen import route_execution as lumen_routes
    from lumen import sending as lumen_rich
    from lumen.search import _SearchRequested
    from tests.bot_test_helpers import _FakeIncomingMessage

    rate_guard_setup()
    message = _FakeIncomingMessage(910003)
    message.from_user = SimpleNamespace(id=710003)
    message.text = "расскажи короткий анекдот"
    message.message_id = 77
    message.reply_to_message = None
    message.media_group_id = None
    message.sender_chat = None
    message.forward_origin = None
    message.forward_from = None
    message.forward_from_chat = None
    message.forward_date = None
    message.guest_query_id = None
    placeholder = SimpleNamespace(delete=AsyncMock())

    class _FakeStatus:
        def __init__(self):
            self.message = placeholder
            self.reply_markup = None
            self.has_stop_keyboard = False
            self.deleted = False
            self.stopped = False

        def add_done(self, *args, **kwargs):
            pass

        def set_sources(self, *args, **kwargs):
            pass

        async def set_phase(self, *args, **kwargs):
            pass

        async def stop(self):
            self.stopped = True

        async def delete(self):
            self.deleted = True

    status = _FakeStatus()

    monkeypatch.setattr(mc, "_resolve_incoming_media", AsyncMock(return_value=("", None)))
    monkeypatch.setattr("lumen.status.StatusMessage.start", AsyncMock(return_value=None))
    monkeypatch.setattr(mc.StatusMessage, "from_message", lambda *a, **k: status)
    monkeypatch.setattr(mc, "_gather_web_evidence", AsyncMock(return_value=([], [], False, {})))
    monkeypatch.setattr(lumen_routes, "_run_route", AsyncMock(side_effect=[
        _SearchRequested(placeholder), _SearchRequested(None),
    ]))
    monkeypatch.setattr(lumen_rich, "_safe_reply", AsyncMock())

    asyncio.run(mc._handle_message_core(message))

    assert status.deleted is True
    lumen_chat_state.chat_state.pop(910003, None)



def test_draw_series_skips_paid_prepare_when_quota_load_failed(monkeypatch):
    from lumen import commands as lumen_commands

    message = SimpleNamespace(
        chat=SimpleNamespace(id=910004, type=bot.ChatType.PRIVATE),
        from_user=SimpleNamespace(id=710004),
        sender_chat=None,
    )
    prepared, draws = [], []

    async def fake_prepare(*args, **kwargs):
        prepared.append(1)
        return "prepared description"

    async def fake_draw(*args, **kwargs):
        draws.append(kwargs)

    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", True)
    monkeypatch.setattr(lumen_commands, "_prepare_draw_prompt", fake_prepare)
    monkeypatch.setattr(lumen_commands, "inline_draw", fake_draw)

    asyncio.run(lumen_commands.inline_draw_variants(message, "кот в шляпе", variants=2))

    assert prepared == []
    assert len(draws) == 1



def test_enabling_collection_after_mirror_only_optout_starts_new_trace_context(monkeypatch):
    from lumen import quotas as lumen_quotas

    chat_id = 910005
    async def _saved():
        return True

    lumen_quotas.GLOBAL_QUOTA[lumen_chat_state.TRACE_OPTOUT_KEY] = {}
    lumen_quotas.GLOBAL_QUOTA[lumen_chat_state.TRACE_CLEAN_AFTER_KEY] = {}
    lumen_chat_state.chat_state[chat_id] = {"history": [], "trace_optout": 100.0}
    monkeypatch.setattr(lumen_chat_state, "_save_quota_snapshot_now", _saved)
    try:
        assert lumen_chat_state._collection_enabled(chat_id) is False
        assert asyncio.run(
            lumen_chat_state._set_collection_enabled(chat_id, True, force=True)
        ) is True
        assert lumen_chat_state._collection_enabled(chat_id) is True
        assert lumen_chat_state._trace_clean_after(chat_id) is not None
        assert lumen_chat_state.chat_state[chat_id]["trace_clean_after"] > 0
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)
        lumen_chat_state._dirty_chat_ids.discard(chat_id)



def test_greeting_before_fresh_question_does_not_suppress_search():
    from lumen import message_core as mc

    for text in (
        "привет, какая сегодня погода в Москве?",
        "hello, who is the president now?",
        "спасибо, какой сейчас курс доллара?",
    ):
        assert mc._wants_web_search(text) is True, text
    assert mc._wants_web_search("привет, как дела?", previous="длинный прошлый вопрос") is False
    assert mc._wants_web_search("добрый день", previous="длинный прошлый вопрос") is False



def test_passive_group_history_uses_sender_chat_author():
    from lumen import message_core as mc

    chat_id = 910006
    message = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, type=bot.ChatType.SUPERGROUP),
        from_user=SimpleNamespace(id=1087968824, username="GroupAnonymousBot", first_name="GroupAnonymousBot"),
        sender_chat=SimpleNamespace(id=-1001234567890, username=None, title="Admin Chat"),
        text="привет", caption=None, date=None,
        photo=None, video=None, animation=None, video_note=None,
        voice=None, audio=None, document=None, sticker=None,
    )
    state = {}
    try:
        asyncio.run(mc._record_passive_group_context(message, state, "привет"))
        entry = state["history"][0]
        assert entry["sender_id"] == -1001234567890
        assert "Admin Chat" in entry["sender"]
        assert "GroupAnonymousBot" not in entry["sender"]
    finally:
        lumen_chat_state._dirty_chat_ids.discard(chat_id)



def test_gemini_finish_reason_enum_becomes_length():
    from google.genai import types
    from lumen import route_execution as lumen_routes

    resp = types.GenerateContentResponse(candidates=[
        types.Candidate(
            finish_reason=types.FinishReason.MAX_TOKENS,
            content=types.Content(parts=[types.Part.from_text(text="обрезанный ответ")]),
        )
    ])
    out = {}
    asyncio.run(lumen_routes._extract_gemini_answer_text(
        resp, model_id="gemini-3.8-flash", call_contents=[], gconfig=None, out=out,
    ))
    assert out["finish_reason"] == "length"



def test_telegram_api_call_malformed_ok_is_node_failure(monkeypatch):
    from lumen import transport_calls as lumen_transport_calls

    class _Resp:
        status = 200
        async def json(self, content_type=None):
            return {}

    class _PostCtx:
        async def __aenter__(self):
            return _Resp()
        async def __aexit__(self, *args):
            return False

    class _Session:
        def post(self, *args, **kwargs):
            return _PostCtx()

    async def fake_get_session():
        return _Session()

    failures = []
    async def fake_failure(context):
        failures.append(context)

    monkeypatch.setattr(lumen_transport_calls, "_get_telegram_session", fake_get_session)
    monkeypatch.setattr(lumen_transport_calls, "_handle_proxy_failure", fake_failure)

    try:
        asyncio.run(lumen_transport_calls.telegram_api_call("getMe", {}))
    except RuntimeError:
        pass
    assert failures, "a body without a boolean ok must count as a broken relay answer"


def test_frozen_legacy_pending_chat_stays_indexed_after_get_state():
    import json
    from unittest.mock import patch

    index = {"ids": [991003], "legacy_pending": [991003]}

    def fake_read(key, path):
        if key == lumen_chat_state.CHAT_INDEX_KEY:
            return json.dumps(index)
        return None

    patches = [
        patch.dict(lumen_chat_state.chat_state, {}, clear=True),
        patch.object(lumen_chat_state, "_dirty_chat_ids", set()),
        patch.object(lumen_chat_state, "_unindexed_chat_ids", set()),
        patch.object(lumen_chat_state, "_legacy_migration_pending_ids", set()),
        patch.object(lumen_chat_state, "_index_extra_ids", set()),
        patch.object(lumen_chat_state, "_chat_snapshot_unloaded", set()),
        patch.object(lumen_chat_state, "_chat_snapshot_missing", set()),
        patch.object(lumen_chat_state, "_recreated_chat_ids", set()),
        patch.object(lumen_chat_state, "_replacement_generations", {}),
        patch.object(lumen_chat_state, "_replacement_ambiguous_clears", {}),
        patch.object(lumen_chat_state, "_replacement_publication_dirty", set()),
        patch.object(lumen_chat_state, "_pending_chat_deletions", set()),
        patch.object(lumen_chat_state, "_deleted_chat_ids", set()),
        patch.object(lumen_chat_state, "_deleting_chat_ids", set()),
        patch.object(lumen_chat_state, "_journal_deletion_ids", set()),
        patch.object(lumen_chat_state, "_state_load_failed", False),
        patch.object(lumen_chat_state, "_index_dirty", False),
        patch.object(lumen_chat_state, "_index_generation", 0),
        patch.object(lumen_chat_state, "_quota_dirty", False),
        patch("lumen.chat_state._storage_read_text", side_effect=fake_read),
    ]
    for ctx in patches[:-1]:
        ctx.start()
    patches[-1].start()
    try:
        lumen_chat_state.load_state_from_disk()
        lumen_chat_state.get_state(991003)
        assert 991003 not in lumen_chat_state._recreated_chat_ids
        assert 991003 in lumen_chat_state._index_ids()
        assert 991003 in lumen_chat_state._index_document()["ids"]
    finally:
        for ctx in reversed(patches):
            ctx.stop()


def test_devtrace_scrubs_punycode_tld_and_decomposed_local_part():
    from lumen import devtrace

    assert devtrace._scrub_pii("user@xn--80asehdb.xn--p1ai") == "<email>"
    assert devtrace._scrub_pii("mail q\u0301@example.com.") == "mail <email>."
    assert devtrace._scrub_pii("rep a@b.com-foo") == "rep <email>-foo"


def test_route_placeholder_plain_fallback_strips_markdown(monkeypatch):
    from lumen import route_execution as lumen_routes

    chat_id = 910007
    calls = []

    class _Placeholder:
        reply_markup = None
        deleted = False

        async def edit_reply_markup(self, **kwargs):
            return self

        async def edit_text(self, text, **kwargs):
            calls.append((text, kwargs.get("parse_mode")))
            if kwargs.get("parse_mode") is not None:
                return None
            return self

    placeholder = _Placeholder()

    class _Status:
        message = placeholder
        reply_markup = None
        has_stop_keyboard = False

        async def finish(self):
            pass

        async def delete(self):
            pass

        def compose_answer(self, ans):
            return "<b>body</b>", "Thought for 1 s\n\n" + ans

    async def fake_ask(*args, **kwargs):
        return "**жирный** текст"

    monkeypatch.setattr(lumen_routes, "ask_munito_text", fake_ask)
    route = [("munito", "deepseek-ai/deepseek-v4.1-flash-1017")]
    try:
        ans, sent = asyncio.run(lumen_routes._run_route(
            chat_id, "q", route, message=None, allow_stream=False, status=_Status(),
        ))
        assert ans == "**жирный** текст" and sent is True
        assert calls[-1][1] is None
        assert "**" not in calls[-1][0]
        assert "жирный" in calls[-1][0]
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)


def test_stream_reveal_html_fallback_is_partial_safe():
    from lumen import streaming as lumen_streaming

    rendered = lumen_streaming._stream_reveal_html("**" + "x" * 100 + "**", 20)
    assert rendered
    assert "**" not in rendered
    assert lumen_streaming._tg_len(rendered) <= 20
    bold = lumen_streaming._stream_reveal_html("prefix **" + "x" * 100 + "**", 20)
    assert "<b>" in bold and "<i></i>" not in bold, bold
    code = lumen_streaming._stream_reveal_html("prefix `" + "x" * 100, 20)
    assert "`" not in code, code
    assert lumen_streaming._tg_len(code) <= 20


def test_edits_dead_does_not_skip_earlier_unconfirmed_chunk(monkeypatch):
    from lumen import streaming as lumen_streaming
    from lumen.app_context import APP
    from tests.bot_test_helpers import _FakeIncomingMessage, _FakeSentMessage

    chat_id = 910008
    sent_remainders = []
    state = {}

    async def fake_safe_reply(message, text, **kwargs):
        sent_remainders.append(text)

    class _FlakyMessage(_FakeSentMessage):
        def __init__(self):
            super().__init__()
            self._state = state

        async def edit_text(self, text, **kwargs):
            if len(text) > 2000:
                n = state.get("finalizations", 0) + 1
                state["finalizations"] = n
                if n == 1:
                    return None
                if n >= 3:
                    return None
            return await super().edit_text(text, **kwargs)

    text = "".join(
        f"МЕТКА{page:02d} " + ("б" * 4200) + "\n"
        for page in range(1, 8)
    )

    async def pieces():
        for i in range(0, len(text), 700):
            yield text[i:i + 700]

    class _Bot:
        async def send_message(self, **kwargs):
            return _FlakyMessage()

    class _Incoming(_FakeIncomingMessage):
        async def reply(self, text, **kwargs):
            msg = _FlakyMessage()
            self.sent.append(msg)
            return msg

    incoming = _Incoming(chat_id)
    old_bot = APP.bot
    APP.bot = _Bot()
    monkeypatch.setattr(lumen_streaming.lumen_rich, "_safe_reply", fake_safe_reply)
    try:
        asyncio.run(lumen_streaming._run_streaming_reply(
            chat_id, "q", incoming, provider="munito", model_id="probe",
            piece_agen=pieces(),
        ))
    finally:
        APP.bot = old_bot
        lumen_chat_state.chat_state.pop(chat_id, None)
    assert state.get("finalizations", 0) >= 5
    assert sent_remainders, "the remainder must be delivered"
    remainder = sent_remainders[0]
    assert "МЕТКА01" in remainder, "the chunk whose finalization failed first must not be skipped"


def test_stream_sanitizes_leading_artifacts_before_freezing_chunks(monkeypatch):
    from lumen import streaming as lumen_streaming
    from lumen.app_context import APP
    from tests.bot_test_helpers import _FakeIncomingMessage, _FakeSentMessage

    chat_id = 910009
    bubbles = []

    class _Msg(_FakeSentMessage):
        def __init__(self, initial=""):
            super().__init__()
            self.initial = initial
            bubbles.append(self)

    class _Bot:
        async def send_message(self, **kwargs):
            return _Msg(kwargs.get("text", ""))

    class _Incoming(_FakeIncomingMessage):
        async def reply(self, text, **kwargs):
            msg = _Msg(text)
            self.sent.append(msg)
            return msg

    answer = "a" * 5000
    text = "\n\n[Lumen to @x, 21:33]\n\n" + answer

    async def pieces():
        yield text

    incoming = _Incoming(chat_id)
    old_bot = APP.bot
    APP.bot = _Bot()
    try:
        result, _placeholder = asyncio.run(lumen_streaming._run_streaming_reply(
            chat_id, "q", incoming, provider="munito", model_id="probe",
            piece_agen=pieces(),
        ))
    finally:
        APP.bot = old_bot
        lumen_chat_state.chat_state.pop(chat_id, None)
    assert result == answer
    shown = "".join(m.edits[-1][0] for m in bubbles if m.edits)
    assert "Lumen to" not in shown and "[" not in shown
    assert shown == answer, (len(shown), shown[:80], shown[-80:])


def test_reset_fails_closed_for_non_owner_during_quota_outage(monkeypatch):
    from lumen import commands as lumen_commands
    from lumen import message_core as lumen_message_core
    from lumen import transport_calls as lumen_transport
    from tests.bot_test_helpers import _FakeIncomingMessage

    chat_id = 910011
    lumen_chat_state.chat_state[chat_id] = {
        "history": [{"role": "user", "content": "keep me"}],
        "lang": "ru",
    }
    message = _FakeIncomingMessage(chat_id)
    message.from_user = SimpleNamespace(id=111)
    message.text = "/reset"

    async def fake_rate_limit(*args, **kwargs):
        return False

    async def fake_privileged(*args, **kwargs):
        return True

    async def fake_tg_call(fn, *args, **kwargs):
        return None

    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", True)
    monkeypatch.setattr(lumen_message_core, "_reject_rate_limited_message", fake_rate_limit)
    monkeypatch.setattr(lumen_chat_state, "_is_privileged_in_chat", fake_privileged)
    monkeypatch.setattr(lumen_transport, "_tg_call", fake_tg_call)
    try:
        asyncio.run(lumen_commands.cmd_reset(message))
        assert lumen_chat_state.chat_state[chat_id]["history"] == [
            {"role": "user", "content": "keep me"}
        ]
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)
        lumen_chat_state._dirty_chat_ids.discard(chat_id)


def test_settings_mutations_fail_closed_for_non_owner_during_quota_outage(monkeypatch):
    from lumen import commands as lumen_commands
    from lumen import limits as lumen_limits
    from lumen import transport_calls as lumen_transport
    from tests.bot_test_helpers import _make_lang_query

    chat_id = 777
    lumen_chat_state.chat_state[chat_id] = {
        "history": [],
        "lang": "ru",
        "memory_enabled": True,
    }

    async def fake_privileged(*args, **kwargs):
        return True

    async def fake_tg_call(fn, *args, **kwargs):
        return await fn(*args, **kwargs)

    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", True)
    monkeypatch.setattr(lumen_chat_state, "_is_privileged_in_chat", fake_privileged)
    monkeypatch.setattr(lumen_limits, "_check_and_register_settings_rate_limit", lambda *a, **k: False)
    monkeypatch.setattr(lumen_transport, "_tg_call", fake_tg_call)
    try:
        asyncio.run(lumen_commands.handle_settings_callback(_make_lang_query("settings:mem:pause")))
        assert lumen_chat_state.chat_state[chat_id]["memory_enabled"] is True
        asyncio.run(lumen_commands.handle_settings_callback(_make_lang_query("settings:lang:en")))
        assert lumen_chat_state.chat_state[chat_id]["lang"] == "ru"
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)
        lumen_chat_state._dirty_chat_ids.discard(chat_id)


def test_media_download_timeout_is_clipped_to_message_budget(monkeypatch):
    from lumen import limits as lumen_limits
    from lumen import media_flow as lumen_media_flow
    from lumen import streaming as lumen_streaming
    from lumen import transport_calls as lumen_transport
    from lumen.app_context import APP

    class _Content:
        async def iter_chunked(self, size):
            yield b"data"

    class _Resp:
        status = 200
        headers = {"Content-Type": "image/jpeg"}
        content = _Content()

        def raise_for_status(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _Session:
        def __init__(self):
            self.timeouts = []

        def get(self, url, timeout=None):
            self.timeouts.append(timeout)
            return _Resp()

    session = _Session()
    fake_bot = SimpleNamespace(
        get_file=lambda file_id: asyncio.sleep(0, result=SimpleNamespace(file_path="p", file_size=4)),
    )

    async def fake_get_session():
        return session

    old_bot = APP.bot
    APP.bot = fake_bot
    monkeypatch.setattr(lumen_transport, "_get_telegram_session", fake_get_session)
    monkeypatch.setattr(lumen_streaming, "_msg_remaining_sec", lambda: 0.7)
    monkeypatch.setattr(lumen_limits, "TELEGRAM_MEDIA_TIMEOUT", 25)
    try:
        data, _mime = asyncio.run(lumen_media_flow._download_telegram_file_bytes("fid"))
    finally:
        APP.bot = old_bot
    assert data == b"data"
    assert session.timeouts and 0 < session.timeouts[0] <= 0.7
