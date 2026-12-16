"""test_bot_transport.py — Transport: proxy middleware, circuit breaker, proxy rotation, shutdown tasks.

Extracted from test_bot.py (P2 audit); shared fakes are in bot_test_helpers.py.
"""
import asyncio
import json
import bot
from lumen import telegram_transport as lumen_telegram_transport
import pytest
import time
from unittest.mock import MagicMock
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from tests.bot_test_helpers import (
    _run_proxy_middleware,
)
from lumen import config as lumen_config
from lumen import transport_calls as lumen_transport
from lumen import transport_calls as lumen_transport_calls
from lumen import streaming as lumen_streaming
from lumen.app_context import APP


def test_circuit_breaker_starts_closed():
    breaker = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=3)
    assert breaker.is_down(time.monotonic()) is False


@pytest.mark.parametrize(("failures", "tripped"), [(2, False), (3, True)])
def test_circuit_breaker_trip_threshold(failures, tripped):
    breaker = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=3)
    result = False
    for _ in range(failures):
        result = breaker.note_failure()
    assert result is tripped
    if tripped:
        breaker.trip()
    assert breaker.is_down(time.monotonic()) is tripped


def test_telegram_connector_sets_no_deprecated_cleanup_flag():
    # aiohttp ignores enable_cleanup_closed on Python 3.13+ and warns once per
    # connector; passed here it put a DeprecationWarning into every session build.
    import socket
    import warnings

    async def _run():
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            connector = lumen_telegram_transport._build_telegram_connector(limit=30)
        try:
            # Only the public attributes: keepalive_timeout and the DNS cache TTL
            # are private in aiohttp and may disappear on upgrade.
            assert connector.family == socket.AF_INET
            assert connector.limit == 30
        finally:
            await connector.close()

    asyncio.run(_run())


def test_circuit_breaker_success_resets_consecutive_failures():
    breaker = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=3)
    breaker.note_failure()
    breaker.note_failure()
    breaker.note_success()
    assert breaker.consecutive_failures == 0
    # Isolated subsequent failures must not trigger immediately — the counter really was reset.
    assert breaker.note_failure() is False


def test_circuit_breaker_garbage_event_count_never_resets():
    # Unlike consecutive_failures, the cumulative counter for /stats keeps growing
    # over the entire process lifetime and must not reset on success.
    breaker = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=3)
    breaker.note_failure()
    breaker.note_success()
    breaker.note_failure()
    assert breaker.garbage_event_count == 2


def test_circuit_breaker_status_text_reflects_state():
    breaker = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=3)
    assert "в норме" in breaker.status_text()
    breaker.note_failure()
    breaker.note_failure()
    breaker.note_failure()
    breaker.trip()
    assert "ВЫКЛЮЧЕН" in breaker.status_text()


def test_track_inflight_task_registers_and_self_removes_on_completion():
    bot._inflight_tasks.clear()

    async def quick():
        return "done"

    async def _run():
        task = bot._track_inflight_task(asyncio.create_task(quick()))
        assert task in bot._inflight_tasks
        await task
        # done_callback removes the task from the set itself, without manual cleanup.
        assert task not in bot._inflight_tasks

    asyncio.run(_run())


def test_drain_inflight_tasks_waits_for_quick_task_to_finish_on_its_own():
    bot._inflight_tasks.clear()
    finished = []

    async def quick():
        await asyncio.sleep(0)
        finished.append(1)

    async def _run():
        bot._track_inflight_task(asyncio.create_task(quick()))
        await bot._drain_inflight_tasks()

    asyncio.run(_run())
    assert finished == [1]
    assert not bot._inflight_tasks


def test_drain_inflight_tasks_cancels_tasks_that_time_out():
    bot._inflight_tasks.clear()
    original_timeout = bot.INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC
    bot.INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC = 0.01
    cancelled = []

    async def slow():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(1)
            raise

    async def _run():
        bot._track_inflight_task(asyncio.create_task(slow()))
        await bot._drain_inflight_tasks()

    try:
        asyncio.run(_run())
        assert cancelled == [1]
    finally:
        bot.INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC = original_timeout


def test_drain_inflight_tasks_noop_when_nothing_pending():
    bot._inflight_tasks.clear()
    # Explicit failure instead of an implicit pass: a regression will produce a clear report, not a bare error.
    try:
        asyncio.run(bot._drain_inflight_tasks())
    except Exception as exc:
        raise AssertionError(f"drain on empty set must never raise, got {exc!r}") from exc


def test_rotate_telegram_proxy_noop_with_single_candidate():
    original_candidates = lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES
    original_idx = lumen_transport_calls._telegram_proxy_idx
    lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES = ["https://only-one.example.com"]
    lumen_transport_calls._telegram_proxy_idx = 0
    try:
        switched = asyncio.run(lumen_transport_calls._rotate_telegram_proxy())
        assert switched is False
    finally:
        lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES = original_candidates
        lumen_transport_calls._telegram_proxy_idx = original_idx


