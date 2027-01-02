"""Regression tests for the 2026-12-29 bug-hunt round."""
from __future__ import annotations

from types import SimpleNamespace

import bot
from lumen import message_core


def test_non_command_slash_caption_does_not_poison_album():
    mgid = "album-round9-slash-path"
    msg = SimpleNamespace(
        media_group_id=mgid, caption="/etc/hosts is wrong, help please", text=None,
    )
    try:
        bot._poison_command_album(msg)
        assert message_core._take_poisoned_media_group(mgid) is False
    finally:
        message_core._take_poisoned_media_group(mgid)

    draw_mgid = "album-round9-draw-command"
    draw = SimpleNamespace(media_group_id=draw_mgid, caption="/draw a cat", text=None)
    try:
        bot._poison_command_album(draw)
        assert message_core._take_poisoned_media_group(draw_mgid) is True
    finally:
        message_core._take_poisoned_media_group(draw_mgid)


def test_agent_turn_kill_switch_also_disables_gemini_planner(monkeypatch):
    import asyncio

    from lumen import agent as lumen_agent
    from lumen import agent_gemini
    from lumen import message_core as lumen_message_core

    calls = {"gemini": 0, "fetch": 0}

    async def fake_gemini(**kwargs):
        calls["gemini"] += 1
        turn = lumen_agent.AgentTurnResult()
        turn.snippets = [{"title": "x", "url": "https://example.org/a", "snippet": "s"}]
        turn.by_url = {"https://example.org/a": turn.snippets[0]}
        return turn

    async def fake_fetch(*args, **kwargs):
        calls["fetch"] += 1
        return []

    monkeypatch.setenv("AGENT_TURN_ENABLED", "0")
    monkeypatch.setenv("GEMINI_AGENT_TURN_ENABLED", "1")
    monkeypatch.setattr(lumen_message_core, "web_search_is_enabled", lambda: True)
    monkeypatch.setattr(lumen_message_core, "search_daily_budget_left", lambda: True)
    monkeypatch.setattr(lumen_message_core, "fetch_web_snippets", fake_fetch)
    monkeypatch.setattr(agent_gemini, "run_search_turn", fake_gemini)

    snippets, queries, used, stats = asyncio.run(lumen_message_core._gather_web_evidence(
        chat_id=1, user_prompt="x", clean_prompt="x", previous="",
        route=[("gemini", "gemini-3.8-flash")], effort="medium",
        status=None, deadline=None, history_meta=None,
        allow_fallback_fetch=True, zone2=False,
    ))
    assert calls["gemini"] == 0
    assert calls["fetch"] == 1
    assert used is False and snippets == []


def test_freshness_terms_do_not_match_inside_ordinary_words():
    from lumen import router_config

    for text in (
        "какая реакция на стресс",
        "что такое химическая реакция",
        "как выглядит фракция сложения чисел",
        "кто такой визажист",
        "как устроен телевизор",
        "насколько отзывчивый интерфейс",
    ):
        assert router_config._looks_like_freshness_query(text) is False, text
    for text in ("какие акции купить", "нужна виза в Турцию", "отзывы о товаре", "тарифы связи"):
        assert router_config._looks_like_freshness_query(text) is True, text


def test_minecraft_seed_regex_does_not_match_sitting_verbs():
    from lumen import router_config
    from lumen import search as lumen_search

    for text in ("как сидеть на стуле?", "сколько сидеть в очереди", "где посидеть с друзьями"):
        assert router_config._looks_like_freshness_query(text) is False, text
        assert lumen_search.detect_intents(text)["minecraft"] is False, text
    for text in ("какой сид выбрать в майнкрафте", "лучший сид майнкрафт"):
        assert router_config._looks_like_freshness_query(text) is True, text
        assert lumen_search.detect_intents(text)["minecraft"] is True, text


def test_stable_definitions_stay_on_the_normal_route():
    from lumen import router_config

    for text in ("what is iphone", "what is minecraft", "что такое игра", "что такое майнкрафт"):
        assert router_config._looks_like_freshness_query(text) is False, text
    assert router_config._looks_like_freshness_query("what is the best iphone") is True


