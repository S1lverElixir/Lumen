"""test_audit_2026_12_16_c.py — regression tests for the audit round of 16.12.2026.

Search comparison splitting, page-read provenance, manufacturer aliases, the
search kill switches, the news freshness filter, the self-model suppression,
the status-line scrub, the chat index for a chat with an unreadable snapshot,
the restored history shape, and the streaming header that must fit the limit.
"""
import asyncio
from types import SimpleNamespace

import pytest

from lumen import agent as lumen_agent
from lumen import message_core as lumen_message_core
from lumen import router_config as lumen_router_config
from lumen import chat_state as lumen_chat_state
from lumen import limits as lumen_limits
from lumen import read_page as lumen_read_page
from lumen import search as lumen_search
from lumen import streaming as lumen_streaming
from lumen.app_context import APP
from tests.bot_test_helpers import _FakeIncomingMessage, _FakeSentMessage


# --- search: the English conjunctions of a framed comparison ---

def test_framed_english_comparison_is_split_into_one_query_per_object():
    # "compare" is a documented comparison frame, but the splitter knew only the
    # Russian conjunctions: the English comparison stayed one combined query and
    # the second object was answered from memory (audit 16.12.2026).
    assert lumen_search.comparison_objects("compare iPhone 15 and Galaxy S24") == [
        "iPhone 15", "Galaxy S24"]
    assert lumen_search.comparison_objects("which is better, iPhone 15 or Galaxy S24") == [
        "iPhone 15", "Galaxy S24"]
    assert lumen_search.comparison_objects("compare Apple Watch and Garmin Fenix") == [
        "Apple Watch", "Garmin Fenix"]


def test_a_bare_conjunction_is_still_one_topic():
    assert lumen_search.comparison_objects("research and development") == []
    assert lumen_search.comparison_objects("Sony and Microsoft") == []
    assert lumen_search.comparison_objects("Mortal Kombat vs DC Universe") == []


def test_compare_as_an_ordinary_verb_does_not_split_the_sentence():
    # "compare" is a comparison frame only when it leads the question; in the
    # middle of an ordinary English sentence its "and" must not become two
    # search queries (audit 16.12.2026).
    assert lumen_search.comparison_objects("how do I compare rent and rates") == []
    assert lumen_search.comparison_objects("how to compare prices and quality") == []


def test_english_comparison_targets_one_manufacturer_site_per_object():
    # One combined query with two include_domains returns the manufacturers' home
    # pages instead of the two product pages (official_search_targets docstring).
    targets = lumen_search.official_search_targets("compare iPhone 15 and Galaxy S24")
    assert targets == [("iPhone 15", ["apple.com"]), ("Galaxy S24", ["samsung.com"])]


# --- page reading: a pasted link after a colon ---

def test_pasted_link_after_a_colon_counts_as_mentioned():
    assert lumen_read_page._url_mentioned("https://example.com/a", "вот:https://example.com/a")
    assert lumen_read_page._url_mentioned("https://example.com/a", "link:https://example.com/a")
    assert lumen_read_page.page_url_allowed_for_turn(
        "https://example.com/a", user_text="вот:https://example.com/a", snippets=[], pages=[],
    )


def test_a_link_glued_to_a_word_is_not_a_mention():
    assert not lumen_read_page._url_mentioned("https://example.com/a", "foohttps://example.com/a")
    # A prefix of the address is still not the address (audit 16.11.2026).
    assert not lumen_read_page._url_mentioned("https://example.com/a", "https://example.co")


# --- manufacturer pages: the product name must survive ---

def test_official_search_form_keeps_the_product_name():
    assert lumen_search.official_search_form("iPhone 15 Pro") == ("iPhone 15 Pro", ["apple.com"])
    assert lumen_search.official_search_form("MacBook Air M3")[0] == "MacBook Air M3"
    assert lumen_search.official_search_form("iPad Air 11")[0] == "iPad Air 11"
    assert lumen_search.official_search_form("HP Omen 16")[0] == "HP OMEN 16"
    assert lumen_search.official_search_form("айфон 15")[0] == "iPhone 15"
    assert lumen_search.official_search_form("Samsung Galaxy S24")[0] == "Samsung Galaxy S24"