@pytest.mark.parametrize(("start_idx", "expected_idx", "expected_switched", "expected_url"), [
    # The circuit is not closed yet, so an immediate retry makes sense.
    (0, 1, True, "https://fallback.example.com"),
    # Already on fallback — switching back would return to primary, the loop is closed, time for a pause.
    (1, 0, False, "https://primary.example.com"),
])
def test_rotate_telegram_proxy_advances_and_reports_lap(start_idx, expected_idx, expected_switched, expected_url):
    original_candidates = lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES
    original_idx = lumen_transport_calls._telegram_proxy_idx
    original_base_url = lumen_transport_calls.TELEGRAM_API_BASE_URL
    original_bot = APP.bot
    lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES = ["https://primary.example.com", "https://fallback.example.com"]
    lumen_transport_calls._telegram_proxy_idx = start_idx
    lumen_transport_calls.TELEGRAM_API_BASE_URL = "https://primary.example.com" if start_idx == 0 else "https://fallback.example.com"
    APP.bot = None  # without a real aiogram Bot; we are checking only URL switching
    try:
        switched = asyncio.run(lumen_transport_calls._rotate_telegram_proxy())
        assert switched is expected_switched
        assert lumen_transport_calls._telegram_proxy_idx == expected_idx
        assert lumen_transport_calls.TELEGRAM_API_BASE_URL == expected_url
    finally:
        lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES = original_candidates
        lumen_transport_calls._telegram_proxy_idx = original_idx
        lumen_transport_calls.TELEGRAM_API_BASE_URL = original_base_url
        APP.bot = original_bot


def test_concurrent_proxy_failures_trip_once_without_switching_back(monkeypatch):
    import lumen.chat_state as lcs

    original_candidates = lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES
    original_idx = lumen_transport_calls._telegram_proxy_idx
    original_base_url = lumen_transport_calls.TELEGRAM_API_BASE_URL
    original_bot = APP.bot
    saved = _save_breaker_state()
    breaker = lumen_transport_calls._tg_proxy_breaker
    real_rotate = lumen_transport_calls._rotate_telegram_proxy
    rotated = []

    async def counting_rotate():
        rotated.append(1)
        return await real_rotate()

    announced = asyncio.Event()
    release = asyncio.Event()

    async def blocking_notify(text):
        announced.set()
        await release.wait()

    lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES = [
        "https://primary.example.com", "https://fallback.example.com",
    ]
    lumen_transport_calls._telegram_proxy_idx = 1
    lumen_transport_calls.TELEGRAM_API_BASE_URL = "https://fallback.example.com"
    APP.bot = None
    breaker.consecutive_failures = breaker.trip_threshold - 1
    breaker.down_until = 0.0
    monkeypatch.setattr(lumen_transport_calls, "_rotate_telegram_proxy", counting_rotate)
    monkeypatch.setattr(lcs, "_notify_owner", blocking_notify)

    async def scenario():
        first = asyncio.create_task(lumen_transport_calls._handle_proxy_failure("probe-1"))
        await asyncio.wait_for(announced.wait(), timeout=2)
        await lumen_transport_calls._handle_proxy_failure("probe-2")
        release.set()
        await asyncio.wait_for(first, timeout=2)

    try:
        asyncio.run(scenario())
        assert rotated == [1], rotated
        assert lumen_transport_calls._telegram_proxy_idx == 0
        assert lumen_transport_calls.TELEGRAM_API_BASE_URL == "https://primary.example.com"
    finally:
        lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES = original_candidates
        lumen_transport_calls._telegram_proxy_idx = original_idx
        lumen_transport_calls.TELEGRAM_API_BASE_URL = original_base_url
        APP.bot = original_bot
        _restore_breaker_state(saved)
        lumen_transport_calls._proxy_trip_handling = False


def test_rotate_telegram_proxy_concurrent_rotations_advance_one_step_each():
    # AUD-E-004 contract: the index and URL are mutated under the lock — two concurrent
    # from rotation take two steps (0→1→2), not two jumps to the same point.
    original_candidates = lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES
    original_idx = lumen_transport_calls._telegram_proxy_idx
    original_base_url = lumen_transport_calls.TELEGRAM_API_BASE_URL
    original_bot = APP.bot
    lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES = ["https://one.example.com", "https://two.example.com", "https://three.example.com"]
    lumen_transport_calls._telegram_proxy_idx = 0
    lumen_transport_calls.TELEGRAM_API_BASE_URL = "https://one.example.com"
    APP.bot = None
    try:
        async def _two_rotations():
            return await asyncio.gather(lumen_transport_calls._rotate_telegram_proxy(), lumen_transport_calls._rotate_telegram_proxy())

        switched = asyncio.run(_two_rotations())
        assert switched == [True, True]
        assert lumen_transport_calls._telegram_proxy_idx == 2
        assert lumen_transport_calls.TELEGRAM_API_BASE_URL == "https://three.example.com"
    finally:
        lumen_transport_calls._TELEGRAM_PROXY_CANDIDATES = original_candidates
        lumen_transport_calls._telegram_proxy_idx = original_idx
        lumen_transport_calls.TELEGRAM_API_BASE_URL = original_base_url
        APP.bot = original_bot


def test_tikwm_proxy_candidates_single_empty_string_when_unset():
    original = bot.TIKWM_API_BASE_URL
    bot.TIKWM_API_BASE_URL = ""
    try:
        assert bot._tikwm_proxy_candidates() == [""]
    finally:
        bot.TIKWM_API_BASE_URL = original