def test_bare_now_reply_does_not_trigger_search():
    from lumen import message_core

    for text in ("щас", "сейчас", "сейчас!", "щас 😢"):
        assert message_core._wants_web_search(text) is False, text
    assert message_core._wants_web_search("что щас в кубе") is True


def test_time_only_lumen_label_is_stripped():
    from lumen import formatting

    assert formatting._strip_provider_artifacts("[Lumen, 21:33]\n\nОтвет") == "Ответ"
    assert formatting._strip_provider_artifacts("[Lumen to @bob, 21:33]\n\nОтвет") == "Ответ"
    assert formatting._strip_provider_artifacts("[Lumen]\n\nОтвет") == "[Lumen]\n\nОтвет"
    # Private history uses "[Lumen] text" on one line; a reply that copies it must not show the label.
    assert formatting._strip_provider_artifacts("[Lumen] На 50 тысячах выбор сужается") == "На 50 тысячах выбор сужается"


def test_citation_filter_preserves_url_labels_and_bracketed_links():
    from lumen import formatting

    url = "https://www.reuters.com/world/americas/story-2026-12-28/"
    text = f"Source: [{url}]({url}) and more text."
    assert formatting.filter_links_to_evidence(text, [url]) == text
    bracketed = f"See [{url}] here."
    assert formatting.filter_links_to_evidence(bracketed, [url]) == bracketed
    assert formatting.extract_urls(bracketed) == [url]
    assert formatting.extract_urls("see [https://example.com/a_(b)] ok") == ["https://example.com/a_(b)"]


def test_citation_filter_leaves_urls_in_code_regions_untouched():
    from lumen import formatting

    allowed = ["https://www.reuters.com/story"]
    unclosed_fence = 'See:\n```python\nurl = "https://cdn.example.com/lib.js"\nprint(url)'
    assert formatting.filter_links_to_evidence(unclosed_fence, allowed) == unclosed_fence
    raw_code = "Code: <code>https://cdn.example.com/a</code> done"
    assert formatting.filter_links_to_evidence(raw_code, allowed) == raw_code
    raw_pre = "Code: <pre>https://cdn.example.com/a</pre> done"
    assert formatting.filter_links_to_evidence(raw_pre, allowed) == raw_pre
    assert formatting.filter_links_to_evidence("Use https://cdn.example.com/x", allowed) == "Use "


def test_shaders_and_resource_packs_query_modrinth_without_mod_word():
    from lumen import search as lumen_search

    for text in ("как установить шейдеры", "как установить ресурспак"):
        intents = lumen_search.detect_intents(text)
        assert intents["minecraft"] is True and intents["mods"] is True, text
    assert lumen_search._mod_search_query("как установить шейдеры") == "shaders"
    assert lumen_search._mod_search_query("какой ресурспак для майнкрафта") == "resource pack"


def test_edits_keep_business_connection_id(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from lumen import commands as lumen_commands
    from lumen import limits as lumen_limits
    from lumen import message_core as lumen_message_core
    from lumen import sending as lumen_rich
    from lumen import transport_calls as transport
    from lumen import chat_state as lumen_chat_state
    from lumen.app_context import APP

    rich_kwargs = {}

    async def fake_tg(method, *args, **kwargs):
        if args:
            await method(*args, **kwargs)
        rich_kwargs.update(kwargs)
        return None

    async def fake_edit_text(**kwargs):
        return SimpleNamespace()

    monkeypatch.setattr(lumen_limits, "RICH_MESSAGES_ENABLED", True)
    monkeypatch.setattr(APP, "bot", SimpleNamespace(edit_message_text=fake_edit_text))
    monkeypatch.setattr(transport, "_tg_call", fake_tg)
    msg = SimpleNamespace(chat=SimpleNamespace(id=42), message_id=7, business_connection_id="biz-1")
    asyncio.run(lumen_rich._try_edit_rich(msg, "<b>x</b>"))
    assert rich_kwargs["business_connection_id"] == "biz-1"

    reset_kwargs = {}

    async def capture_tg(method, *args, **kwargs):
        reset_kwargs.update(kwargs)
        return True

    chat_id = 991399
    state = {
        "history": [{"role": "user", "content": "old"}],
        "last_drawn_message_id": 55,
        "draw_versions": [{"file_id": "f"}],
        "draw_redo": [],
    }
    monkeypatch.setattr(transport, "_tg_call", capture_tg)
    monkeypatch.setattr(lumen_chat_state, "get_state", lambda cid: state)
    monkeypatch.setattr(lumen_chat_state, "_is_privileged_in_chat", AsyncMock(return_value=True))
    monkeypatch.setattr(lumen_chat_state, "_moderation_author_ids", lambda m: [1])
    monkeypatch.setattr(lumen_chat_state, "_is_banned", lambda uid: False)
    monkeypatch.setattr(lumen_chat_state, "mark_state_dirty", lambda cid: None)
    monkeypatch.setattr(lumen_chat_state, "_t", lambda cid, key, **kw: key)
    monkeypatch.setattr(lumen_message_core, "_reject_rate_limited_message", AsyncMock(return_value=False))
    monkeypatch.setattr(APP, "bot", SimpleNamespace(edit_message_reply_markup=AsyncMock()))
    incoming = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, type="private"),
        from_user=SimpleNamespace(id=1), text="/reset", caption=None, message_id=5,
        business_connection_id="biz-reset", reply=AsyncMock(),
    )
    asyncio.run(lumen_commands.cmd_reset(incoming))
    assert reset_kwargs["business_connection_id"] == "biz-reset"


