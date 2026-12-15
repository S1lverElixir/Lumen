"""Direct tests of keyless search layers and their failure fallbacks."""

import asyncio
import json
import logging
import time
from types import SimpleNamespace

import pytest

from lumen import search as search_mod


class _Resp:
    def __init__(self, status=200, body=""):
        self.status = status
        self._body = body if isinstance(body, str) else json.dumps(body)
        self.headers = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def text(self):
        return self._body

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")


class _Session:
    def __init__(self, handler):
        self._handler = handler
        self.requests = []

    def get(self, url, **kwargs):
        self.requests.append(("get", url, kwargs))
        return self._handler("get", url, kwargs)

    def post(self, url, **kwargs):
        self.requests.append(("post", url, kwargs))
        return self._handler("post", url, kwargs)


@pytest.fixture(autouse=True)
def _clean_search_state(monkeypatch):
    monkeypatch.setenv("SEARCH_API_PROVIDER", "")
    for key in ("TAVILY_API_KEY", "BRAVE_API_KEY", "EXA_API_KEY", "YOUTUBE_API_KEY"):
        monkeypatch.setenv(key, "")
    search_mod.reset_search_counters_for_tests()
    yield
    search_mod.reset_search_counters_for_tests()


def test_moon_phase_labels():
    assert search_mod._moon_phase_label("bad") == ""
    assert search_mod._moon_phase_label(0.0) == "новолуние"
    assert search_mod._moon_phase_label(0.25) == "первая четверть"
    assert search_mod._moon_phase_label(0.5) == "полнолуние"
    assert search_mod._moon_phase_label(0.75) == "последняя четверть"
    assert search_mod._moon_phase_label(0.1) == "растущая луна"
    assert search_mod._moon_phase_label(0.6) == "убывающая луна"


def test_crypto_snippets_shapes_and_failures():
    deadline = time.monotonic() + 5

    async def scenario():
        assert await search_mod._crypto_snippets(_Session(lambda *a: _Resp(200, {})), "hello", deadline) == []
        ok_session = _Session(lambda *a: _Resp(200, {
            "bitcoin": {"usd": 12345.5, "usd_24h_change": 1.234, "last_updated_at": 1700000000},
            "ethereum": {"usd": None},
        }))
        out = await search_mod._crypto_snippets(ok_session, "сколько стоит bitcoin", deadline)
        assert len(out) == 1
        assert "12345.5 USD" in out[0]["snippet"]
        assert "+1.23%" in out[0]["snippet"]
        assert out[0]["date"] == "2023-11-14"
        bad_session = _Session(lambda *a: _Resp(500))
        assert await search_mod._crypto_snippets(bad_session, "bitcoin", deadline) == []

    asyncio.run(scenario())


def test_fx_snippets_default_pairs_and_failure():
    deadline = time.monotonic() + 5

    async def scenario():
        session = _Session(lambda *a: _Resp(200, {
            "rates": {"RUB": 90.0, "BYN": 3.2},
            "time_last_update_utc": "Wed, 28 Oct 2026 10:00:00 GMT",
        }))
        out = await search_mod._fx_snippets(session, "курс доллара сегодня", deadline)
        assert len(out) == 1
        assert "1 USD = 90 RUB" in out[0]["snippet"]
        assert "1 RUB =" in out[0]["snippet"]
        assert out[0]["date"] == "2026-10-28"
        no_targets = _Session(lambda *a: _Resp(200, {}))
        assert await search_mod._fx_snippets(no_targets, "погода", deadline) == []
        failed = _Session(lambda *a: _Resp(500))
        assert await search_mod._fx_snippets(failed, "курс доллара", deadline) == []
        empty_rates = _Session(lambda *a: _Resp(200, {"rates": {}}))
        assert await search_mod._fx_snippets(empty_rates, "курс доллара", deadline) == []

    asyncio.run(scenario())