def test_tikwm_proxy_candidates_primary_plus_fallbacks_deduped():
    original_primary = bot.TIKWM_API_BASE_URL
    original_fallbacks = bot._TIKWM_API_BASE_URL_FALLBACKS
    bot.TIKWM_API_BASE_URL = "https://primary.example.com/fetch/www.tikwm.com"
    bot._TIKWM_API_BASE_URL_FALLBACKS = [
        "https://primary.example.com/fetch/www.tikwm.com",  # a duplicate of the primary — must be filtered out
        "https://backup.example.com/fetch/www.tikwm.com",
    ]
    try:
        assert bot._tikwm_proxy_candidates() == [
            "https://primary.example.com/fetch/www.tikwm.com",
            "https://backup.example.com/fetch/www.tikwm.com",
        ]
    finally:
        bot.TIKWM_API_BASE_URL = original_primary
        bot._TIKWM_API_BASE_URL_FALLBACKS = original_fallbacks


def test_proxy_middleware_sends_secret_only_to_configured_proxy():
    _, _, seen = _run_proxy_middleware("https://proxy.example/fetch/api.telegram.org/bot123/sendMessage")
    assert seen["sent"].get("X-Lumen-Proxy-Secret") == "proxy-secret-abc-0123456789abcdef"


def test_proxy_middleware_never_sends_secret_to_direct_or_unrelated_hosts():
    for url in (
        "https://api.telegram.org/bot123/sendMessage",
        "https://www.tikwm.com/api/?url=x",
        "https://cdn.example.com/file.jpg",
        "https://proxy.example/other-path",
        "http://proxy.example/fetch/api.telegram.org/bot123/sendMessage",
    ):
        _, _, seen = _run_proxy_middleware(url)
        assert "X-Lumen-Proxy-Secret" not in seen["sent"], url


def test_proxy_middleware_strips_stale_secret_and_requires_secret():
    _, _, seen = _run_proxy_middleware(
        "https://api.telegram.org/bot123/sendMessage",
        headers={"X-Lumen-Proxy-Secret": "stale"},
    )
    assert "X-Lumen-Proxy-Secret" not in seen["sent"]
    with pytest.raises(ValueError):
        lumen_telegram_transport.proxy_auth_middlewares(
            proxy_secret="", proxy_base_urls=("https://proxy.example/fetch/api.telegram.org",),
        )
    with pytest.raises(ValueError):
        lumen_telegram_transport.proxy_auth_middlewares(
            proxy_secret="short",
            proxy_base_urls=("https://proxy.example/fetch/api.telegram.org",),
        )


def test_proxy_middleware_rejects_authenticated_redirects():
    # Redirects through the proxy are disabled in code, but the branch had no test: a regression
    # would have gone unnoticed. The secret has already been removed from the headers.
    from multidict import CIMultiDict
    from types import SimpleNamespace
    from yarl import URL

    (authenticate,) = lumen_telegram_transport.proxy_auth_middlewares(
        proxy_secret="proxy-secret-abc-0123456789abcdef",
        proxy_base_urls=("https://proxy.example/fetch/api.telegram.org",),
    )

    class _Req:
        def __init__(self):
            self.url = URL("https://proxy.example/fetch/api.telegram.org/bot123/getMe")
            self.headers = CIMultiDict()

    class _Resp302:
        status = 302

        def __init__(self, req):
            self.request_info = SimpleNamespace(
                url=req.url, method="GET", headers=CIMultiDict(req.headers), real_url=req.url,
            )
            self.closed = False

        def close(self):
            self.closed = True

    async def _handler_302(request):
        resp = _Resp302(request)
        seen_resp["resp"] = resp
        return resp

    seen_resp = {}
    request = _Req()
    with pytest.raises(RuntimeError, match="redirects are disabled"):
        asyncio.run(authenticate(request, _handler_302))
    assert seen_resp["resp"].closed is True
    assert "X-Lumen-Proxy-Secret" not in request.headers


def _save_breaker_state():
    breaker = lumen_transport_calls._tg_proxy_breaker
    return (breaker.consecutive_failures, breaker.down_until, breaker.down_logged_at)


def _restore_breaker_state(saved):
    breaker = lumen_transport_calls._tg_proxy_breaker
    breaker.consecutive_failures, breaker.down_until, breaker.down_logged_at = saved


def test_ipv4_session_request_timeout_matches_session_total():
    # aiogram applies self.timeout (default 60 seconds) to each request on top of the default
    # session: without an explicit value here, 60s would apply instead of total=30.
    from lumen import telegram_transport as lumen_telegram_transport
    sess = lumen_telegram_transport.IPv4AiohttpSession(proxy_secret="x", proxy_base_urls=())
    try:
        assert sess.timeout == 30.0
    finally:
        asyncio.run(sess.close())


def test_get_http_session_reuses_cached_and_rebuilds_closed(monkeypatch):
    # Shared connection pool (TikTok slideshow, TTS, Whisper): the session is created once
    # and recreated only after close. A session per call would burn through container
    # sockets. Other tests replace _get_http_session entirely, so caching needs this test.
    from lumen.transport_calls import _get_http_session
    monkeypatch.setattr(APP, "http_session", None)

    async def _run():
        s1 = await _get_http_session()
        s2 = await _get_http_session()
        assert s1 is s2
        await s1.close()
        s3 = await _get_http_session()
        assert s3 is not s1
        assert s3.closed is False
        await s3.close()

    asyncio.run(_run())