def test_email_scrubber_preserves_neighboring_text():
    from lumen import devtrace

    assert devtrace._scrub_pii('a@b.com "foo@bar.com"@z.com') == "<email> <email>"
    assert devtrace._scrub_pii('prefix a@b.com "foo@bar.com"@z.com suffix') == "prefix <email> <email> suffix"


def test_recreated_chat_does_not_leave_durable_deletion_intent(monkeypatch):
    import json

    from lumen import chat_state as lcs

    monkeypatch.setattr(lcs, "_state_load_failed", False)
    monkeypatch.setattr(lcs, "_note_storage_write", lambda: None)

    for chat_id, during_write in ((991501, False), (991502, True)):
        lcs.chat_state.pop(chat_id, None)
        lcs._journal_deletion_ids.discard(chat_id)
        writes = []

        def fake_read():
            if not during_write:
                lcs.chat_state[chat_id] = {}
            return {}

        def fake_write(key, path, text):
            doc = json.loads(text)
            writes.append(doc)
            if during_write and len(writes) == 1:
                lcs.chat_state[chat_id] = {}

        monkeypatch.setattr(lcs, "_read_replacement_journal_unlocked", fake_read)
        monkeypatch.setattr(lcs, "_storage_write_text", fake_write)
        order = lcs._StateWriteOrder()
        order.generation = 1
        assert lcs._ensure_chat_deletion_intent(chat_id, generation=1, order=order) is False
        assert chat_id not in lcs._journal_deletion_ids
        final_pending = writes[-1]["pending"] if writes else {}
        assert str(chat_id) not in final_pending
        lcs.chat_state.pop(chat_id, None)