def test_official_search_form_still_canonicalizes_a_brand():
    form, domains = lumen_search.official_search_form("хатор хайперпанк 3х")
    assert "HATOR Hyperpunk 3X" in form
    assert "hator.com" in domains


# --- the search kill switches ---

@pytest.mark.parametrize("value", ["1", "true", "yes", "on"])
def test_search_switches_stay_on_for_every_truthy_value(monkeypatch, value):
    monkeypatch.setenv("WEB_SEARCH_ENABLED", value)
    monkeypatch.setenv("WEB_SEARCH_FACT_APIS", value)
    assert lumen_search.web_search_is_enabled() is True
    assert lumen_search.fact_apis_enabled() is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off"])
def test_search_switches_go_off_for_every_falsy_value(monkeypatch, value):
    monkeypatch.setenv("WEB_SEARCH_ENABLED", value)
    monkeypatch.setenv("WEB_SEARCH_FACT_APIS", value)
    assert lumen_search.web_search_is_enabled() is False
    assert lumen_search.fact_apis_enabled() is False


# --- the news freshness filter ---

def test_news_filter_follows_the_news_intent_of_the_term_table():
    # "сегодня" is a news trigger in the term table: the intent fired and the
    # news feeds were queried without a date filter, so a 90-day-old article
    # could back the answer (audit 16.12.2026).
    assert lumen_search.google_news_query("сегодня в мире").endswith(" when:1d")
    assert lumen_search.google_news_query("новости технологий").endswith(" when:7d")


def test_a_question_without_a_news_intent_keeps_its_query():
    assert lumen_search.google_news_query("что с ДЦ Яндекса") == "что с ДЦ Яндекса"


# --- chat state: a restored history entry is kept as it was ---

def test_restored_history_entry_without_media_keeps_its_whitespace():
    # The common v2 entry has no media key; copying it on every restore stripped
    # the whitespace of every stored message (audit 16.12.2026).
    entry = {"role": "user", "content": "  padded  ", "ts": 1.0}
    out = lumen_chat_state._normalize_legacy_history([entry])
    assert out == [entry]
    assert out[0]["content"] == "  padded  "


def test_a_legacy_entry_with_a_broken_media_list_is_still_repaired():
    out = lumen_chat_state._normalize_legacy_history([
        {"role": "user", "content": "text", "media": "not-a-list"},
    ])
    assert out[0]["content"] == "text"
    assert "media" not in out[0]


# --- routing: a question about the bot's own model is not a web question ---

def test_questions_about_the_bots_own_model_are_suppressed():
    # The possessive list had no instrumental form, so "что нового в твоей модели"
    # started a web search and the answer could name another provider
    # (audit 16.12.2026).
    assert lumen_router_config._SELF_MODEL_RE.search("что нового в твоей модели")
    assert lumen_router_config._SELF_MODEL_RE.search("что нового в вашей модели")
    assert lumen_message_core._wants_web_search("что нового в твоей модели") is False
    assert lumen_message_core._wants_web_search("что нового в вашей модели") is False


def test_a_question_about_some_other_model_is_still_a_web_question():
    assert lumen_message_core._wants_web_search("что нового в модели GPT-5") is True


# --- agent preamble: a bare version must not survive the name scrub ---

def test_status_preamble_does_not_keep_a_bare_version():
    # The status line is visible to every member of a group: a leftover "V4.1"
    # after the removed model name is a fragment of a provider name (audit 16.12.2026).
    assert lumen_agent._strip_identity_names("Searching with DeepSeek V4.1") == "Searching with"
    assert lumen_agent._strip_identity_names("Powered by GLM 5.3") == "Powered"
    assert lumen_agent._strip_identity_names("Searching with Qwen 3.8") == "Searching with"


def test_status_preamble_keeps_the_text_around_a_model_name():
    assert lumen_agent._strip_identity_names("Looking for data now") == "Looking for data now"
    assert "for data" in lumen_agent._strip_identity_names("Searching with Gemini for data")