def test_get_http_session_connector_ipv4_limit_and_public_resolver(monkeypatch):
    # Dated decisions pinned for the shared connector pool: limit=40 lets a TikTok
    # slideshow fetch up to 35 slides through gather (24.07.2026); AF_INET matches the
    # container's lack of IPv6. _PublicOnlyResolver blocks non-public IPs on every
    # resolution, guarding all external requests in this session against DNS rebinding.
    # R7-17: pin the arguments of our TCPConnector call, not private fields
    # aiohttp (connector._resolver) is a private name that may disappear on upgrade,
    # and the test will turn red even with healthy prod.
    import aiohttp
    import socket
    from lumen.tiktok import _PublicOnlyResolver
    from lumen import transport_calls as lumen_transport_calls
    monkeypatch.setattr(APP, "http_session", None)
    captured = {}
    real_connector = aiohttp.TCPConnector

    def spy_connector(*args, **kwargs):
        captured.update(kwargs)
        return real_connector(*args, **kwargs)

    monkeypatch.setattr(aiohttp, "TCPConnector", spy_connector)

    async def _run():
        s = await lumen_transport_calls._get_http_session()
        try:
            assert s is not None
        finally:
            await s.close()

    asyncio.run(_run())
    assert captured.get("family") == socket.AF_INET
    assert captured.get("limit") == 40
    assert captured.get("ttl_dns_cache") == 300
    assert isinstance(captured.get("resolver"), _PublicOnlyResolver)


def test_tg_call_does_not_retry_send_after_timeout(monkeypatch):
    # Resending after a timeout (outcome unknown) produced duplicate messages.
    from aiogram.exceptions import TelegramNetworkError
    calls = []

    async def flaky_send(**kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise asyncio.TimeoutError("slow proxy")
        return "ok"

    async def slow_aiogram(**kwargs):
        raise TelegramNetworkError(method=MagicMock(), message="Request timeout error")

    saved = _save_breaker_state()
    try:
        # R4-03 (audit 26.11.2026): a timeout must not look like definite non-delivery.
        # The falsy _TG_UNKNOWN sentinel stops draw/TTS refunds and TikTok duplicate sends
        # when Telegram may already have accepted the media.
        res = asyncio.run(lumen_transport._tg_call(flaky_send, retries=1))
        assert lumen_transport._tg_outcome_unknown(res) and not res
        res = asyncio.run(lumen_transport._tg_call(slow_aiogram, retries=1))
        assert lumen_transport._tg_outcome_unknown(res) and not res
    finally:
        _restore_breaker_state(saved)
    assert len(calls) == 1


def test_tg_call_cancellation_preserves_unknown_method_outcome():
    # Cancellation after a mutation starts may arrive after Telegram accepted it. The task
    # must still cancel, while quota consumers can distinguish that send from a status edit.
    async def scenario():
        started = asyncio.Event()
        blocker = asyncio.Event()

        async def send_voice(**kwargs):
            started.set()
            await blocker.wait()

        async def other_method(**kwargs):
            return None

        saved = _save_breaker_state()
        try:
            task = asyncio.create_task(lumen_transport._tg_call(send_voice))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as caught:
                await task
            assert lumen_transport_calls._tg_cancelled_unknown(caught.value, send_voice)
            assert not lumen_transport_calls._tg_cancelled_unknown(caught.value, other_method)
        finally:
            _restore_breaker_state(saved)

    asyncio.run(scenario())


def test_tg_call_reset_after_send_is_unknown_without_retry():
    # R4-03: a disconnect after sending the request — outcome unknown;
    # retrying a mutation (send_photo) would create a duplicate, so make one call and use _TG_UNKNOWN.
    from aiogram.exceptions import TelegramNetworkError
    calls = []

    async def dropping_send(**kwargs):
        calls.append(1)
        raise TelegramNetworkError(method=MagicMock(), message="Connection reset by peer")

    saved = _save_breaker_state()
    try:
        res = asyncio.run(lumen_transport._tg_call(dropping_send, retries=2))
    finally:
        _restore_breaker_state(saved)
    assert lumen_transport._tg_outcome_unknown(res)
    assert len(calls) == 1


@pytest.mark.parametrize("exc", [
    json.JSONDecodeError("Expecting value", "<html>", 0),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    RuntimeError("Failed to decode response body"),
])
def test_tg_call_post_response_decode_failure_is_unknown_without_retry(monkeypatch, exc):
    # The response may have been accepted: retrying creates a duplicate, while None
    # incorrectly lets the consumer refund the slot or enable the legacy retry.
    calls = []
    slept = []

    async def garbage(**kwargs):
        calls.append(kwargs)
        raise exc

    async def fake_sleep(sec):
        slept.append(sec)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", lumen_telegram_transport._TelegramProxyCircuitBreaker(
        cooldown_sec=20.0, trip_threshold=5,
    ))
    res = asyncio.run(lumen_transport._tg_call(garbage, retries=2))
    assert lumen_transport._tg_outcome_unknown(res)
    assert len(calls) == 1
    assert slept == []


def test_tg_call_connect_failure_stays_definite_none():
    # "Cannot connect" — the request never left: this is definitely None (return the slot and
    # retries are safe), not unknown (R4-03, audit 26.11.2026).
    from aiogram.exceptions import TelegramNetworkError

    async def no_connect(**kwargs):
        raise TelegramNetworkError(method=MagicMock(), message="Cannot connect to host api.telegram.org")

    saved = _save_breaker_state()
    try:
        assert asyncio.run(lumen_transport._tg_call(no_connect, retries=0)) is None
    finally:
        _restore_breaker_state(saved)