def test_video_slot_wait_is_bounded_by_deadline_and_stop(monkeypatch):
    import asyncio
    import time

    import pytest

    from lumen import streaming as lumen_streaming
    from lumen import tiktok as lumen_tiktok
    from lumen import tiktok_flow

    incoming = SimpleNamespace(
        chat=SimpleNamespace(id=991510, type="private"),
        message_id=1, from_user=SimpleNamespace(id=2),
    )
    media = {"play": "https://tikwm.com/sd.mp4", "author": {"nickname": "N"}}
    task = None

    async def scenario():
        nonlocal task
        hold1 = bot._media_download_slot()
        await hold1.__aenter__()
        hold2 = bot._media_download_slot()
        await hold2.__aenter__()
        try:
            token = lumen_streaming._MSG_DEADLINE.set(time.monotonic() + 0.1)
            try:
                task = asyncio.create_task(tiktok_flow._send_tiktok_single_video(
                    None, media, incoming, None, "author", {}))
                await asyncio.sleep(0.35)
                assert task.done()
                with pytest.raises(lumen_tiktok.TikTokUserFacingError):
                    await task
            finally:
                lumen_streaming._MSG_DEADLINE.reset(token)
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except BaseException:
                        pass
            stop = [False]
            monkeypatch.setattr(lumen_streaming, "_stream_stop_requested", lambda chat_id: stop[0])
            task = asyncio.create_task(tiktok_flow._send_tiktok_single_video(
                None, media, incoming, None, "author", {}))
            await asyncio.sleep(0.02)
            stop[0] = True
            await asyncio.sleep(0.4)
            assert task.done()
            with pytest.raises(tiktok_flow._TikTokStopped):
                await task
        finally:
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
            await hold1.__aexit__(None, None, None)
            await hold2.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_stream_stop_and_long_frozen_bubbles_filter_non_evidence_links():
    import asyncio
    import time

    from lumen import chat_state as lumen_chat_state
    from lumen import limits as lumen_limits
    from lumen import streaming as lumen_streaming
    from tests.bot_test_helpers import _FakeIncomingMessage

    provenance = {"allowed_urls": ["https://www.reuters.com/story"]}
    chat_id = 991520
    incoming = _FakeIncomingMessage(chat_id)

    async def stop_pieces():
        yield "hello [F](https://fake.example/page) world"
        lumen_streaming._request_stream_stop(chat_id)
        yield "tail must not appear"

    try:
        answer, _placeholder = asyncio.run(lumen_streaming._run_streaming_reply(
            chat_id, "hi", incoming, provider="munito", model_id="probe-filter-stop",
            piece_agen=stop_pieces(), deadline=time.monotonic() + 30,
            provenance=provenance,
        ))
        assert "https://fake.example" not in (answer or "")
        shown = "\n".join(text or "" for text, _ in incoming.sent[0].edits)
        assert "https://fake.example" not in shown

        chat_id2 = 991521
        incoming2 = _FakeIncomingMessage(chat_id2)
        long_piece = "[F](https://fake.example/page) " + ("a" * (lumen_limits.TG_MAX_LEN + 200))

        async def long_pieces():
            yield long_piece
            yield " tail"

        answer2, _placeholder2 = asyncio.run(lumen_streaming._run_streaming_reply(
            chat_id2, "hi", incoming2, provider="munito", model_id="probe-filter-long",
            piece_agen=long_pieces(), deadline=time.monotonic() + 30,
            provenance=provenance,
        ))
        assert "https://fake.example" not in (answer2 or "")
        for sent in incoming2.sent:
            assert "https://fake.example" not in (sent.edits[-1][0] if sent.edits else "")
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)
        lumen_chat_state.chat_state.pop(991521, None)
        lumen_streaming._STREAM_STOPS.pop(chat_id, None)
        lumen_streaming._STREAM_STOPS.pop(991521, None)


def test_plain_markdown_fallback_strips_raw_html_formatting():
    from lumen import formatting

    assert formatting._strip_markdown(
        "Hello <b>bold</b> and <i>italic</i> <code>x=1</code>"
    ) == "Hello bold and italic x=1"
    assert formatting._strip_markdown("```html\n<b>keep</b>\n```") == "<b>keep</b>"


def test_expired_deadline_does_not_charge_description_budget(monkeypatch):
    import asyncio
    import time

    from lumen import commands as lumen_commands
    from lumen import router_config

    monkeypatch.setattr(router_config, "_munito_active", lambda: True)
    monkeypatch.setattr(router_config, "_munito_payload_extras", lambda: {})
    monkeypatch.setattr(lumen_commands, "_desc_calls", 0)
    monkeypatch.setattr(lumen_commands, "_desc_day", "")

    assert asyncio.run(lumen_commands._translate_draw_prompt("кот", time.monotonic() - 1)) == "кот"
    assert lumen_commands._desc_calls == 0
    assert asyncio.run(lumen_commands._draw_llm_description(
        "system", "user", time.monotonic() - 1, timeout_sec=1, temperature=0.4, max_tokens=10,
    )) == ""
    assert lumen_commands._desc_calls == 0


