"""Regression tests for the 16.12.2026 (D) adversarial audit wave.

Each test pins one confirmed defect found by the six read-only reviewers and
fixed in the same wave; the test fails against the pre-fix code.
"""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lumen import chat_state as lumen_chat_state
from lumen import commands as lumen_commands
from lumen import formatting as lumen_formatting
from lumen import images as lumen_images
from lumen import media_flow as lumen_media_flow
from lumen import message_parse as lumen_message_parse
from lumen import quotas as lumen_quotas
from lumen import search as lumen_search
from lumen import search_terms as lumen_search_terms
from lumen import state_storage as lumen_state_storage
from lumen import streaming as lumen_streaming
from lumen import transport_calls as lumen_transport_calls
from lumen.app_context import APP
from tests.bot_test_helpers import _FakeIncomingMessage, _FakeSentMessage

REPO = Path(__file__).resolve().parent.parent


# --- search terms: clitic-aware scripts keep substring matching ---

def test_search_terms_match_arabic_and_bengali_clitics():
    # The wave-b whole-word fix dropped real triggers of the Arabic-script
    # languages and Bengali: the article/preposition and the ezafe are written
    # inside the word («بالطقس», «هوای»), and the possessive attaches to the
    # Bengali noun («আবহাওয়ার») (audit 16.12.2026).
    assert lumen_search_terms.matches("weather", "\u0647\u0648\u0627\u06cc \u0641\u0631\u062f\u0627 \u0686\u0637\u0648\u0631\u0647")
    assert lumen_search_terms.matches("weather", "\u0628\u0627\u0644\u0637\u0642\u0633 \u0627\u0644\u064a\u0648\u0645")
    assert lumen_search_terms.matches("weather", "\u0986\u099c\u0995\u09c7\u09b0 \u0986\u09ac\u09b9\u09be\u0993\u09af\u09bc\u09be\u09b0 \u0996\u09ac\u09b0")
    # The reason the wave-b fix exists stays: a Cyrillic stem inside an
    # unrelated word is still not a trigger.
    assert lumen_search_terms.matches("weather", "\u0441\u043d\u0435\u0433\u0438\u0440\u0438") is False
    assert lumen_search_terms.matches("sky", "\u043b\u0443\u043d\u0430\u0442\u0438\u043a") is False


# --- media: animated and video stickers ---

def test_lottie_sticker_is_not_downloaded_or_attached(monkeypatch):
    # A Lottie .tgs is gzip animation data: attaching it ended the whole turn
    # with an "unsupported attachment" reply and zero model calls
    # (audit 16.12.2026).
    class Sticker:
        def __init__(self, file_id, *, is_video, is_animated):
            self.file_id = file_id
            self.is_video = is_video
            self.is_animated = is_animated

    downloads = []

    async def fake_download(file_id, **kwargs):
        downloads.append(file_id)
        return b"gzip-bytes", "application/x-tgsticker"

    monkeypatch.setattr(lumen_media_flow, "_download_telegram_file_bytes", fake_download)
    sticker = Sticker("tgs-fid", is_video=False, is_animated=True)
    assert asyncio.run(lumen_media_flow._download_message_attachment(sticker)) is None
    assert downloads == [], "a Lottie sticker is dropped before the download"
    assert asyncio.run(
        lumen_media_flow._fetch_media("tgs-fid", "application/x-tgsticker")) is None

    async def fake_video_download(file_id, **kwargs):
        return b"webm-bytes", "video/webm"

    monkeypatch.setattr(lumen_media_flow, "_download_telegram_file_bytes", fake_video_download)
    video_sticker = Sticker("webm-fid", is_video=True, is_animated=False)
    fetched = asyncio.run(lumen_media_flow._download_message_attachment(video_sticker))
    assert fetched is not None and fetched[1] == "video/webm", "a video sticker stays analyzable"


# --- search: the third comparison object ---