def test_handle_proxy_failure_does_not_reenter_on_failing_notify(monkeypatch):
    # Reentrancy: the _notify_owner gate runs BEFORE trip() via _tg_call;
    # failure of the same proxy called _handle_proxy_failure again (the counter was already
    # threshold) — the chain repeated. A nested failure does not start the second branch.
    import json
    from types import SimpleNamespace

    entries = []
    real_handler = lumen_transport_calls._handle_proxy_failure

    class _Brake(Exception):
        pass

    async def counting_handler(context):
        entries.append(context)
        if len(entries) > 2:
            raise _Brake()
        await real_handler(context)

    async def always_garbage(**kwargs):
        raise json.JSONDecodeError("Expecting value", "", 0)

    async def fake_rotate():
        return False

    async def fake_sleep(sec):
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(lumen_transport_calls, "_handle_proxy_failure", counting_handler)
    monkeypatch.setattr(lumen_transport_calls, "_rotate_telegram_proxy", fake_rotate)
    monkeypatch.setattr(lumen_config, "OWNER_ID", 999001)
    monkeypatch.setattr(APP, "bot", SimpleNamespace(send_message=always_garbage))
    saved = _save_breaker_state()
    breaker = lumen_transport_calls._tg_proxy_breaker
    breaker.consecutive_failures = breaker.trip_threshold - 1
    breaker.down_until = 0.0
    try:
        asyncio.run(lumen_transport_calls._handle_proxy_failure("probe"))
        # One external call plus one nested call from the notification; the branch is closed beyond that.
        assert len(entries) == 2
    finally:
        _restore_breaker_state(saved)


def test_tg_call_waits_retry_after_before_retry(monkeypatch):
    # A8-02 regression: wait for flood control according to retry_after, not 0.5s (an early retry extended the ban).
    calls = []
    slept = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise TelegramRetryAfter(method=MagicMock(), message="Flood", retry_after=7)
        return "ok"

    async def fake_sleep(sec):
        slept.append(sec)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    saved = _save_breaker_state()
    try:
        assert asyncio.run(lumen_transport._tg_call(flaky, retries=1)) == "ok"
    finally:
        _restore_breaker_state(saved)
    assert len(calls) == 2
    assert slept == [7.0]


@pytest.mark.parametrize("exc_cls", [
    TelegramBadRequest,
    TelegramUnauthorizedError,
    TelegramForbiddenError,
    TelegramNotFound,
])
def test_tg_call_does_not_retry_client_errors(monkeypatch, exc_cls):
    # Regression A8-02: retrying 4xx (except 429) is pointless: one call, immediately None.
    calls = []

    async def always_bad():
        calls.append(1)
        raise exc_cls(method=MagicMock(), message="client error")

    saved = _save_breaker_state()
    try:
        # Audit 16.11.2026: valid JSON from Telegram is a sign of a live proxy.
        # Without resetting the counter, the next single proxy delay would silence all chats.
        lumen_transport_calls._tg_proxy_breaker.note_failure()
        lumen_transport_calls._tg_proxy_breaker.note_failure()
        assert lumen_transport_calls._tg_proxy_breaker.consecutive_failures == 2
        assert asyncio.run(lumen_transport._tg_call(always_bad, retries=2)) is None
        assert lumen_transport_calls._tg_proxy_breaker.consecutive_failures == 0
    finally:
        _restore_breaker_state(saved)
    assert len(calls) == 1


def test_tg_call_still_retries_transient_errors(monkeypatch):
    # Guard for A8-02: banning 4xx retries must not cancel retries for network failures.
    # Timeouts are excluded: retrying after a timeout produced duplicates (outcome unknown).
    calls = []
    slept = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionResetError("boom")
        return "ok"

    async def fake_sleep(sec):
        slept.append(sec)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    saved = _save_breaker_state()
    try:
        assert asyncio.run(lumen_transport._tg_call(flaky, retries=1)) == "ok"
    finally:
        _restore_breaker_state(saved)
    assert len(calls) == 2
    assert slept == [0.5]


def test_telegram_api_call_network_error_keeps_cause(monkeypatch):
    # Regression A8-03: the chain for Sentry is not broken (previously from None).
    original = ConnectionError("dns boom")

    class _Post:
        async def __aenter__(self):
            raise original

        async def __aexit__(self, *args):
            return False

    class _Sess:
        def post(self, *args, **kwargs):
            return _Post()

    async def fake_session():
        return _Sess()

    monkeypatch.setattr(lumen_transport_calls, "_get_telegram_session", fake_session)
    saved = _save_breaker_state()
    try:
        with pytest.raises(RuntimeError) as exc_info:
            asyncio.run(lumen_transport_calls.telegram_api_call("sendMessage", {"chat_id": 1}))
    finally:
        _restore_breaker_state(saved)
    assert exc_info.value.__cause__ is original
    assert "sendMessage" in str(exc_info.value)