def test_stats_truncation_counts_utf16_units(monkeypatch):
    import asyncio

    from lumen import commands as lumen_commands
    from lumen import config as lumen_config
    from lumen import formatting as lumen_formatting
    from lumen import limits as lumen_limits
    from lumen import transport_calls as lumen_transport
    from lumen.app_context import APP
    from tests.bot_test_helpers import _FakeIncomingMessage

    chat_id = 991550
    incoming = _FakeIncomingMessage(chat_id)
    incoming.from_user = SimpleNamespace(id=777001)
    sent = {}

    async def fake_tg_call(method, *args, **kwargs):
        sent["text"] = args[0] if args else kwargs.get("text", "")
        return SimpleNamespace()

    async def fake_webhook_info():
        return SimpleNamespace(pending_update_count=0, last_error_message="")

    monkeypatch.setattr(lumen_config, "OWNER_ID", 777001)
    monkeypatch.setattr(lumen_transport, "_tg_call", fake_tg_call)
    monkeypatch.setattr(APP, "bot", SimpleNamespace(get_webhook_info=fake_webhook_info))
    monkeypatch.setattr(lumen_commands, "_storage_backend_text", lambda: "😀" * 3000)
    try:
        asyncio.run(lumen_commands.cmd_stats(incoming))
        text = sent["text"]
        assert lumen_formatting._tg_len(text) <= lumen_limits.TG_MAX_LEN
        lt, gt = text.rfind("<"), text.rfind(">")
        assert not (lt > gt)
    finally:
        from lumen import chat_state as lumen_chat_state
        lumen_chat_state.chat_state.pop(chat_id, None)


def test_public_command_addressed_to_another_bot_is_detected():
    from lumen import commands as lumen_commands

    def msg(text):
        return SimpleNamespace(text=text, caption=None)

    assert lumen_commands._is_other_bot_command(msg("/draw@otherbot cat"), "lumen_bot") is True
    assert lumen_commands._is_other_bot_command(msg("/draw@lumen_bot cat"), "lumen_bot") is False
    assert lumen_commands._is_other_bot_command(msg("/stats@otherbot"), "lumen_bot") is True
    assert lumen_commands._is_other_bot_command(msg("/drawing@otherbot"), "lumen_bot") is False


def test_vertical_api_query_drops_generic_ask_words():
    from lumen import search as lumen_search

    assert lumen_search._vertical_query("как приготовить борщ") == "борщ"
    assert lumen_search._vertical_query("где находится Эйфелева башня") == "Эйфелева башня"
    assert lumen_search._vertical_query("рецепт пасты") == "пасты"


def test_bare_url_keeps_non_ascii_paths_and_query_values():
    from lumen import formatting

    for url in (
        "https://ru.wikipedia.org/wiki/Кот",
        "https://example.com/search?q=кот",
        "https://пример.рф/путь",
    ):
        assert formatting._split_bare_url(url) == (url, ""), url
    glued = "https://example.com/path" + chr(0x647) + chr(0x630)
    assert formatting._split_bare_url(glued) == ("https://example.com/path", chr(0x647) + chr(0x630))
    assert formatting._split_bare_url("https://example.com.Далее") == ("https://example.com", ".Далее")
    assert formatting.extract_urls("см. https://ru.wikipedia.org/wiki/Кот дальше") == [
        "https://ru.wikipedia.org/wiki/Кот"
    ]