def test_third_comparison_object_gets_its_official_query(monkeypatch):
    # official_search_targets already caps a comparison at three objects, but
    # fetch_web_snippets sliced the list to two: the third product never got
    # its site-scoped query (audit 16.12.2026).
    text = "\u0441\u0440\u0430\u0432\u043d\u0438 iPhone 15 \u0438 Galaxy S24 \u0438 Pixel 8"
    assert len(lumen_search.official_search_targets(text)) == 3

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    async def fake_source(*args, **kwargs):
        return []

    official_queries = []

    async def fake_official(session, query, domains, deadline, limit):
        official_queries.append(query)
        return []

    monkeypatch.setenv("WEB_SEARCH_FACT_APIS", "0")
    monkeypatch.delenv("SEARCH_API_PROVIDER", raising=False)
    monkeypatch.setattr(lumen_search, "_search_session", lambda: _Session())
    for name in (
        "_ddg_source", "_bing_web_snippets", "_google_news_snippets", "_bing_news_snippets",
        "_wikipedia_snippets", "_wikidata_leader_snippets", "_youtube_snippets",
        "_steam_snippets", "_stackexchange_snippets", "_crypto_snippets", "_fx_snippets",
        "_weather_snippets",
    ):
        monkeypatch.setattr(lumen_search, name, fake_source)
    monkeypatch.setattr(lumen_search, "_official_snippets", fake_official)
    lumen_search.reset_search_counters_for_tests()
    try:
        asyncio.run(lumen_search.fetch_web_snippets(text))
    finally:
        lumen_search.reset_search_counters_for_tests()
    assert len(official_queries) == 3, official_queries


# --- message parsing ---

def test_image_variants_keep_an_unrelated_of():
    # "a bird of prey" lost its "of": the quantity strip removed the first
    # " of " anywhere in the prompt, not the one after the quantity phrase
    # (audit 16.12.2026).
    assert lumen_message_parse._split_image_variants("draw a bird of prey, 2 images") == (
        2, "draw a bird of prey")
    assert lumen_message_parse._split_image_variants(
        "draw the Lord of the Rings, 3 images") == (3, "draw the Lord of the Rings")
    assert lumen_message_parse._split_image_variants("draw 2 pictures of a cat") == (
        2, "draw a cat")


def test_wake_word_ignores_possessive_and_hyphenated_compounds():
    # "lumen's answer was wrong" woke the bot and answered "s answer was wrong";
    # "lumen-bot is broken" answered "bot is broken" (audit 16.12.2026).
    assert lumen_message_parse.strip_group_wake_word("lumen's answer was wrong") == (
        False, "lumen's answer was wrong")
    assert lumen_message_parse.strip_group_wake_word("lumen-bot is broken") == (
        False, "lumen-bot is broken")
    assert lumen_message_parse.strip_group_wake_word("Lumen, \u043e\u0442\u0432\u0435\u0442\u044c") == (
        True, "\u043e\u0442\u0432\u0435\u0442\u044c")


# --- rich tables: the forced LaTeX pass must keep handles ---

def test_rich_table_keeps_a_handle_in_a_latex_table():
    # force_scripts returned before the mention mask: in a table with any LaTeX
    # cell, "@The_6JluH4ik" in another cell became a subscript handle
    # (audit 16.12.2026).
    html = lumen_formatting._md_to_rich_html(
        "| Formula | Contact |\n|---|---|\n| \\pi r^2 | @The_6JluH4ik |")
    assert "@The_6JluH4ik" in html
    assert "\u2086" not in html


# --- drawing: the implicit edit chain must follow the newest frame ---