def test_telegram_api_call_ok_false_hides_node_text(monkeypatch):
    # Round 19 (panel X1): previously the text contained the node's code+description; description is
    # arbitrary node text that callers print in a warning. Now
    # only method, HTTP status, and numeric error_code remain.
    body = {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}

    class _Resp:
        status = 400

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
    finally:
        _restore_breaker_state(saved)
    msg = str(exc_info.value)
    assert "sendMessage" in msg
    assert "400" in msg
    assert "Bad Request: chat not found" not in msg
    assert "'ok'" not in msg


def test_telegram_api_call_ok_false_no_node_text_in_log_records(monkeypatch):
    # Round 19 (panel X1): a hostile node on loopback puts another message's text into description
    # and a URL-encoded fragment of BOT_TOKEN; call sites (bot.py try_setup,
    # lumen_rich._answer_guest_text) print str(exc) to log.warning. We check the whole chain:
    # node body -> RuntimeError -> log record formatted by the standard formatters.
    import logging
    from aiohttp import web

    frag = lumen_config.BOT_TOKEN.replace(":", "%3A").replace("-", "%2D")
    node_body = {
        "ok": False,
        "error_code": 400,
        "description": f'webhook url "u=%3C{frag}%3E" bad, текст сообщения: Привет, Люмен',
    }

    async def _node(request):
        return web.json_response(node_body)

    class _Cap(logging.Handler):
        def __init__(self):
            super().__init__()
            self.records = []

        def emit(self, record):
            self.records.append(record)

    async def _scenario():
        app = web.Application()
        app.router.add_post("/{tail:.*}", _node)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        monkeypatch.setattr(lumen_transport_calls, "TELEGRAM_API_BASE_URL", f"http://127.0.0.1:{port}")
        cap = _Cap()
        bot.log.addHandler(cap)
        try:
            with pytest.raises(RuntimeError) as exc_info:
                await lumen_transport_calls.telegram_api_call("setWebhook", {"url": "https://example/hook"})
            # Exactly the same call as in bot.py try_setup (the attempt/N failed set):
            bot.log.warning("[webhook] setWebhook attempt 1/3 failed: %s", exc_info.value)
        finally:
            bot.log.removeHandler(cap)
            await runner.cleanup()
        return exc_info.value, cap.records

    saved = _save_breaker_state()
    try:
        exc, records = asyncio.run(_scenario())
    finally:
        _restore_breaker_state(saved)

    text = str(exc)
    assert "Привет, Люмен" not in text
    assert frag not in text
    assert "%3A" not in text and "%3C" not in text and "%2D" not in text
    # Diagnostics retained: the method and numeric code remain for startup and flood 429 debugging.
    assert "setWebhook" in text and "400" in text
    assert records, "вызывающее место должно было оставить warning"
    for record in records:
        for fmt in (bot._PublicLogFormatter("%(message)s"), bot._SecretLogFormatter("%(message)s")):
            line = fmt.format(record)
            assert "Привет, Люмен" not in line
            assert frag not in line


def test_message_deadline_caps_stage_budget():
    # What it protects: the overall message ceiling (MESSAGE_TOTAL_BUDGET_SEC). Regression:
    # stage timeouts were summed without the remaining budget, and processing exceeded
    # budget (audit 27.10.2026).
    token = lumen_streaming._MSG_DEADLINE.set(time.monotonic() + 5)
    try:
        assert lumen_streaming._msg_remaining_sec() <= 5
        assert lumen_streaming._deadline_within_message(40) <= time.monotonic() + 5.1
    finally:
        lumen_streaming._MSG_DEADLINE.reset(token)
    assert lumen_streaming._msg_remaining_sec() is None
    assert lumen_streaming._deadline_within_message(40) > time.monotonic() + 39


def test_handle_message_sets_and_resets_message_deadline(monkeypatch):
    # What this protects: setting the ceiling on handler entry. Regression: the deadline
    # would remain in the context after processing and truncate the next update
    # (audit 27.10.2026).
    from types import SimpleNamespace
    seen = {}

    async def fake_handle(message):
        seen["remaining"] = lumen_streaming._msg_remaining_sec()

    monkeypatch.setattr(bot, "_handle_message", fake_handle)
    asyncio.run(bot.handle_message(SimpleNamespace(chat=None, from_user=None)))
    assert seen["remaining"] is not None and seen["remaining"] > 0
    assert lumen_streaming._msg_remaining_sec() is None


def test_proxy_middleware_sends_secret_to_the_read_route():
    # Audit 16.11.2026: /read was sent without a secret, the proxy returned 401, page reading
    # was entirely dead. The secret must reach /read on the same origin.
    _, _, seen = _run_proxy_middleware(
        "https://proxy.example/read?url=https%3A%2F%2Fexample.com%2F",
    )
    assert seen["sent"].get("X-Lumen-Proxy-Secret") == "proxy-secret-abc-0123456789abcdef"
    _, _, seen = _run_proxy_middleware("https://other.example/read?url=https%3A%2F%2Fexample.com%2F")
    assert "X-Lumen-Proxy-Secret" not in seen["sent"]
    _, _, seen = _run_proxy_middleware("https://proxy.example/read/extra")
    assert "X-Lumen-Proxy-Secret" not in seen["sent"]


def test_normalize_telegram_base_url_keeps_https_and_fixes_bare_host():
    normalize = lumen_transport_calls._normalize_telegram_base_url
    assert normalize("https://relay.example/fetch/api.telegram.org/") == "https://relay.example/fetch/api.telegram.org"
    assert normalize("relay.example") == "https://relay.example"