def test_smoke_suite_prepends_wake_word_when_name_is_not_leading():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "eval" / "smoke_bot_suite.py"
    spec = importlib.util.spec_from_file_location("smoke_bot_suite_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    assert module._with_wake("Что такое Lumen?") == "Люмен, Что такое Lumen?"
    assert module._with_wake("расскажи про люмен") == "Люмен, расскажи про люмен"
    assert module._with_wake("Люмен, привет") == "Люмен, привет"
    assert module._with_wake("@lumen Привет") == "@lumen Привет"


def test_markdown_links_with_titles_and_angle_destinations():
    from lumen import formatting

    text = '[Reuters](<https://reuters.com/story>) and [AP](https://apnews.com/article "AP title")'
    html = formatting._md_to_html(text)
    assert '<a href="https://reuters.com/story">Reuters</a>' in html
    assert '<a href="https://apnews.com/article">AP</a>' in html
    assert "&lt;https://reuters.com" not in html
    rich = formatting._md_to_rich_html(text)
    assert '<a href="https://reuters.com/story">Reuters</a>' in rich
    assert '<a href="https://apnews.com/article">AP</a>' in rich

    plain = formatting._strip_markdown(text, keep_link_urls=True)
    assert "Reuters (https://reuters.com/story)" in plain
    assert "AP (https://apnews.com/article)" in plain
    assert "AP title" not in plain

    filtered = formatting.filter_links_to_evidence(
        text, ["https://reuters.com/story", "https://apnews.com/article"],
    )
    assert "[Reuters](https://reuters.com/story)" in filtered
    assert "[AP](https://apnews.com/article)" in filtered
    assert "AP title" not in filtered


def test_bare_url_keeps_cyrillic_path_punctuation():
    from lumen import formatting

    urls = (
        "https://ru.wikipedia.org/wiki/Санкт-Петербург",
        "https://ru.wikipedia.org/wiki/Великая_Отечественная_война",
        "https://ru.wikipedia.org/wiki/Категория:Кошки",
        "https://ru.wikipedia.org/wiki/Кот_(значения)",
    )
    for url in urls:
        assert formatting._split_bare_url(url) == (url, ""), url
    url = urls[0]
    assert formatting.extract_urls(f"см. {url} дальше") == [url]
    assert formatting.filter_links_to_evidence(f"см. {url}", [url]) == f"см. {url}"


def test_deletion_intent_rollback_restores_replacement_barrier(monkeypatch):
    import json

    from lumen import chat_state as lcs

    monkeypatch.setattr(lcs, "_state_load_failed", False)
    monkeypatch.setattr(lcs, "_note_storage_write", lambda: None)
    chat_id = 991503
    lcs.chat_state.pop(chat_id, None)
    lcs._journal_deletion_ids.discard(chat_id)
    writes = []
    journal = {chat_id: ("replacement", "gen-old")}

    def fake_read():
        return dict(journal)

    def fake_write(key, path, text):
        doc = json.loads(text)
        writes.append(doc)
        journal.clear()
        for raw_id, value in doc["pending"].items():
            journal[int(raw_id)] = (
                ("delete", None) if isinstance(value, dict) else ("replacement", value)
            )
        if len(writes) == 1:
            lcs.chat_state[chat_id] = {}

    monkeypatch.setattr(lcs, "_read_replacement_journal_unlocked", fake_read)
    monkeypatch.setattr(lcs, "_storage_write_text", fake_write)
    order = lcs._StateWriteOrder()
    order.generation = 1
    try:
        assert lcs._ensure_chat_deletion_intent(chat_id, generation=1, order=order) is False
        assert writes[-1]["pending"] == {str(chat_id): "gen-old"}
        assert chat_id not in lcs._journal_deletion_ids
    finally:
        lcs.chat_state.pop(chat_id, None)


def test_stream_frozen_bubble_refilter_retries_and_keeps_filtered_text(monkeypatch):
    import asyncio
    import time

    from lumen import chat_state as lumen_chat_state
    from lumen import limits as lumen_limits
    from lumen import streaming as lumen_streaming
    from tests.bot_test_helpers import _FakeIncomingMessage, _FakeSentMessage

    class _FlakySentMessage(_FakeSentMessage):
        def __init__(self):
            super().__init__()
            self.failed_filtered_edit = False

        async def edit_text(self, text, **kwargs):
            if (
                not self.failed_filtered_edit
                and "https://fake.example" not in text
                and self.edits
            ):
                self.failed_filtered_edit = True
                return None
            return await super().edit_text(text, **kwargs)

    chat_id = 991522
    incoming = _FakeIncomingMessage(chat_id)
    first_message = _FlakySentMessage()

    async def fake_reply(text, **kwargs):
        incoming.sent.append(first_message)
        return first_message

    monkeypatch.setattr(incoming, "reply", fake_reply)
    provenance = {"allowed_urls": ["https://www.reuters.com/story"]}
    long_piece = "[F](https://fake.example/page) " + ("a" * (lumen_limits.TG_MAX_LEN + 200))

    async def long_pieces():
        yield long_piece
        yield " tail"

    try:
        answer, _placeholder = asyncio.run(lumen_streaming._run_streaming_reply(
            chat_id, "hi", incoming, provider="munito", model_id="probe-filter-frozen-retry",
            piece_agen=long_pieces(), deadline=time.monotonic() + 30,
            provenance=provenance,
        ))
        assert "https://fake.example" not in (answer or "")
        assert first_message.failed_filtered_edit is True
        assert first_message.edits
        assert "https://fake.example" not in (first_message.edits[-1][0] or "")
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)
        lumen_streaming._STREAM_STOPS.pop(chat_id, None)