# --- diagnostics: the storage probe must authenticate ---

class _AdminRequest:
    """The /diag handler reads the admin key from the header."""

    def __init__(self, headers=None):
        self.headers = headers or {}


def _admin_request():
    return _AdminRequest({"Authorization": "Bearer test-admin-key"})


def test_diag_sends_the_upstash_token_to_the_configured_storage_host(monkeypatch):
    # The Upstash REST API answers 401 without the bearer token: an anonymous
    # probe showed the storage backend red while it was healthy (audit 16.12.2026).
    from lumen import admin as lumen_admin
    from lumen import config as lumen_config
    from lumen import transport_calls as lumen_transport_calls

    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", "test-admin-key")
    monkeypatch.setattr(lumen_config, "USE_UPSTASH", True)
    monkeypatch.setattr(lumen_config, "UPSTASH_REDIS_REST_URL", "https://example.upstash.io")
    monkeypatch.setattr(lumen_config, "UPSTASH_REDIS_REST_TOKEN", "upstash-token")
    monkeypatch.setattr(lumen_admin, "_diag_budget_sec", lambda: 1.0)
    captured = {}

    async def fake_session():
        return object()

    async def fake_probe(session, url, timeout_sec=6.0, redact="", headers=None):
        captured[url] = headers
        return {"ok": True}

    monkeypatch.setattr(lumen_transport_calls, "_get_http_session", fake_session)
    monkeypatch.setattr(lumen_admin, "probe_url", fake_probe)
    asyncio.run(lumen_admin.network_diagnostics(_admin_request()))
    assert captured["https://example.upstash.io"] == {"Authorization": "Bearer upstash-token"}


# --- chat state: a chat with an unreadable snapshot stays in the index ---

def test_chat_with_unreadable_snapshot_stays_in_the_index():
    # The snapshot read failed at startup: the remote copy stays authoritative
    # (the writes are frozen) and must stay discoverable. The replacement barrier
    # would hide the chat from the index and is never released for a frozen
    # chat, so the history was lost after the next restart (audit 16.12.2026).
    chat_id = 987654321
    lumen_chat_state.chat_state.pop(chat_id, None)
    lumen_chat_state._chat_snapshot_unloaded.add(chat_id)
    try:
        lumen_chat_state.get_state(chat_id)
        # The fix is what puts the chat back into the index: the test does not
        # seed the index itself.
        assert chat_id in lumen_chat_state._index_ids()
        assert chat_id not in lumen_chat_state._recreated_chat_ids
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)
        lumen_chat_state._chat_snapshot_unloaded.discard(chat_id)
        lumen_chat_state._index_extra_ids.discard(chat_id)
        lumen_chat_state._dirty_chat_ids.discard(chat_id)
        lumen_chat_state._recreated_chat_ids.discard(chat_id)


def test_a_frozen_chat_never_enters_the_replacement_barrier():
    # The barrier hides the chat from the index until a NEW snapshot is durable,
    # and a frozen chat never gets one — the barrier would never be released.
    chat_id = 987654322
    lumen_chat_state.chat_state.pop(chat_id, None)
    lumen_chat_state._chat_snapshot_unloaded.add(chat_id)
    lumen_chat_state._index_extra_ids.add(chat_id)
    try:
        lumen_chat_state.get_state(chat_id)
        assert chat_id not in lumen_chat_state._recreated_chat_ids
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)
        lumen_chat_state._chat_snapshot_unloaded.discard(chat_id)
        lumen_chat_state._index_extra_ids.discard(chat_id)
        lumen_chat_state._dirty_chat_ids.discard(chat_id)
        lumen_chat_state._recreated_chat_ids.discard(chat_id)


