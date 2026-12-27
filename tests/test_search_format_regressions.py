"""Regression tests for search, formatting, devtrace and read-page behavior."""
from __future__ import annotations


def test_devtrace_scrubs_email_with_domain_literal():
    # RFC 5321 allows an address literal as the domain (user@[127.0.0.1]);
    # docs/SECURITY_MODEL.md promises that email addresses are folded into
    # placeholders, but the domain scan stopped at "[" and the local part
    # reached the trace in clear text.
    from lumen import devtrace

    assert devtrace._scrub_pii("mail user@[127.0.0.1] end") == "mail <email> end"
    assert devtrace._scrub_pii("mail user@[IPv6:2001:db8::1] end") == "mail <email> end"


def test_index_document_never_lists_a_recreated_chat_as_legacy_pending(monkeypatch):
    # _parse_index_document treats "legacy_pending is a subset of ids" as an
    # authority boundary and rejects the whole index otherwise; the next start
    # then fails to load every chat. The writer excluded a recreated chat from
    # ids but kept it in legacy_pending.
    import json

    from lumen import chat_state

    monkeypatch.setattr(chat_state, "chat_state", {6: {}})
    monkeypatch.setattr(chat_state, "_legacy_migration_pending_ids", {5})
    monkeypatch.setattr(chat_state, "_recreated_chat_ids", {5})
    monkeypatch.setattr(chat_state, "_index_extra_ids", set())
    monkeypatch.setattr(chat_state, "_pending_chat_deletions", set())
    monkeypatch.setattr(chat_state, "_deleting_chat_ids", set())
    monkeypatch.setattr(chat_state, "_deletion_index_pending_ids", set())

    parsed = chat_state._parse_index_document(json.dumps(chat_state._index_document()))
    assert parsed == ([6], set())


def test_search_dedupe_keeps_distinct_live_rows_from_one_source_url():
    # CoinGecko puts every coin price under its home URL and open-meteo every
    # city under its own: a URL dedupe kept only the first row of each source.
    from lumen import search

    items = [
        {"title": "Цена криптовалюты", "url": "https://www.coingecko.com/",
         "snippet": "bitcoin: 1 USD", "kind": "live"},
        {"title": "Цена криптовалюты", "url": "https://www.coingecko.com/",
         "snippet": "ethereum: 2 USD", "kind": "live"},
        {"title": "Погода: Минск", "url": "https://open-meteo.com/",
         "snippet": "Минск: +1", "kind": "fact"},
        {"title": "Погода: Москва", "url": "https://open-meteo.com/",
         "snippet": "Москва: 0", "kind": "fact"},
    ]
    assert search._dedupe(items) == items
    # Ordinary web rows with one URL are still one result.
    web = [
        {"title": "A", "url": "https://example.com/1", "snippet": "one"},
        {"title": "B", "url": "https://example.com/1", "snippet": "two"},
    ]
    assert len(search._dedupe(web)) == 1


def test_read_page_still_drops_a_script_after_a_bare_angle_bracket():
    # The bare "<" branch copied text through the next ">", which could be a
    # later real tag's: "<script>" was then consumed as prose and its body
    # reached the model as page text.
    from lumen import read_page

    text = read_page.extract_text("price < 100 <script>alert(1)</script> tail", 500)
    assert "alert(1)" not in text
    assert "price < 100" in text and "tail" in text


def test_read_page_bare_angle_bracket_scan_stays_linear():
    # Every bare "<" restarted the search for the next ">", so a hostile page of
    # brackets held the shared event loop for seconds (quadratic growth).
    import time

    from lumen import read_page

    raw = "<" * 300000 + ">"
    started = time.monotonic()
    read_page.extract_text(raw, 6000)
    assert time.monotonic() - started < 2.0


def test_error_status_regex_is_linear_and_reads_the_http_version_form():
    import time

    from lumen.errors import _STATUS_RE, _error_status

    started = time.monotonic()
    assert _STATUS_RE.search("status" + " " * 50000 + "!") is None
    assert time.monotonic() - started < 0.5
    # Overlapping quantifiers made this quadratic (1.2 s at 16k spaces).
    assert _error_status(Exception(), "HTTP/1.1 503 Service Unavailable") == 503


def test_md_to_html_closes_a_fence_glued_to_the_last_code_line():
    # The trailing "```" is not a closing fence for the block regex (it needs its
    # own line), so the answer used to lose the code block and show raw backticks.
    from lumen.formatting import _md_to_html

    out = _md_to_html("```python\nprint(1)```")
    assert "<pre>" in out
    assert "print(1)" in out


def test_strip_markdown_restores_nested_code_placeholders():
    # Inline code wrapped an already-extracted fence; restoring in insertion
    # order left the inner NUL placeholder in the plain fallback text.
    from lumen.formatting import _strip_markdown

    quote = chr(96)
    source = quote + "a " + quote * 3 + "\n" + quote * 3 + " b" + quote
    out = _strip_markdown(source)
    assert "\x00" not in out