def test_normalize_telegram_base_url_upgrades_remote_plaintext_http():
    # The shared proxy secret rides on this origin: plaintext http to a remote host must not survive.
    normalize = lumen_transport_calls._normalize_telegram_base_url
    assert normalize("http://relay.example/fetch/api.telegram.org") == "https://relay.example/fetch/api.telegram.org"


def test_normalize_telegram_base_url_keeps_loopback_http():
    # A local relay cannot be sniffed off-host; dev and tests keep plain http.
    normalize = lumen_transport_calls._normalize_telegram_base_url
    for url in ("http://127.0.0.1:8080", "http://localhost:8080", "http://[::1]:8080"):
        assert normalize(url) == url


def test_proxy_url_warning_does_not_log_credentials(caplog):
    import logging
    normalize = lumen_transport_calls._normalize_telegram_base_url
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert normalize("user:pass@relay.example") == "https://user:pass@relay.example"
    assert "user:pass" not in caplog.text
    assert "relay.example" in caplog.text


def test_safe_proxy_host_strips_credentials_and_query():
    safe = lumen_transport_calls._safe_proxy_host
    assert safe("https://FAKEUSER:FAKEPASS@proxy.example:8443/fetch?token=FAKETOKEN") == "proxy.example:8443"
    assert safe("user:pass@relay.example/path?email=a@b.example") == "relay.example"
    assert safe("https://user:pass@[::1]:8080/x") == "[::1]:8080"
    assert safe("https://api.telegram.org") == "api.telegram.org"
    assert safe("") == "<empty>"


def test_proxy_logs_never_pass_raw_urls():
    # Structural invariant: every site that prints a proxy/base URL must pass
    # it through _safe_proxy_host. A credentialed env URL would otherwise
    # land in the public Space stdout (the startup line runs at import).
    import inspect
    source = inspect.getsource(lumen_transport_calls)
    assert "Using Telegram API Base URL: %s\", TELEGRAM_API_BASE_URL" not in source
    assert "Switching to fallback proxy: %s -> %s', old_url, new_url" not in source
    assert "_proxy_host(base) or base" not in source
    assert "switching to fallback address %s without a pause.',\n            context, _tg_proxy_breaker.trip_threshold, TELEGRAM_API_BASE_URL" not in source

def test_invalid_tikwm_proxy_is_dropped_instead_of_breaking_the_shared_session(monkeypatch):
    # A single http or credential-bearing TikWM value made the auth middleware raise while the
    # shared session was created, so search, page reading and media all failed with it.
    from lumen import transport_calls as ltc
    from lumen.app_context import APP
    import bot as bot_module

    assert ltc._valid_proxy_scopes([
        "http://relay.example", "https://ok.example", "https://user:pw@x.example",
        "https://q.example/?a=1",
    ]) == ["https://ok.example"]

    # Direct write, restored below: patching the bot module object is what the hub ratchet counts.
    previous_candidates = bot_module._tikwm_proxy_candidates
    bot_module._tikwm_proxy_candidates = lambda: ["http://relay.example/x"]
    previous = APP.http_session
    APP.http_session = None
    session = None
    try:
        session = asyncio.run(ltc._get_http_session())
        assert session is not None and not session.closed
    finally:
        if session is not None:
            asyncio.run(session.close())
        APP.http_session = previous
        bot_module._tikwm_proxy_candidates = previous_candidates

def test_tg_call_zero_retries_waits_once_for_retry_after(monkeypatch):
    # F2 (audit 2026-12-12): 429 with retries=0 returned None immediately, so TikTok sends
    # dropped a definite non-delivery without using the known safe retry window.
    calls = []
    slept = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise TelegramRetryAfter(method=MagicMock(), message="Flood", retry_after=7)
        return "ok"

    async def fake_sleep(sec):
        slept.append(sec)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    saved = _save_breaker_state()
    try:
        assert asyncio.run(lumen_transport._tg_call(flaky, retries=0)) == "ok"
    finally:
        _restore_breaker_state(saved)
    assert len(calls) == 2
    assert slept == [7.0]


def test_tg_call_zero_retries_retry_after_wait_is_capped(monkeypatch):
    calls = []
    slept = []

    async def flooded():
        calls.append(1)
        raise TelegramRetryAfter(method=MagicMock(), message="Flood", retry_after=999)

    async def fake_sleep(sec):
        slept.append(sec)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    saved = _save_breaker_state()
    try:
        assert asyncio.run(lumen_transport._tg_call(flooded, retries=0)) is None
    finally:
        _restore_breaker_state(saved)
    assert len(calls) == 2
    assert slept == [bot.TELEGRAM_FLOOD_SLEEP_MAX_SEC]


def test_tg_call_retry_after_with_retries_does_not_multiply_attempts(monkeypatch):
    # R7: the extra flood attempt is only for retries=0. With retries=1 the configured
    # retry path applies: two attempts, not three.
    calls = []

    async def flooded():
        calls.append(1)
        raise TelegramRetryAfter(method=MagicMock(), message="Flood", retry_after=1)

    async def fake_sleep(sec):
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    saved = _save_breaker_state()
    try:
        assert asyncio.run(lumen_transport._tg_call(flooded, retries=1)) is None
    finally:
        _restore_breaker_state(saved)
    assert len(calls) == 2