def test_a_frozen_chat_queued_for_deletion_also_keeps_the_barrier_off():
    chat_id = 987654323
    lumen_chat_state.chat_state.pop(chat_id, None)
    lumen_chat_state._chat_snapshot_unloaded.add(chat_id)
    lumen_chat_state._index_extra_ids.add(chat_id)
    lumen_chat_state._pending_chat_deletions.add(chat_id)
    try:
        lumen_chat_state.get_state(chat_id)
        assert chat_id not in lumen_chat_state._recreated_chat_ids
        assert chat_id in lumen_chat_state._index_ids()
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)
        lumen_chat_state._chat_snapshot_unloaded.discard(chat_id)
        lumen_chat_state._index_extra_ids.discard(chat_id)
        lumen_chat_state._dirty_chat_ids.discard(chat_id)
        lumen_chat_state._recreated_chat_ids.discard(chat_id)
        lumen_chat_state._pending_chat_deletions.discard(chat_id)
        lumen_chat_state._deleted_chat_ids.discard(chat_id)


def test_a_chat_without_a_remote_key_still_gets_the_barrier():
    # The key is gone, not unreadable: there is no history to keep, so the chat
    # must not stay in the index as a zombie (audit 16.12.2026).
    chat_id = 987654324
    lumen_chat_state.chat_state.pop(chat_id, None)
    lumen_chat_state._chat_snapshot_unloaded.add(chat_id)
    lumen_chat_state._chat_snapshot_missing.add(chat_id)
    try:
        lumen_chat_state.get_state(chat_id)
        assert chat_id in lumen_chat_state._recreated_chat_ids
        assert chat_id not in lumen_chat_state._index_ids()
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)
        lumen_chat_state._chat_snapshot_unloaded.discard(chat_id)
        lumen_chat_state._chat_snapshot_missing.discard(chat_id)
        lumen_chat_state._index_extra_ids.discard(chat_id)
        lumen_chat_state._dirty_chat_ids.discard(chat_id)
        lumen_chat_state._recreated_chat_ids.discard(chat_id)


# --- streaming: the header must fit into the first bubble ---

class _RecordingBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, **kwargs):
        message = _FakeSentMessage()
        self.sent.append((kwargs, message))
        return message


class _Placeholder:
    def __init__(self, chat):
        self.chat = chat
        self.message_id = 1
        self.edits = []

    async def edit_text(self, text, **kwargs):
        self.edits.append(text)
        return self

    async def edit_reply_markup(self, **kwargs):
        return self


class _HeaderStatus:
    def __init__(self, placeholder):
        self.message = placeholder
        self.reply_markup = None
        self.has_stop_keyboard = False

    def paint_header_md(self):
        return "*✻ Thought for 5 s*"

    def note_extra_thought(self, sec):
        pass

    async def finish(self):
        pass

    async def stop(self):
        pass

    async def clear_reply_markup(self):
        pass


def test_first_bubble_leaves_room_for_the_status_header(monkeypatch):
    # The collapsed "Thought for N s" header is prepended to the first bubble at
    # finalization. Without a reserve the payload exceeded Telegram's 4096 limit,
    # the edit was rejected with 400, and the tail of the first chunk was lost
    # (audit 16.12.2026).
    chat_id = 999701
    monkeypatch.setattr(lumen_limits, "RICH_MESSAGES_ENABLED", False)
    fake_bot = _RecordingBot()
    monkeypatch.setattr(APP, "bot", fake_bot)

    incoming = _FakeIncomingMessage(chat_id)
    incoming.from_user = SimpleNamespace(id=77)
    placeholder = _Placeholder(incoming.chat)
    status = _HeaderStatus(placeholder)

    body = " ".join(f"item{i}" for i in range(1800))

    async def pieces():
        for start in range(0, len(body), 900):
            yield body[start:start + 900]

    try:
        asyncio.run(lumen_streaming._run_streaming_reply(
            chat_id, "Напиши длинный текст", incoming,
            provider="munito", model_id="probe-header-fit",
            piece_agen=pieces(), reuse_placeholder=placeholder, status=status,
        ))
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)

    payloads = list(placeholder.edits)
    for _kwargs, message in fake_bot.sent:
        payloads.extend(text for text, _mode in message.edits)
    assert payloads, "the stream did not edit any bubble"
    too_long = [len(text) for text in payloads if len(text) > lumen_limits.TG_MAX_LEN]
    assert not too_long, f"edit payload over the Telegram limit: {too_long}"