def test_implicit_edit_moves_the_file_anchor_to_the_new_frame(monkeypatch):
    # last_drawn_file_id was written only for generations: a second implicit
    # edit re-edited the frame from BEFORE the first edit (audit 16.12.2026).
    from aiogram.types import PhotoSize

    chat_id = 999457
    uid = 777057

    async def ok_edit(session, prompt, reference, second_reference=None, **kwargs):
        return b"\x89PNG fake bytes"

    sent_photo = SimpleNamespace(
        message_id=5353,
        photo=[PhotoSize(file_id="frame-2", file_unique_id="f2",
                         width=1024, height=1024, file_size=1)],
    )
    fake_bot = SimpleNamespace(
        send_photo=lambda **k: None, edit_message_reply_markup=lambda **k: None,
    )

    async def fake_tg_call(func, *args, **kwargs):
        return sent_photo

    monkeypatch.setattr(lumen_images, "image_provider_names", lambda: ("cloudflare",))
    monkeypatch.setattr(lumen_images, "_cloudflare_edit_to_image", ok_edit)
    monkeypatch.setattr(lumen_transport_calls, "_tg_call", fake_tg_call)
    monkeypatch.setattr(APP, "bot", fake_bot)
    lumen_chat_state.chat_state[chat_id] = {
        "last_drawn_message_id": 4242, "last_drawn_at": time.time(),
        "last_drawn_user": uid, "last_draw_prompt": "cat",
        "last_drawn_file_id": "frame-1", "last_drawn_file_mime": "image/jpeg",
    }
    incoming = _FakeIncomingMessage(chat_id)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(id=uid)
    try:
        sent = asyncio.run(lumen_commands.inline_draw(
            incoming, "\u043f\u043e\u043c\u0435\u043d\u044f\u0439 \u043d\u0435\u0431\u043e",
            reference=(b"ref", "image/jpeg")))
        assert sent is True
        state = lumen_chat_state.chat_state[chat_id]
        assert state["last_drawn_file_id"] == "frame-2"
        assert state["last_drawn_file_mime"] == "image/jpeg"
        # The generation-only fields stay untouched by an edit.
        assert state["last_draw_prompt"] == "cat"
        assert state["last_drawn_message_id"] == 4242
        assert "draw_versions" not in state
    finally:
        lumen_quotas.GLOBAL_QUOTA.get("user_daily", {}).pop(str(uid), None)
        lumen_chat_state.chat_state.pop(chat_id, None)


# --- chat state: a chat without a remote key stays writable ---

def _state_cleanup(*chat_ids):
    for chat_id in chat_ids:
        lumen_chat_state.chat_state.pop(chat_id, None)
        lumen_chat_state._chat_snapshot_unloaded.discard(chat_id)
        lumen_chat_state._chat_snapshot_missing.discard(chat_id)
        lumen_chat_state._index_extra_ids.discard(chat_id)
        lumen_chat_state._dirty_chat_ids.discard(chat_id)
        lumen_chat_state._recreated_chat_ids.discard(chat_id)
        lumen_chat_state._replacement_generations.pop(chat_id, None)
        lumen_chat_state._replacement_ambiguous_clears.pop(chat_id, None)
        lumen_chat_state._replacement_publication_dirty.discard(chat_id)
        lumen_chat_state._unindexed_chat_ids.discard(chat_id)
    lumen_chat_state._state_load_failed = False
    lumen_chat_state._replacement_journal_load_failed = False


def test_chat_without_a_remote_snapshot_is_writable_after_load():
    # An indexed id whose key is absent was frozen AND behind the replacement
    # barrier: every write was refused for the lifetime of the process, so all
    # new history died on restart (audit 16.12.2026).
    cid = 990777

    def fake_read(key, path):
        if key == lumen_chat_state.CHAT_INDEX_KEY:
            return json.dumps([cid])
        return None

    writes = []
    try:
        with patch("lumen.chat_state._storage_read_text", side_effect=fake_read):
            lumen_chat_state.load_state_from_disk()
        assert cid in lumen_chat_state._chat_snapshot_missing
        assert cid not in lumen_chat_state._chat_snapshot_unloaded, \
            "a key that is absent has no remote copy to protect"
        state = lumen_chat_state.get_state(cid)
        assert cid in lumen_chat_state._recreated_chat_ids, "the barrier still applies"
        with patch("lumen.chat_state._storage_write_text",
                   side_effect=lambda *a, **k: writes.append(a)):
            saved = asyncio.run(lumen_chat_state._save_chat_to_storage_limited(cid, state))
        assert saved is True
        chat_writes = [args for args in writes if args and args[0] == lumen_chat_state._chat_storage_key(cid)]
        assert len(chat_writes) == 1
    finally:
        _state_cleanup(cid)


def test_snapshot_with_explicit_null_media_is_valid():
    # _normalize_legacy_history accepts "media": null (the log shape) and the
    # writer stores it verbatim, but the strict validator rejected it: the chat
    # quarantined on the next start (audit 16.12.2026).
    cid = 990779
    normalized = lumen_chat_state._normalize_legacy_history(
        [{"role": "user", "content": "x", "media": None}])
    snapshot = lumen_state_storage._serialize_chat_state({"history": normalized})
    assert lumen_state_storage._validate_chat_snapshot(snapshot) is True
    try:
        lumen_chat_state._restore_single_chat(cid, snapshot)
        assert lumen_chat_state.chat_state[cid]["history"][0]["content"] == "x"
    finally:
        _state_cleanup(cid)