def test_weather_snippets_success_and_empty_paths():
    deadline = time.monotonic() + 5

    def handler(method, url, kwargs):
        if url == search_mod._GEOCODE_URL:
            return _Resp(200, {"results": [{"latitude": 55.7, "longitude": 37.6, "name": "Москва"}]})
        return _Resp(200, {
            "current": {"temperature_2m": 5, "precipitation": 1.5, "wind_speed_10m": 3, "time": "2026-12-14T10:00"},
            "current_units": {"temperature_2m": "°C"},
            "daily": {
                "time": ["2026-12-14"], "sunrise": ["2026-12-14T08:00"], "sunset": ["2026-12-14T16:00"],
                "moonrise": ["2026-12-14T12:00"], "moonset": ["2026-12-14T23:00"],
                "moon_phase": [0.5], "temperature_2m_max": [7], "temperature_2m_min": [-1],
            },
        })

    async def scenario():
        assert await search_mod._weather_snippets(_Session(handler), "привет", deadline) == []
        out = await search_mod._weather_snippets(
            _Session(handler), "погода и фаза луны в Москве", deadline,
        )
        assert len(out) == 1
        assert "5" in out[0]["snippet"] and "луна" in out[0]["snippet"]
        assert out[0]["date"] == "2026-12-14"

        no_results = _Session(lambda m, u, k: _Resp(200, {"results": []}))
        assert await search_mod._weather_snippets(no_results, "погода в Москве", deadline) == []
        empty_current = _Session(lambda m, u, k: _Resp(200, {"results": [{"latitude": 1, "longitude": 2}]}) if u == search_mod._GEOCODE_URL else _Resp(200, {}))
        assert await search_mod._weather_snippets(empty_current, "погода в Москве", deadline) == []
        failing = _Session(lambda m, u, k: _Resp(500))
        assert await search_mod._weather_snippets(failing, "погода в Москве", deadline) == []

    asyncio.run(scenario())


def test_api_provider_snippets_disabled_missing_key_and_success(monkeypatch, caplog):
    deadline = time.monotonic() + 5

    async def scenario():
        with caplog.at_level(logging.INFO, logger="bot"):
            assert await search_mod._api_provider_snippets(_Session(lambda *a: _Resp(200, {})), "q", 3, deadline) == []
        assert "keyed provider off" in caplog.text

        monkeypatch.setenv("SEARCH_API_PROVIDER", "tavily")
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="bot"):
            assert await search_mod._api_provider_snippets(_Session(lambda *a: _Resp(200, {})), "q", 3, deadline) == []
        assert "tavily key missing in env" in caplog.text

        monkeypatch.setenv("TAVILY_API_KEY", "fake-key")
        session = _Session(lambda *a: _Resp(200, {"results": [
            {"title": "T", "url": "https://example.com/a", "content": "Body text", "published_date": "2026-01-01"},
            {"title": "No URL"},
        ]}))
        out = await search_mod._api_provider_snippets(session, "q", 3, deadline, include_domains=["example.com"])
        assert out == [{
            "title": "T", "url": "https://example.com/a", "snippet": "Body text",
            "publisher": "example.com", "date": "2026-01-01", "kind": "web",
        }]
        sent = session.requests[0][2]["json"]
        assert sent["include_domains"] == ["example.com"]

        failing = _Session(lambda *a: _Resp(500))
        assert await search_mod._api_provider_snippets(failing, "q", 3, deadline) == []

    asyncio.run(scenario())


def test_brave_and_exa_provider_shapes(monkeypatch):
    deadline = time.monotonic() + 5

    async def scenario():
        monkeypatch.setenv("SEARCH_API_PROVIDER", "brave")
        monkeypatch.setenv("BRAVE_API_KEY", "fake-brave")
        session = _Session(lambda *a: _Resp(200, {"web": {"results": [
            {"title": "B", "url": "https://example.com/b", "description": "Desc", "page_age": "2026-02-03"},
        ]}}))
        out = await search_mod._api_provider_snippets(session, "q", 2, deadline)
        assert out[0]["publisher"] == "example.com"
        assert session.requests[0][2]["allow_redirects"] is False

        monkeypatch.setenv("SEARCH_API_PROVIDER", "exa")
        monkeypatch.setenv("EXA_API_KEY", "fake-exa")
        session = _Session(lambda *a: _Resp(200, {"results": [
            {"title": "E", "url": "https://docs.example.com/e", "highlights": ["One", "Two"], "publishedDate": "2026-03-04T10:00"},
        ]}))
        out = await search_mod._api_provider_snippets(session, "q", 2, deadline, include_domains=["docs.example.com"])
        assert out[0]["snippet"] == "One Two"
        assert session.requests[0][2]["json"]["includeDomains"] == ["docs.example.com"]

    asyncio.run(scenario())