def test_md_to_html_converts_a_table_with_a_single_hyphen_separator():
    # _normalize_bullet_markers rewrote "- | -" to "• | -" before the table
    # detector ran, so the plain path showed raw pipes while the rich path
    # rendered a table.
    from lumen.formatting import _md_to_html

    out = _md_to_html("Имя | Цена\n- | -\nЧай | 100")
    assert "• <b>Имя:</b> Чай; <b>Цена:</b> 100" in out


def test_md_to_html_does_not_double_wrap_a_bold_table_header():
    from lumen.formatting import _md_to_html

    assert _md_to_html("**A** | **B**\n--- | ---\n1 | 2") == "• <b>A:</b> 1; <b>B:</b> 2"


def test_cities_are_taken_in_the_order_the_person_named_them():
    # The table row decided the order, and the weather layer geocodes only the
    # first two: "Moscow, Minsk and Brest" silently dropped Moscow.
    from lumen.search import _cities_in

    assert _cities_in("погода в Москве, Минске и Бресте") == ["Москва", "Минск"]
    assert _cities_in("погода в Минске и Москве") == ["Минск", "Москва"]


def test_comparison_objects_keep_single_letter_languages():
    # The two-letter word filter dropped "C", "C#", "C++" and "R": an explicit
    # comparison of programming languages produced no per-object queries.
    from lumen.search import comparison_objects

    assert comparison_objects("C# vs Java which is better") == ["C#", "Java"]
    assert comparison_objects("R vs Python which is better") == ["R", "Python"]


def test_crypto_layer_ignores_adjective_forms_of_ether():
    # "essential oil" is not the coin: the Ethereum price was
    # injected into the prompt of an unrelated question.
    from lumen.search import _crypto_ids

    assert _crypto_ids("эфирное масло") == []
    assert _crypto_ids("эфирный запах") == []
    assert _crypto_ids("в эфире") == []
    assert _crypto_ids("цена эфира") == ["ethereum"]


def test_search_marker_with_an_invisible_tail_is_still_a_request():
    # A zero-width character after the marker made it look like ordinary text:
    # the bot sent an empty bubble and stored an empty line instead of searching.
    from lumen.search import search_marker_requested, strip_search_marker

    assert search_marker_requested("[[SEARCH]]\u200b") is True
    assert strip_search_marker("[[SEARCH]]\u200b") == ""


def test_chat_snapshot_with_a_lone_surrogate_still_saves(tmp_path):
    # A provider can send half of a UTF-16 pair. Strict UTF-8 then rejected every
    # flush of the chat forever (and the export), although the restore path
    # already drops such characters.
    import json

    from lumen.state_storage import StorageConfig, _serialize_chat_state, _storage_write_text

    snapshot = _serialize_chat_state({"history": [{"role": "assistant", "content": "a\ud800b"}]})
    assert "\ud800" not in json.dumps(snapshot, ensure_ascii=False)
    cfg = StorageConfig(False, "", "", tmp_path)
    _storage_write_text(
        cfg, "lumen:chat:2", tmp_path / "2.json", '{"x": "a\ud800b"}',
    )
    assert "\ud800" not in (tmp_path / "2.json").read_text(encoding="utf-8")


def test_upstash_set_without_an_ok_result_is_a_failed_write(monkeypatch):
    # A 200 gateway answer with "result": null used to count as a stored value,
    # clear the dirty flag and never retry the write.
    import pytest

    from lumen import state_storage

    monkeypatch.setattr(state_storage, "_upstash_request", lambda *args, **kwargs: {"result": None})
    with pytest.raises(RuntimeError):
        state_storage._upstash_set("https://upstash.example", "token", "lumen:chat:1", "{}")
    monkeypatch.setattr(state_storage, "_upstash_request", lambda *args, **kwargs: {"result": "OK"})
    state_storage._upstash_set("https://upstash.example", "token", "lumen:chat:1", "{}")


def test_wikidata_entity_rate_limit_stops_the_layer():
    # docs/ROUTING_AND_SEARCH.md: on 429 the layer gives up at once. The search
    # endpoint did, the entity endpoint kept asking for every candidate.
    import asyncio
    import json
    import time

    from lumen import search

    class _Session:
        entity_calls = 0

        def get(self, url, params=None, headers=None, timeout=None):
            session = self
            action = (params or {}).get("action")

            class _Resp:
                status = 200

                async def text(self):
                    if action == "wbsearchentities":
                        return json.dumps({"search": [{"id": "Q1"}, {"id": "Q2"}]})
                    return "{}"

                def raise_for_status(self):
                    if self.status >= 400:
                        raise RuntimeError(f"http {self.status}")

            class _Ctx:
                async def __aenter__(self):
                    if action != "wbsearchentities":
                        session.entity_calls += 1
                        _Resp.status = 429
                    return _Resp()

                async def __aexit__(self, *args):
                    return False

            return _Ctx()

    search.reset_reference_cache_for_tests()
    session = _Session()

    async def scenario():
        return await search._wikidata_leader_snippets(
            session, "кто возглавляет выдуманный орган", 3, time.monotonic() + 6,
        )

    assert asyncio.run(scenario()) == []
    assert session.entity_calls == 1