def test_frozen_chat_is_skipped_by_the_periodic_flush(monkeypatch):
    # A frozen chat was re-serialized on the event loop on every flush and its
    # refused save marked the whole cycle failed: the real-outage warning never
    # fired (audit 16.12.2026).
    cid = 990778
    lumen_chat_state.chat_state[cid] = {"history": [{"role": "user", "content": "x"}]}
    lumen_chat_state._chat_snapshot_unloaded.add(cid)
    lumen_chat_state._dirty_chat_ids.add(cid)
    monkeypatch.setattr(lumen_chat_state, "_pending_chat_deletions", set())
    monkeypatch.setattr(lumen_chat_state, "_deleting_chat_ids", set())
    monkeypatch.setattr(lumen_chat_state, "_index_dirty", False)
    monkeypatch.setattr(lumen_chat_state, "_quota_dirty", False)
    monkeypatch.setattr(lumen_chat_state, "_state_load_failed", False)
    serialized = []
    monkeypatch.setattr(
        lumen_state_storage, "_serialize_chat_state",
        lambda *a, **k: serialized.append(1) or {},
    )
    failures = []
    monkeypatch.setattr(
        lumen_chat_state, "_note_flush_failure", lambda reason: failures.append(reason))

    async def fake_migration(saved_ids):
        return None

    monkeypatch.setattr(lumen_chat_state, "_persist_migration_progress", fake_migration)
    monkeypatch.setattr(lumen_chat_state, "_publish_recreated_chats", lambda ids: True)
    try:
        asyncio.run(lumen_chat_state._flush_dirty_state_once())
        assert serialized == [], "a frozen snapshot must not even be built"
        assert failures == [], "a protected skip is not a storage failure"
        assert cid in lumen_chat_state._dirty_chat_ids, "the chat stays queued"
    finally:
        _state_cleanup(cid)


# --- transport: ok:true without a result is a node failure ---

def _save_breaker_state():
    breaker = lumen_transport_calls._tg_proxy_breaker
    return (breaker.consecutive_failures, breaker.down_until, breaker.down_logged_at)


def _restore_breaker_state(saved):
    breaker = lumen_transport_calls._tg_proxy_breaker
    breaker.consecutive_failures, breaker.down_until, breaker.down_logged_at = saved


def test_telegram_api_call_treats_ok_without_result_as_a_node_failure(monkeypatch):
    # {"ok": true} with no result raised KeyError AFTER note_success(): the
    # broken relay node was never rotated and callers got an undocumented
    # exception (audit 16.12.2026).
    body = {"ok": True}

    class _Resp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self, content_type=None):
            return body

    class _Sess:
        def post(self, *args, **kwargs):
            return _Resp()

    async def fake_session():
        return _Sess()

    monkeypatch.setattr(lumen_transport_calls, "_get_telegram_session", fake_session)
    saved = _save_breaker_state()
    try:
        with pytest.raises(RuntimeError) as exc_info:
            asyncio.run(lumen_transport_calls.telegram_api_call("sendMessage", {"chat_id": 1}))
        assert lumen_transport_calls._tg_proxy_breaker.consecutive_failures == saved[0] + 1
    finally:
        _restore_breaker_state(saved)
    assert "sendMessage" in str(exc_info.value)
    assert "result" not in str(exc_info.value).lower() or "malformed" in str(exc_info.value)


# --- streaming: finalization takes the shared edit slot ---

class _RecordingMessage(_FakeSentMessage):
    def __init__(self, log):
        super().__init__()
        self._log = log

    async def edit_text(self, text, **kwargs):
        self._log.append(("edit", text))
        return await super().edit_text(text, **kwargs)


class _FinalizationFailsAfterFirstMessage(_FakeSentMessage):
    """Edits of a whole chunk (the finalization) fail after the first one, while
    small paint frames keep succeeding — the scenario where the first bubble is
    complete on screen and the next ones are only previews."""

    def __init__(self, state):
        super().__init__()
        self._state = state

    async def edit_text(self, text, **kwargs):
        if len(text) > 2000:
            self._state["finalizations"] = self._state.get("finalizations", 0) + 1
            if self._state["finalizations"] > 1:
                raise RuntimeError("relay is down")
        return await super().edit_text(text, **kwargs)