def test_tg_call_persistent_retry_after_honors_configured_retries(monkeypatch):
    # R7: a caller that configured retries must get N+1 attempts on a persistent 429,
    # spaced by the Retry-After value; the flood special case is only an extra for retries=0.
    calls = []
    slept = []

    async def flooded():
        calls.append(1)
        raise TelegramRetryAfter(method=MagicMock(), message="Flood", retry_after=1)

    async def fake_sleep(sec):
        slept.append(sec)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    saved = _save_breaker_state()
    try:
        assert asyncio.run(lumen_transport._tg_call(flooded, retries=2)) is None
    finally:
        _restore_breaker_state(saved)
    assert len(calls) == 3
    assert slept == [1.0, 1.0]


def test_tg_call_forwards_request_timeout_to_the_method():
    # N2: aiogram turns a method's request_timeout into ClientTimeout(total=...). Without
    # forwarding it, the session's fixed 30 s total caps every media upload.
    seen = {}

    async def method(**kwargs):
        seen.update(kwargs)
        return "ok"

    assert asyncio.run(lumen_transport._tg_call(method, retries=0)) == "ok"
    assert "request_timeout" not in seen

    seen.clear()
    assert asyncio.run(lumen_transport._tg_call(method, request_timeout=75.2, retries=0)) == "ok"
    assert seen == {"request_timeout": 76}


def test_tg_call_request_timeout_overrides_the_session_total():
    # N2 end to end on loopback: the 30 s session total is a ceiling only while the method
    # gets no request_timeout; with it the call outlives the session timeout.
    from aiohttp import web
    from aiogram import Bot
    from aiogram.client.telegram import TelegramAPIServer

    async def scenario():
        async def handler(request):
            await asyncio.sleep(0.3)
            return web.json_response({"ok": True, "result": True})

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        session = lumen_telegram_transport.IPv4AiohttpSession(
            api=TelegramAPIServer.from_base(f"http://127.0.0.1:{port}"), timeout=0.1,
        )
        api_bot = Bot(token="123:TEST", session=session)
        try:
            assert await lumen_transport._tg_call(
                api_bot.delete_webhook, call_timeout=5.0, request_timeout=5, retries=0,
            ) is True
            # Without the per-request budget the same slow call is cut by the session total.
            assert lumen_transport._tg_outcome_unknown(
                await lumen_transport._tg_call(api_bot.delete_webhook, call_timeout=5.0, retries=0)
            )
        finally:
            await session.close()
            await runner.cleanup()

    saved = _save_breaker_state()
    try:
        asyncio.run(scenario())
    finally:
        _restore_breaker_state(saved)


def test_tg_call_zero_retries_flood_wait_respects_the_message_deadline():
    # N1/N2: the extra 429 attempt must not sleep past the message budget or start an upload
    # after the deadline. A 429 is a definite non-delivery, so None is the honest result.
    calls = []

    async def flooded():
        calls.append(1)
        raise TelegramRetryAfter(method=MagicMock(), message="Flood", retry_after=5)

    started = time.monotonic()
    token = lumen_streaming._MSG_DEADLINE.set(started + 0.05)
    saved = _save_breaker_state()
    try:
        assert asyncio.run(lumen_transport._tg_call(flooded, retries=0)) is None
    finally:
        lumen_streaming._MSG_DEADLINE.reset(token)
        _restore_breaker_state(saved)
    assert time.monotonic() - started < 1.0
    assert len(calls) == 1


def test_tg_call_zero_retries_flood_retry_below_the_floor_is_skipped():
    # A retry with less than 0.05 s left cannot upload: it would only be cancelled and
    # misreported as a possibly delivered file, so the definite 429 is returned instead.
    calls = []

    async def flooded():
        calls.append(1)
        raise TelegramRetryAfter(method=MagicMock(), message="Flood", retry_after=0.1)

    started = time.monotonic()
    token = lumen_streaming._MSG_DEADLINE.set(started + 0.12)
    saved = _save_breaker_state()
    try:
        assert asyncio.run(lumen_transport._tg_call(flooded, call_timeout=5.0, retries=0)) is None
    finally:
        lumen_streaming._MSG_DEADLINE.reset(token)
        _restore_breaker_state(saved)
    assert len(calls) == 1


def test_tg_call_flood_retry_is_clipped_to_the_remaining_budget():
    # The extra 429 attempt starts a fresh asyncio window; without re-clipping it to the
    # budget left after the wait, it can upload for a full stale timeout past the deadline.
    calls = []

    async def flooded():
        calls.append(1)
        if len(calls) == 1:
            raise TelegramRetryAfter(method=MagicMock(), message="Flood", retry_after=0.05)
        await asyncio.sleep(1.0)
        return "ok"

    started = time.monotonic()
    token = lumen_streaming._MSG_DEADLINE.set(started + 0.5)
    saved = _save_breaker_state()
    try:
        result = asyncio.run(lumen_transport._tg_call(flooded, call_timeout=5.0, retries=0))
    finally:
        lumen_streaming._MSG_DEADLINE.reset(token)
        _restore_breaker_state(saved)
    # The second attempt is cancelled by the clipped window instead of succeeding after 1 s.
    assert lumen_transport._tg_outcome_unknown(result)
    assert len(calls) == 2