def test_youtube_steam_stackexchange_and_official_layers(monkeypatch):
    deadline = time.monotonic() + 5

    async def scenario():
        monkeypatch.setenv("YOUTUBE_API_KEY", "fake-key")
        yt = _Session(lambda *a: _Resp(200, {"items": [
            {"id": {"videoId": "vid1"}, "snippet": {"title": "V", "description": "D", "publishedAt": "2026-01-02T00:00:00Z"}},
            {"id": {}},
        ]}))
        out = await search_mod._youtube_snippets(yt, "обзор", deadline, 3)
        assert out[0]["url"] == "https://www.youtube.com/watch?v=vid1"
        assert out[0]["kind"] == "video"
        assert await search_mod._youtube_snippets(_Session(lambda *a: _Resp(500)), "q", deadline, 3) == []

        steam = _Session(lambda *a: _Resp(200, {"items": [
            {"name": "Game", "id": 10, "price": {"final": 1999, "currency": "RUB"}, "platforms": {"windows": True, "linux": True}},
            {"name": "", "id": 11},
        ]}))
        out = await search_mod._steam_snippets(steam, "game", deadline, 2)
        assert out == [{
            "title": "Game", "url": "https://store.steampowered.com/app/10",
            "snippet": "Game; 19.99 RUB; windows, linux", "publisher": "store.steampowered.com",
            "date": "", "kind": "game",
        }]
        assert await search_mod._steam_snippets(_Session(lambda *a: _Resp(500)), "game", deadline, 2) == []

        se = _Session(lambda *a: _Resp(200, {"items": [
            {"title": "Err", "link": "https://stackoverflow.com/q/1", "score": 3, "answer_count": 2, "is_answered": True},
            {"title": "", "link": ""},
        ]}))
        out = await search_mod._stackexchange_snippets(se, "Err", deadline, 2)
        assert out[0]["kind"] == "code"
        assert "score 3" in out[0]["snippet"]
        assert await search_mod._stackexchange_snippets(_Session(lambda *a: _Resp(500)), "Err", deadline, 2) == []

        fallback_calls = []

        async def fake_ddg(session, query, deadline_, limit):
            fallback_calls.append(("ddg", query))
            return []

        async def fake_bing(session, query, timeout_, limit):
            fallback_calls.append(("bing", query))
            return [{"title": "Fallback", "url": "https://stackoverflow.com/q/2", "snippet": "s"}]

        monkeypatch.setattr(search_mod, "_ddg_source", fake_ddg)
        monkeypatch.setattr(search_mod, "_bing_web_snippets", fake_bing)
        fallback = await search_mod._stackexchange_snippets(_Session(lambda *a: _Resp(200, {"items": []})), "Err", deadline, 2)
        assert fallback[0]["kind"] == "code"
        assert [name for name, _ in fallback_calls] == ["ddg", "bing"]

        official_items = [
            {"title": "Official", "url": "https://www.vendor.com/a", "publisher": "vendor.com", "snippet": "x"},
            {"title": "Shop", "url": "https://shop.example/a", "publisher": "shop.example", "snippet": "y"},
        ]

        async def fake_api(session, query, limit, deadline_, include_domains=None):
            return official_items

        monkeypatch.setattr(search_mod, "search_api_provider", lambda: "tavily")
        monkeypatch.setattr(search_mod, "_api_provider_snippets", fake_api)
        out = await search_mod._official_snippets(_Session(lambda *a: _Resp(200, {})), "q", ["vendor.com"], deadline, 2)
        assert [item["title"] for item in out] == ["Official"]
        assert out[0]["kind"] == "official"

    asyncio.run(scenario())


