"""Environment parsing, failure branches and chunked decoding of page reading."""

import asyncio
import logging

import pytest

from lumen import config as lumen_config
from lumen import read_page as rp
from lumen import transport_calls as transport_calls


@pytest.fixture(autouse=True)
def _clean_read_page_state():
    rp.reset_read_page_counters_for_tests()
    rp.reset_relay_state_for_tests()
    yield
    rp.reset_read_page_counters_for_tests()
    rp.reset_relay_state_for_tests()


def test_read_page_limit_parsers_fall_back_on_invalid_environment(monkeypatch):
    monkeypatch.setenv("READ_PAGE_USER_DAILY_LIMIT", "bad")
    monkeypatch.setenv("READ_PAGE_MAX_CHARS", "bad")
    monkeypatch.setenv("READ_PAGE_DAILY_LIMIT", "bad")
    monkeypatch.setenv("READ_PAGE_TIMEOUT_SEC", "bad")
    assert rp.read_page_user_limit() == 20
    assert rp.read_page_max_chars() == 6000
    assert rp.read_page_daily_limit() == 100
    assert rp.read_page_timeout_sec() == 10.0


def test_read_page_returns_none_before_network_when_unavailable(monkeypatch):
    network_calls = []

    async def must_not_connect():
        network_calls.append("session")
        raise AssertionError("read_page reached the network")

    def must_not_reserve():
        network_calls.append("slot")
        return None

    monkeypatch.setattr(transport_calls, "_get_http_session", must_not_connect)
    monkeypatch.setattr(rp, "_take_read_page_slot", must_not_reserve)
    assert rp.page_url_allowed_for_turn("", user_text="x", snippets=[], pages=[]) is False
    assert rp.read_page_tool_result("https://example.com", None) == "[read_page returned no readable text for this URL]"

    monkeypatch.setenv("READ_PAGE_ENABLED", "0")
    assert asyncio.run(rp.read_page("https://example.com/a")) is None
    monkeypatch.setenv("READ_PAGE_ENABLED", "1")
    assert asyncio.run(rp.read_page("http://example.com/a")) is None

    monkeypatch.setattr(transport_calls, "TELEGRAM_API_BASE_URL", "https://api.telegram.org")
    assert asyncio.run(rp.read_page("https://example.com/a")) is None

    monkeypatch.setattr(transport_calls, "TELEGRAM_API_BASE_URL", "https://proxy.example/fetch/api.telegram.org")
    monkeypatch.setattr(lumen_config, "LUMEN_PROXY_SECRET", "")
    assert asyncio.run(rp.read_page("https://example.com/a")) is None

    monkeypatch.setattr(lumen_config, "LUMEN_PROXY_SECRET", "x" * 32)
    rp._note_relay_stale(status=404, origin="https://proxy.example")
    assert asyncio.run(rp.read_page("https://example.com/a")) is None
    assert network_calls == []


class _ChunkedContent:
    def __init__(self, chunks):
        self._chunks = chunks

    def iter_chunked(self, size):
        async def _gen():
            for chunk in self._chunks:
                yield chunk
        return _gen()


class _Resp:
    def __init__(self, status=200, headers=None, chunks=None, charset="utf-8"):
        self.status = status
        self.headers = headers or {"Content-Type": f"text/html; charset={charset}"}
        self.charset = charset
        if chunks is not None:
            self.content = _ChunkedContent(chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def text(self, errors="replace"):
        return "fallback text"


def _fake_read(monkeypatch, response):
    monkeypatch.setattr(transport_calls, "TELEGRAM_API_BASE_URL", "https://proxy.example/fetch/api.telegram.org")
    monkeypatch.setattr(lumen_config, "LUMEN_PROXY_SECRET", "x" * 32)

    class _Session:
        def get(self, *args, **kwargs):
            return response

    async def fake_session():
        return _Session()

    monkeypatch.setattr(transport_calls, "_get_http_session", fake_session)


def test_read_page_non_200_and_unsupported_content_type(monkeypatch, caplog):
    _fake_read(monkeypatch, _Resp(status=500, chunks=[b"error"]))
    with caplog.at_level(logging.INFO, logger="bot"):
        assert asyncio.run(rp.read_page("https://example.com/a")) is None
    assert "relay status 500" in caplog.text

    caplog.clear()
    _fake_read(monkeypatch, _Resp(headers={"Content-Type": "application/pdf"}, chunks=[b"%PDF"]))
    with caplog.at_level(logging.INFO, logger="bot"):
        assert asyncio.run(rp.read_page("https://example.com/a")) is None
    assert "unsupported content type" in caplog.text


def test_read_page_chunked_body_decodes_with_charset_and_falls_back(monkeypatch):
    _fake_read(monkeypatch, _Resp(chunks=[b"\xcf\xf0\xe8\xe2\xe5\xf2"], charset="windows-1251"))
    assert asyncio.run(rp.read_page("https://example.com/a")) == "\u041f\u0440\u0438\u0432\u0435\u0442"

    _fake_read(monkeypatch, _Resp(chunks=[b"utf8 text"], charset="not-a-real-codec"))
    assert asyncio.run(rp.read_page("https://example.com/a")) == "utf8 text"


def test_read_page_chunked_body_over_two_megabytes_is_truncated(monkeypatch, caplog):
    big = b"a" * (1024 * 1024)
    _fake_read(monkeypatch, _Resp(chunks=[big, b"b" * (1024 * 1024 + 10)], charset="utf-8"))
    with caplog.at_level(logging.INFO, logger="bot"):
        text = asyncio.run(rp.read_page("https://example.com/a"))
    assert text is not None
    assert text.startswith("aaa")
    assert len(text) <= rp.read_page_max_chars()
    assert "body over 2 MB" in caplog.text


def test_extract_text_keeps_unterminated_tag_and_odd_linear_tags():
    text = rp.extract_text("start <div without close", 100)
    assert text.startswith("start")
    assert "<div without close" in text
    assert rp.extract_text("a < b", 100).startswith("a")


def test_finish_slot_without_pending_and_stale_log_once(monkeypatch, caplog):
    rp._roll_day()
    rp._finish_read_page_slot((rp._READ_DAY, "nobody"), success=True)
    assert rp._USER_READ_PENDING == {}

    rp._RELAY_STALE_AT = 0.0
    with caplog.at_level(logging.WARNING, logger="bot"):
        rp._note_relay_stale(status=404, origin="https://proxy.example")
        rp._note_relay_stale(status=404, origin="https://proxy.example")
    assert caplog.text.count("has no /read route") == 1