def test_first_frame_of_a_continuation_bubble_is_never_empty():
    # A tail starting with a bare markup run closes to "", Telegram rejects an empty
    # message and the failed send stopped the rest of the answer on screen.
    from lumen.streaming import _first_paint_frame

    assert _first_paint_frame("*" * 36)[1] == "…"
    assert _first_paint_frame("")[1] == "…"
    assert _first_paint_frame("Hello") == ("Hello", "Hello")
    # A markup-only head is skipped, not replaced by a placeholder.
    assert "Hello" in _first_paint_frame("*" * 36 + "Hello")[1]


def test_null_result_envelope_is_a_node_failure_not_a_success(monkeypatch):
    # aiogram's Response accepts "result": null, so _tg_call returned None and the
    # sender treated a possibly delivered message as definitely failed and re-sent it.
    import asyncio

    import pytest
    from aiogram import Bot
    from aiogram.methods import DeleteWebhook

    from lumen import transport_calls
    from lumen.telegram_transport import IPv4AiohttpSession

    session = IPv4AiohttpSession(proxy_secret="", proxy_base_urls=())
    bot_obj = Bot(token="123456:ABCDEF")
    with pytest.raises(Exception):
        session.check_response(bot_obj, DeleteWebhook(), 200, '{"ok": true, "result": null}')

    class _Resp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self, content_type=None):
            return {"ok": True, "result": None}

    class _Sess:
        def post(self, *args, **kwargs):
            return _Resp()

    async def fake_session():
        return _Sess()

    breaker = transport_calls._tg_proxy_breaker
    saved = (breaker.down_until, breaker.down_logged_at,
             breaker.consecutive_failures, breaker.garbage_event_count)
    breaker.consecutive_failures = 0
    monkeypatch.setattr(transport_calls, "_get_telegram_session", fake_session)
    try:
        with pytest.raises(RuntimeError):
            asyncio.run(transport_calls.telegram_api_call("sendMessage", {"chat_id": 1}))
    finally:
        (breaker.down_until, breaker.down_logged_at,
         breaker.consecutive_failures, breaker.garbage_event_count) = saved


def test_env_file_with_a_bom_loads_its_first_variable(tmp_path, monkeypatch):
    # Windows editors write UTF-8 with a BOM; the BOM stayed in the first key and
    # that variable was silently not loaded.
    import os

    from lumen import config

    env_file = tmp_path / ".env"
    env_file.write_bytes(b"\xef\xbb\xbfBOT_TOKEN=123:abc\nSECOND=two\n")
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("SECOND", raising=False)
    config._load_env_file(env_file)
    assert os.environ.get("BOT_TOKEN") == "123:abc"
    assert os.environ.get("SECOND") == "two"


def test_media_mime_normalization_yields_types_gemini_accepts(monkeypatch):
    # The support check compares the whole string: OS aliases (audio/x-wav) and
    # MIME parameters ("; codecs=opus", "; charset=utf-8") were rejected.
    import mimetypes

    from lumen import media

    monkeypatch.setattr(mimetypes, "guess_type", lambda path: ("audio/x-wav", None))
    assert media._is_gemini_supported_mime(
        media._sanitize_mime_type("voice.wav", "application/octet-stream"))
    for raw in ("audio/ogg; codecs=opus", "text/plain; charset=utf-8", "image/jpg"):
        assert media._is_gemini_supported_mime(media._sanitize_mime_type(None, raw)), raw


def test_a_command_caption_poisons_the_rest_of_its_album():
    # aiogram's Command filter reads text OR caption, so "/draw ..." on one album
    # item was served by the command while the other items buffered into a second,
    # captionless album turn with its own model answer and quota slot.
    import asyncio
    from types import SimpleNamespace

    import bot
    from lumen import message_core

    mgid = "album-command-round7"
    bot._mg_buffers[mgid] = [SimpleNamespace()]

    async def handler(event, data):
        return "handled"

    msg = SimpleNamespace(
        media_group_id=mgid, caption="/draw a cat", text=None,
        chat=SimpleNamespace(id=1, type="private"),
        from_user=SimpleNamespace(id=2), message_id=3,
    )
    try:
        assert asyncio.run(bot._trace_inbound_message(handler, msg, {})) == "handled"
        assert message_core._take_poisoned_media_group(mgid) is True
    finally:
        bot._mg_buffers.pop(mgid, None)
        message_core._take_poisoned_media_group(mgid)


def test_media_download_slot_wait_is_bounded_by_the_message_budget():
    # Waiting for one of the two shared download slots was unbounded while the
    # chat lock was held; docs/ENVIRONMENT.md promises every stage is clipped to
    # the remaining message budget.
    import asyncio
    import time

    import bot

    async def scenario():
        sem = bot._media_semaphore()
        held = 0
        for _ in range(int(bot.MEDIA_GLOBAL_CONCURRENCY)):
            await sem.acquire()
            held += 1
        try:
            started = time.monotonic()
            try:
                async with bot._media_download_slot(0.2):
                    raise AssertionError("a slot was taken although all were held")
            except TimeoutError:
                pass
            return time.monotonic() - started
        finally:
            for _ in range(held):
                sem.release()

    assert asyncio.run(scenario()) < 2.0