def test_search_session_uses_shared_or_one_off_session(monkeypatch, caplog):
    from lumen import transport_calls
    from lumen.app_context import APP
    from lumen import search as sm

    closed = []

    class OwnSession:
        async def __aenter__(self):
            return "own"

        async def __aexit__(self, *args):
            closed.append(True)
            return False

    monkeypatch.setattr(sm.aiohttp, "ClientSession", lambda: OwnSession())

    async def failing_shared():
        raise RuntimeError("no shared")

    old_bot = APP.bot
    monkeypatch.setattr(APP, "bot", SimpleNamespace())
    monkeypatch.setattr(transport_calls, "_get_http_session", failing_shared)

    async def scenario():
        with caplog.at_level(logging.WARNING, logger="bot"):
            async with sm._search_session() as session:
                assert session == "own"
    try:
        asyncio.run(scenario())
    finally:
        APP.bot = old_bot
    assert closed == [True]
    assert "Shared HTTP session unavailable" in caplog.text

    async def shared_session():
        return "shared"

    monkeypatch.setattr(transport_calls, "_get_http_session", shared_session)
    monkeypatch.setattr(APP, "bot", SimpleNamespace())
    try:
        async def use_shared():
            async with sm._search_session() as session:
                assert session == "shared"
        asyncio.run(use_shared())
    finally:
        APP.bot = old_bot

def test_fetch_ddg_page_post_then_get_fallback(monkeypatch):
    calls = []

    class Session:
        def post(self, *args, **kwargs):
            calls.append("post")
            return _Resp(500)

        def get(self, *args, **kwargs):
            calls.append("get")
            return _Resp(200, "results page")

    monkeypatch.setattr(search_mod, "_is_ddg_blocked", lambda text: "blocked" in text)
    assert asyncio.run(search_mod._fetch_ddg_page(Session(), "q", time.monotonic() + 5)) == "results page"
    assert calls == ["post", "get"]

    class BlockedSession:
        def post(self, *args, **kwargs):
            return _Resp(200, "blocked")

        def get(self, *args, **kwargs):
            return _Resp(200, "blocked")

    assert asyncio.run(search_mod._fetch_ddg_page(BlockedSession(), "q", time.monotonic() + 5)) == ""


def test_wikidata_leader_rate_limit_and_entity_failure(monkeypatch, caplog):
    deadline = time.monotonic() + 5

    async def scenario():
        monkeypatch.setattr(search_mod, "_entity_candidates", lambda query: ["first", "second"])
        limited = _Session(lambda *a: _Resp(429))
        with caplog.at_level(logging.INFO, logger="bot"):
            assert await search_mod._wikidata_leader_snippets(limited, "test query", 3, deadline) == []
        assert len(limited.requests) == 1
        assert caplog.text.count("wikidata rate limited") == 1

        def handler(method, url, kwargs):
            if "wbsearchentities" in str(kwargs.get("params") or ""):
                return _Resp(200, {"search": [{"id": "Q1"}]})
            return _Resp(500)

        failed_entity = _Session(handler)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="bot"):
            assert await search_mod._wikidata_leader_snippets(failed_entity, "test query two", 3, deadline) == []
        assert len(failed_entity.requests) >= 2
        assert "wikidata entity failed" in caplog.text

    asyncio.run(scenario())


def test_fetch_web_snippets_reports_exhausted_daily_budget(monkeypatch, caplog):
    monkeypatch.setattr(search_mod, "search_daily_budget_left", lambda: False)
    monkeypatch.setattr(search_mod, "_budget_warning_logged", False)
    with caplog.at_level(logging.WARNING, logger="bot"):
        result = asyncio.run(search_mod.fetch_web_snippets("query"))
    assert list(result) == []
    assert "Daily search budget" in caplog.text