def _two_chunk_stream(monkeypatch, chat_id, message_factory):
    text = ("\u041c\u0415\u0422\u041a\u041001 " + "\u0431" * 4000 + "\n"
            + "\u041c\u0415\u0422\u041a\u041002 " + "\u0432" * 4000)

    async def pieces():
        for i in range(0, len(text), 700):
            yield text[i:i + 700]

    class _Bot:
        async def send_message(self, **kwargs):
            return message_factory()

    class _Incoming(_FakeIncomingMessage):
        async def reply(self, text, **kwargs):
            msg = message_factory()
            self.sent.append(msg)
            return msg

    incoming = _Incoming(chat_id)
    old_bot = APP.bot
    APP.bot = _Bot()
    try:
        asyncio.run(lumen_streaming._run_streaming_reply(
            chat_id, "q", incoming, provider="munito", model_id="probe",
            piece_agen=pieces(),
        ))
    finally:
        APP.bot = old_bot
        lumen_chat_state.chat_state.pop(chat_id, None)
    return incoming


def test_finalizer_edit_takes_the_shared_edit_slot(monkeypatch):
    # The finalizer edits bypassed the per-chat edit gate the code and
    # ARCHITECTURE document: a status tick could race the final edit into a 429
    # (audit 16.12.2026).
    chat_id = 987720
    log = []
    real_take = lumen_streaming._pace_take_edit_slot

    def spy_take(gate_chat_id, *, force=False):
        log.append(("slot", force))
        return real_take(gate_chat_id, force=force)

    monkeypatch.setattr(lumen_streaming, "_pace_take_edit_slot", spy_take)
    _two_chunk_stream(monkeypatch, chat_id, lambda: _RecordingMessage(log))
    edits = [index for index, event in enumerate(log) if event[0] == "edit"]
    assert edits, "the finalization must edit the bubble"
    last_edit = edits[-1]
    assert last_edit > 0 and log[last_edit - 1] == ("slot", True), log


def test_edits_dead_sends_only_the_remainder(monkeypatch):
    # With dead edits the whole answer was re-sent next to the already complete
    # bubbles: the user saw the response twice (audit 16.12.2026). The fallback
    # must start at the first chunk whose finalization was not confirmed.
    chat_id = 987721
    sent_remainders = []
    state = {}

    async def fake_safe_reply(message, text, **kwargs):
        sent_remainders.append(text)

    text = "".join(
        f"\u041c\u0415\u0422\u041a\u0410{page:02d} " + ("\u0431" * 4200) + "\n"
        for page in range(1, 6)
    )

    async def pieces():
        for i in range(0, len(text), 700):
            yield text[i:i + 700]

    class _Bot:
        async def send_message(self, **kwargs):
            return _FinalizationFailsAfterFirstMessage(state)

    class _Incoming(_FakeIncomingMessage):
        async def reply(self, text, **kwargs):
            msg = _FinalizationFailsAfterFirstMessage(state)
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
    assert state.get("finalizations", 0) > 1, "the failure path must be reached"
    assert sent_remainders, "the remainder must still be delivered"
    remainder = sent_remainders[0]
    assert "\u041c\u0415\u0422\u041a\u041001" not in remainder, "the complete head was re-sent"
    assert "\u041c\u0415\u0422\u041a\u041005" in remainder


# --- eval harness: an empty tests pathspec must not switch the sandbox ---

def test_harness_prepare_refuses_a_task_without_tests(tmp_path, monkeypatch):
    # "git checkout <fix> --" with no pathspec checks the fix commit out: the
    # sandbox silently contained the fix and every probe measured zero targets
    # (audit 16.12.2026).
    monkeypatch.syspath_prepend(str(REPO / "eval"))
    import harness_eval

    task = harness_eval.Task(id="probe-x", fix="HEAD", tests=[], subject="probe",
                             base="HEAD~1")
    sandbox = tmp_path / "sandbox"
    with pytest.raises(ValueError):
        harness_eval.prepare(task, sandbox, None)
    assert not sandbox.exists()
