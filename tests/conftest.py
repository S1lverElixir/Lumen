"""conftest.py — environment setup BEFORE tests import bot.py.

At module level, bot.py reads environment variables (BOT_TOKEN, GEMINI_API_KEY, etc.) and writes a log file at BOT_LOG_PATH (default /app/bot.log). Safe stubs are set here before pytest collects and imports test modules, so tests can run anywhere, not just inside an HF Spaces Docker container where /app exists and is writable.

This needs no network and creates no real Bot()/genai.Client(); those are created only inside main(), which tests never call.
"""
import asyncio
import atexit
import errno
import ipaddress
import os
import socket
import tempfile

# Test configuration is authoritative, never inherited from the owner's shell or .env.
# The log path is unique per process: bot.py opens RotatingFileHandler on BOT_LOG_PATH, and
# test_bot_commands.py saves and restores exactly this file between tests; with parallel
# pytest runs (main gate and review panels), two processes shared one rotating file. The diagnosis
# "round 17 red tests are because of this" was not confirmed: two simultaneous runs of 857 tests on
# the old shared path were green (measurement 30.11.2026), so this is only isolation, not a defect fix.
_TEST_LOG_PATH = os.path.join(tempfile.gettempdir(), f"lumen_test_bot_{os.getpid()}.log")
os.environ["BOT_LOG_PATH"] = _TEST_LOG_PATH


def _remove_test_log() -> None:
    # Rotation creates .1/.2/.3 — remove everything so temp does not grow with each review wave.
    for suffix in ("", ".1", ".2", ".3"):
        try:
            os.unlink(_TEST_LOG_PATH + suffix)
        except OSError:
            pass


atexit.register(_remove_test_log)
os.environ["BOT_TOKEN"] = "test-token-not-real"
os.environ["GEMINI_API_KEY"] = "test-key-not-real"
os.environ["GROUP_WAKE_ENABLED"] = "1"
os.environ["GROUP_WAKE_WORDS"] = "люмен,lumen"
# The turn-prompt order is a rollback knob read at import: a local shell must not flip it
# for the whole suite (its own tests set it explicitly).
os.environ["PROMPT_REQUEST_LAST"] = "1"
# The Stop control is enabled separately in its own tests; the shared suite must not
# receive extra control messages from the owner variable.
os.environ["STOP_BUTTON_ENABLED"] = "0"
# Provider keys — empty only: otherwise bot.py below would pick up .env
# developer, and the test reaches a live API (network, someone else's quota, instability).
# MUNITO_ENABLED is disabled along with the key: the experimental mode is
# read from the environment when the router is imported and must not depend on the local .env.
# Cloudflare keys must be in the list: lumen_images reads them at import, and a local
# .env could otherwise send tests to live Workers AI (network, someone else's quota, instability).
for _provider_key in ("UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN", "USE_UPSTASH",
                      "GROQ_API_KEY", "SENTRY_DSN",
                      "MUNITO_API_KEY", "MUNITO_ENABLED", "MUNITO_REASONING_EFFORT",
                      "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID",
                      # Agent-search keys: with a local .env, the test would call a paid API.
                      "TAVILY_API_KEY", "BRAVE_API_KEY", "EXA_API_KEY", "YOUTUBE_API_KEY",
                      "SEARCH_API_PROVIDER"):
    os.environ[_provider_key] = ""
# Round 13 (test-infra panel): unset STATE_DIR defaults to /app, and on Windows that is C:\app —
# tests wrote the owner's real state outside the repository. We force paths into temp rather than
# unset them (review 30.11.2026).
# The directory is per process: parallel runs (worktree and critic copies) shared one
# temp state directory and thrashed each other's chat_index.json (review 30.11.2026).
_TEST_STATE_DIR = os.path.join(tempfile.gettempdir(), "lumen_test_state_%d" % os.getpid())
os.environ["STATE_DIR"] = _TEST_STATE_DIR
os.environ["DEV_TRACE_PATH"] = os.path.join(_TEST_STATE_DIR, "devtrace.jsonl")
# Other variables that bot and modules read at import (review 30.11.2026, round 8):
# unset them completely instead of blanking them — an empty string for a boolean flag is not "unset".
for _import_env in ("TIKWM_API_BASE_URL", "TIKTOK_GROUP_REQUIRE_MENTION", "LUMEN_PROXY_SECRET",
                    "BOT_USERNAME", "PICK_BUTTONS_ENABLED", "RICH_MESSAGES_ENABLED",
                    # Round 10 (critic F1): the rest of the import environment is unset entirely.
                    # State paths and tracing — otherwise the test writes to the owner's directory.
                    "DEV_TRACE_MAX_BYTES",
                    # Transport: tests treat the api.telegram.org address as the default.
                    "TELEGRAM_API_BASE_URL", "TELEGRAM_API_BASE_URL_FALLBACKS",
                    "TELEGRAM_API_SMALL_BODY_HOSTS", "TIKWM_API_BASE_URL_FALLBACKS",
                    "TELEGRAM_TOKEN", "TELEGRAM_BOT_TOKEN",
                    # Providers and model knobs: tests use only values from the code.
                    "MUNITO_BASE_URL", "CLOUDFLARE_AI_BASE_URL", "CLOUDFLARE_IMAGE_MODEL",
                    "CLOUDFLARE_EDIT_MODEL", "POLLINATIONS_IMAGE_MODEL", "IMAGE_APP_REFERRER",
                    "SPACE_HOST", "SPACE_ID", "SPACE_REPO_NAME", "SPACE_AUTHOR_NAME",
                    # Limits and flags: some checks compare default values.
                    "GEMINI_DAILY_LIMITS", "SEARCH_API_DAILY_LIMIT", "SEARCH_API_USER_DAILY_LIMIT",
                    "SEARCH_API_MONTHLY_LIMIT", "WEB_SEARCH_AGENT_MAX_RESULTS", "READ_PAGE_AUTO",
                    "DEV_TRACE_SALT", "YOUTUBE_DAILY_LIMIT", "YOUTUBE_USER_DAILY_LIMIT",
                    "MODEL_QUARANTINE_BAD_LIMIT", "QUARANTINE_WINDOW_SEC", "READ_PAGE_ENABLED",
                    "READ_PAGE_DAILY_LIMIT", "READ_PAGE_USER_DAILY_LIMIT", "READ_PAGE_MAX_CHARS",
                    "READ_PAGE_MAX_PER_TURN", "READ_PAGE_TIMEOUT_SEC", "WEB_SEARCH_ENABLED",
                    "WEB_SEARCH_MAX_RESULTS", "WEB_SEARCH_FACT_APIS", "WEB_SEARCH_TIMEOUT_SEC",
                    "AGENT_TURN_ENABLED", "GEMINI_AGENT_TURN_ENABLED", "AGENT_MAX_SEARCHES",
                    "EFFORT_AUTO", "STOP_COMMAND_ENABLED", "ADMIN_SECRET_SEED", "LOG_LEVEL",
                    # Headless harness controls: the suite must not inherit a developer shell.
                    "LUMEN_HEADLESS", "LUMEN_HEADLESS_HOST", "LUMEN_HEADLESS_PORT",
                    "HEADLESS_SERVER_URL", "HEADLESS_RUNNER", "HEADLESS_KEEP_RUN_DIR"):
    os.environ.pop(_import_env, None)

import copy
import pathlib
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock

# Round 13 (test-infra panel): the loader in bot.py skips already-set names, so variables unset
# above are restored by it from the local .env (invisible in a checkout without .env). For
# import time, we block exactly .env reading: no values are read or printed,
# tests stay on code values rather than the developer's environment (review 30.11.2026).
_real_path_exists = pathlib.Path.exists


def _no_dotenv(self, *args, **kwargs):
    return False if self.name == ".env" else _real_path_exists(self, *args, **kwargs)


pathlib.Path.exists = _no_dotenv
try:
    import bot
finally:
    pathlib.Path.exists = _real_path_exists
# Production always shows Stop; the shared suite must not get extra
# control messages; separate tests enable them.
bot.STOP_BUTTON_ENABLED = False
from lumen import limits as lumen_limits
from lumen import router_config as lumen_router_config
from lumen import transport_calls as lumen_transport
from lumen import sending as lumen_rich
from lumen import quotas as lumen_quotas
from lumen import chat_state as lumen_chat_state
from lumen import streaming as lumen_streaming
from lumen import transport_calls as lumen_transport_calls
from lumen import commands as lumen_commands
from lumen.app_context import APP


@pytest.fixture(autouse=True)
def _bot_global_state_guard():
    """Snapshot the most frequently manually saved bot.py module globals before
    each test and restore them afterward (technical debt audit, August 2026).
    Model quarantine (lumen_router_config._QUARANTINE) is also cleared: empty
    test answers legitimately increment the counter; without a reset, the same fake
    ID would enter quarantine after three tests and start filtering routes.

    Dozens of tests in test_bot_*.py manually saved/restored
    lumen_chat_state.chat_state/lumen_quotas.GLOBAL_QUOTA/APP.client/APP.bot in try/finally — workable, but
    repetitive boilerplate and a potential source of subtle leakage between tests
    as the suite grows (a forgotten finally silently \"poisons\" subsequent tests).
    This is an ADDITIONAL safety net, not a replacement — existing tests with their
    own manual cleanup continue to work exactly as before (double restoration is
    harmless); new tests may rely only on this fixture and omit their own
    try/finally for these four globals.

    Tests restore other module state (TELEGRAM_API_BASE_URL, etc.)
    themselves; the snapshot is extended only for confirmed leaks."""
    import bot as _bot_module
    import lumen.chat_state as _chat_state_module
    import lumen.commands as _commands_module
    import lumen.typing_pace as _pace_module
    chat_state_snapshot = copy.deepcopy(lumen_chat_state.chat_state)
    quota_snapshot = copy.deepcopy(lumen_quotas.GLOBAL_QUOTA)
    migration_pending_snapshot = set(_chat_state_module._legacy_migration_pending_ids)
    deleting_snapshot = set(_chat_state_module._deleting_chat_ids)
    recreated_snapshot = set(_chat_state_module._recreated_chat_ids)
    index_extra_snapshot = set(_chat_state_module._index_extra_ids)
    unindexed_snapshot = set(_chat_state_module._unindexed_chat_ids)
    quarantine_snapshot = copy.deepcopy(lumen_router_config._QUARANTINE)
    dirty_snapshot = set(_chat_state_module._dirty_chat_ids)
    settings_rate_snapshot = copy.deepcopy(lumen_limits.settings_rate_limits)
    settings_view_snapshot = copy.deepcopy(lumen_limits.settings_view_rate_limits)
    # The "state not loaded" flags survive the test and silently suppress quota and
    # chat snapshot writes in subsequent tests (round 9, test critic).
    state_failed_snapshot = _chat_state_module._state_load_failed
    quota_failed_snapshot = _chat_state_module._quota_load_failed
    unloaded_snapshot = set(_chat_state_module._chat_snapshot_unloaded)
    index_dirty_snapshot = _chat_state_module._index_dirty
    index_generation_snapshot = _chat_state_module._index_generation
    quota_dirty_snapshot = _chat_state_module._quota_dirty
    quota_generation_snapshot = _chat_state_module._quota_generation
    flush_failure_count_snapshot = _chat_state_module._flush_failure_count
    flush_failure_logged_snapshot = _chat_state_module._flush_failure_logged_at
    flush_failure_warned_snapshot = _chat_state_module._flush_failure_warned
    quota_snapshot_missing = lumen_quotas._quota_snapshot_missing
    consent_pending_snapshot = set(_chat_state_module._consent_save_pending)
    client_snapshot = APP.client
    bot_snapshot = APP.bot
    # In-flight generation and the proxy switch live outside the chat snapshot: the remaining uid
    # blocked the next test with "already in flight," while tripped down_until
    # turned photo sending into None (review 10.11.2026 mutant run).
    inflight_snapshot = set(_commands_module._draw_inflight)
    speed_ema_snapshot = dict(_pace_module._speed_ema)
    # Round 10 (critic F2): these fields live outside chat_state and silently persisted into the next test —
    # the replacement generation blocked a repeat replacement, the semaphore drifted to a closed loop,
    # and the image reserve carried the deduction between tests.
    import lumen.quotas as _quotas_module
    replacement_gen_snapshot = dict(_chat_state_module._replacement_generations)
    journal_deletion_snapshot = set(_chat_state_module._journal_deletion_ids)
    last_storage_write_snapshot = _chat_state_module._LAST_STORAGE_WRITE_TS
    image_semaphores_snapshot = dict(_commands_module._image_semaphores)
    pending_image_snapshot = _quotas_module._pending_image_neurons
    breaker_snapshot = dict(lumen_transport_calls._tg_proxy_breaker.__dict__)
    # Confirmed R7-12 leaks: stop flags and lock counters are visible to a third
    # to the test, chat locks are bound to a closed loop, webhook deduplication swallows
    # update_id from another file, and a forgotten aiohttp session emits Unclosed
    # client session for the entire suite (review 17.11.2026).
    import lumen.admin as _admin_module
    stream_stops_snapshot = dict(lumen_streaming._STREAM_STOPS)
    lock_waiters_snapshot = dict(_bot_module._chat_lock_waiters)
    bg_waiters_snapshot = dict(_bot_module._chat_lock_background_waiters)
    chat_locks_snapshot = dict(APP.chat_locks)
    seen_ids_snapshot = list(_admin_module._seen_update_ids)
    update_tasks_snapshot = set(_admin_module._inflight_update_tasks)
    seen_set_snapshot = set(_admin_module._seen_update_id_set)
    http_session_snapshot = APP.http_session
    # Round 14 (test-infra panel, F5): typing-edit windows, speed EMA, replacement publication flags,
    # search counters, the track-metadata cache, and the translation memo live outside chat_state and carried into
    # the next test (review 30.11.2026).
    import lumen.model_speed as _speed_module
    import lumen.search as _search_module
    import lumen.tiktok as _tiktok_module
    pace_gate_ts_snapshot = dict(_pace_module._edit_gate_ts)
    pace_gate_interval_snapshot = dict(_pace_module._edit_gate_interval)
    latency_ema_snapshot = dict(_speed_module._latency_ema)
    ambiguous_clears_snapshot = dict(_chat_state_module._replacement_ambiguous_clears)
    publication_dirty_snapshot = set(_chat_state_module._replacement_publication_dirty)
    flush_semaphore_snapshot = _chat_state_module._state_flush_semaphore
    pending_picks_snapshot = {k: dict(v) for k, v in lumen_limits._pending_picks.items()}
    search_user_calls_snapshot = dict(_search_module._search_api_user_calls)
    reference_cache_snapshot = dict(_search_module._reference_cache)
    budget_warning_snapshot = _search_module._budget_warning_logged
    dsp_track_snapshot = dict(_tiktok_module._DSP_TRACK_CACHE)
    reserve_translate_snapshot = dict(_commands_module._reserve_translate_memo)
    # Round 15 (test-infra panel): media semaphores stayed on a closed loop, and the cache of read
    # pages, deletion tombstones, created-during-outage flags, and webhook failure counter
    # carried into the next test (review 30.11.2026). _inflight_tasks is not included in the snapshot: resetting
    # live tasks would bypass draining at test teardown.
    import lumen.read_page as _read_module
    media_semaphores_snapshot = dict(_bot_module._media_semaphores)
    user_reads_snapshot = dict(_read_module._USER_READS)
    deleted_chat_ids_snapshot = set(_chat_state_module._deleted_chat_ids)
    created_during_outage_snapshot = set(_chat_state_module._created_during_outage)
    webhook_denied_snapshot = _admin_module._webhook_denied_count
    webhook_denied_last_snapshot = _admin_module._webhook_denied_last_log
    import lumen.devtrace as _devtrace_module
    writer_ts_snapshot = (_devtrace_module._last_written_ts, _devtrace_module._last_written_path,
                          _devtrace_module._defer_log_last_ts, _devtrace_module._clock_anomaly_last_ts,
                          _devtrace_module._cursor_ahead_last_ts, _devtrace_module._last_write_error_log_ts,
                          _devtrace_module._holdback_last_ts, _devtrace_module._secrets_cache,
                          _devtrace_module._secrets_cache_at, _devtrace_module._secrets_cache_getter)
    yield
    _bot_module._media_semaphores.clear()
    _bot_module._media_semaphores.update(media_semaphores_snapshot)
    _read_module._USER_READS.clear()
    _read_module._USER_READS.update(user_reads_snapshot)
    _chat_state_module._deleted_chat_ids.clear()
    _chat_state_module._deleted_chat_ids.update(deleted_chat_ids_snapshot)
    _chat_state_module._created_during_outage.clear()
    _chat_state_module._created_during_outage.update(created_during_outage_snapshot)
    _admin_module._webhook_denied_count = webhook_denied_snapshot
    _admin_module._webhook_denied_last_log = webhook_denied_last_snapshot
    (_devtrace_module._last_written_ts, _devtrace_module._last_written_path,
     _devtrace_module._defer_log_last_ts, _devtrace_module._clock_anomaly_last_ts,
     _devtrace_module._cursor_ahead_last_ts, _devtrace_module._last_write_error_log_ts,
     _devtrace_module._holdback_last_ts, _devtrace_module._secrets_cache,
     _devtrace_module._secrets_cache_at, _devtrace_module._secrets_cache_getter) = writer_ts_snapshot
    _pace_module._edit_gate_ts.clear()
    _pace_module._edit_gate_ts.update(pace_gate_ts_snapshot)
    _pace_module._edit_gate_interval.clear()
    _pace_module._edit_gate_interval.update(pace_gate_interval_snapshot)
    _speed_module._latency_ema.clear()
    _speed_module._latency_ema.update(latency_ema_snapshot)
    _chat_state_module._replacement_ambiguous_clears.clear()
    _chat_state_module._replacement_ambiguous_clears.update(ambiguous_clears_snapshot)
    _chat_state_module._replacement_publication_dirty.clear()
    _chat_state_module._replacement_publication_dirty.update(publication_dirty_snapshot)
    _chat_state_module._state_flush_semaphore = flush_semaphore_snapshot
    lumen_limits._pending_picks.clear()
    lumen_limits._pending_picks.update(pending_picks_snapshot)
    lumen_limits.settings_rate_limits.clear()
    lumen_limits.settings_rate_limits.update(settings_rate_snapshot)
    lumen_limits.settings_view_rate_limits.clear()
    lumen_limits.settings_view_rate_limits.update(settings_view_snapshot)
    _search_module._search_api_user_calls.clear()
    _search_module._search_api_user_calls.update(search_user_calls_snapshot)
    _search_module._reference_cache.clear()
    _search_module._reference_cache.update(reference_cache_snapshot)
    _search_module._budget_warning_logged = budget_warning_snapshot
    _tiktok_module._DSP_TRACK_CACHE.clear()
    _tiktok_module._DSP_TRACK_CACHE.update(dsp_track_snapshot)
    _commands_module._reserve_translate_memo.clear()
    _commands_module._reserve_translate_memo.update(reserve_translate_snapshot)
    lumen_chat_state.chat_state.clear()
    lumen_chat_state.chat_state.update(chat_state_snapshot)
    lumen_quotas.GLOBAL_QUOTA.clear()
    lumen_quotas.GLOBAL_QUOTA.update(quota_snapshot)
    _chat_state_module._legacy_migration_pending_ids.clear()
    _chat_state_module._legacy_migration_pending_ids.update(migration_pending_snapshot)
    _chat_state_module._deleting_chat_ids.clear()
    _chat_state_module._deleting_chat_ids.update(deleting_snapshot)
    _chat_state_module._recreated_chat_ids.clear()
    _chat_state_module._recreated_chat_ids.update(recreated_snapshot)
    _chat_state_module._index_extra_ids.clear()
    _chat_state_module._index_extra_ids.update(index_extra_snapshot)
    _chat_state_module._unindexed_chat_ids.clear()
    _chat_state_module._unindexed_chat_ids.update(unindexed_snapshot)
    _chat_state_module._state_load_failed = state_failed_snapshot
    _chat_state_module._quota_load_failed = quota_failed_snapshot
    _chat_state_module._chat_snapshot_unloaded.clear()
    _chat_state_module._chat_snapshot_unloaded.update(unloaded_snapshot)
    lumen_router_config._QUARANTINE.clear()
    lumen_router_config._QUARANTINE.update(quarantine_snapshot)
    _chat_state_module._dirty_chat_ids.clear()
    _chat_state_module._dirty_chat_ids.update(dirty_snapshot)
    _chat_state_module._index_dirty = index_dirty_snapshot
    _chat_state_module._index_generation = index_generation_snapshot
    _chat_state_module._quota_dirty = quota_dirty_snapshot
    _chat_state_module._quota_generation = quota_generation_snapshot
    lumen_quotas._quota_snapshot_missing = quota_snapshot_missing
    _chat_state_module._consent_save_pending.clear()
    _chat_state_module._consent_save_pending.update(consent_pending_snapshot)
    APP.client = client_snapshot
    APP.bot = bot_snapshot
    _commands_module._draw_inflight.clear()
    _commands_module._draw_inflight.update(inflight_snapshot)
    _pace_module._speed_ema.clear()
    _pace_module._speed_ema.update(speed_ema_snapshot)
    _chat_state_module._replacement_generations.clear()
    _chat_state_module._replacement_generations.update(replacement_gen_snapshot)
    _chat_state_module._journal_deletion_ids.clear()
    _chat_state_module._journal_deletion_ids.update(journal_deletion_snapshot)
    _chat_state_module._LAST_STORAGE_WRITE_TS = last_storage_write_snapshot
    _chat_state_module._flush_failure_count = flush_failure_count_snapshot
    _chat_state_module._flush_failure_logged_at = flush_failure_logged_snapshot
    _chat_state_module._flush_failure_warned = flush_failure_warned_snapshot
    # Semaphores from a foreign loop do not survive the test: we keep only snapshot entries (like _chat_locks).
    _commands_module._image_semaphores.clear()
    _commands_module._image_semaphores.update(image_semaphores_snapshot)
    _quotas_module._pending_image_neurons = pending_image_snapshot
    lumen_transport_calls._tg_proxy_breaker.__dict__.clear()
    lumen_transport_calls._tg_proxy_breaker.__dict__.update(breaker_snapshot)
    lumen_streaming._STREAM_STOPS.clear()
    lumen_streaming._STREAM_STOPS.update(stream_stops_snapshot)
    _bot_module._chat_lock_waiters.clear()
    _bot_module._chat_lock_waiters.update(lock_waiters_snapshot)
    _bot_module._chat_lock_background_waiters.clear()
    _bot_module._chat_lock_background_waiters.update(bg_waiters_snapshot)
    # Locks created by a test on a closed asyncio.run loop cannot survive the test:
    # keep only snapshot entries; discard the others (including locked-state leaks).
    APP.chat_locks.clear()
    APP.chat_locks.update(chat_locks_snapshot)
    _admin_module._inflight_update_tasks.clear()
    _admin_module._inflight_update_tasks.update(update_tasks_snapshot)
    _admin_module._seen_update_ids.clear()
    _admin_module._seen_update_ids.extend(seen_ids_snapshot)
    _admin_module._seen_update_id_set.clear()
    _admin_module._seen_update_id_set.update(seen_set_snapshot)
    if APP.http_session is not http_session_snapshot:
        leaked = APP.http_session
        try:
            if leaked is not None:
                # aiogram AiohttpSession and aiohttp>=3.14 ClientSession.close() are coroutines;
                # in synchronous teardown, close the nested session in a fresh loop (the source
                # Unclosed client session; verified on aiohttp 3.14.5).
                inner = leaked if hasattr(leaked, "closed") else getattr(leaked, "_session", None)
                if inner is not None and not inner.closed:
                    closed = inner.close()
                    if hasattr(closed, "__await__"):
                        asyncio.run(closed)
        finally:
            # Even if closing raises, return the reference to the snapshot; otherwise a leaked
            # the session becomes the "baseline" for all subsequent guard snapshots (review 17.11.2026).
            APP.http_session = http_session_snapshot


@pytest.fixture(autouse=True)
def _offline_network_guard(monkeypatch):
    """Reject external DNS and connects while keeping explicit test seams intact."""
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_sock_connect = asyncio.BaseEventLoop.sock_connect
    proactor_loop = getattr(asyncio, "ProactorEventLoop", None)
    real_proactor_sock_connect = (
        proactor_loop.sock_connect if proactor_loop is not None else None
    )

    def _blocked_dns(host, port=None, *args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "External DNS is disabled in tests")

    def _check_connect(sock, address):
        family = sock.family
        if family == getattr(socket, "AF_UNIX", None):
            return
        if family not in (socket.AF_INET, socket.AF_INET6):
            raise OSError("External network access is disabled in tests")
        host = address[0] if isinstance(address, tuple) and address else None
        try:
            allowed = ipaddress.ip_address(host).is_loopback
        except ValueError:
            allowed = False
        if not allowed:
            raise OSError("External network access is disabled in tests")

    def _connect(sock, address):
        _check_connect(sock, address)
        return real_connect(sock, address)

    def _connect_ex(sock, address):
        try:
            _check_connect(sock, address)
        except OSError as exc:
            return exc.errno or errno.EACCES
        return real_connect_ex(sock, address)

    def _sock_connect(loop, sock, address):
        _check_connect(sock, address)
        return real_sock_connect(loop, sock, address)

    def _proactor_sock_connect(loop, sock, address):
        _check_connect(sock, address)
        return real_proactor_sock_connect(loop, sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", _blocked_dns)
    monkeypatch.setattr(socket, "gethostbyname", _blocked_dns)
    monkeypatch.setattr(socket, "gethostbyname_ex", _blocked_dns)
    monkeypatch.setattr(socket, "gethostbyaddr", _blocked_dns)
    monkeypatch.setattr(socket, "getnameinfo", _blocked_dns)
    monkeypatch.setattr(asyncio.BaseEventLoop, "sock_connect", _sock_connect)
    if proactor_loop is not None:
        monkeypatch.setattr(proactor_loop, "sock_connect", _proactor_sock_connect)
    monkeypatch.setattr(socket.socket, "connect", _connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _connect_ex)


@pytest.fixture(autouse=True)
def _instant_typing_pace():
    """Streaming now artificially paces out the remainder of text already received but not
    yet displayed (see STREAM_TYPING_*/_run_streaming_reply in bot.py and
    lumen_typing_pace.py): several await bot._typing_sleep(...) calls between message
    edits make it look like live typing. Tests do not need real waits, which would
    noticeably slow the entire suite for no benefit: bot._typing_sleep exists as a
    patch point (the same pattern as lumen_transport._get_http_session/bot._openrouter_stream_pieces
    and others elsewhere). Here it is unconditionally patched to a no-op for EVERY
    test, not just those that explicitly test streaming.
    """
    import bot as _bot_module
    original_typing_sleep = _bot_module._typing_sleep

    async def _instant_sleep(_seconds: float) -> None:
        return None

    _bot_module._typing_sleep = _instant_sleep
    yield
    _bot_module._typing_sleep = original_typing_sleep


@pytest.fixture(autouse=True)
def _instant_startup_read_retry():
    """The startup load retries a transient storage read with a real backoff (0.5 s, 2 s).
    Tests that script a failing read would otherwise pay that wait on every attempt."""
    original_sleep = lumen_chat_state._startup_retry_sleep
    lumen_chat_state._startup_retry_sleep = lambda _seconds: None
    yield
    lumen_chat_state._startup_retry_sleep = original_sleep


@pytest.fixture(autouse=True)
def _instant_tikwm_throttle():
    """The same technique and reason as _instant_typing_pace above, but for throttling TikWM API requests (see _tikwm_throttle/_fetch_tikwm_media_data in lumen_tiktok.py, added while debugging TikWM 403 errors on August 11, 2026). _tikwm_last_request_ts persists for the whole process; without a reset between tests, accumulated state would make EVERY subsequent TikTok test actually wait up to _TIKWM_MIN_INTERVAL_SEC seconds to no benefit."""
    import lumen.tiktok as _tiktok_module
    original_sleep = _tiktok_module._sleep
    original_last_ts = _tiktok_module._tikwm_last_request_ts
    original_dsp_last_ts = _tiktok_module._dsp_last_request_ts

    async def _instant_sleep(_seconds: float) -> None:
        return None

    _tiktok_module._sleep = _instant_sleep
    _tiktok_module._tikwm_last_request_ts = None
    _tiktok_module._dsp_last_request_ts = None
    yield
    _tiktok_module._sleep = original_sleep
    _tiktok_module._tikwm_last_request_ts = original_last_ts
    _tiktok_module._dsp_last_request_ts = original_dsp_last_ts


@pytest.fixture
def rate_guard_setup(monkeypatch):
    def _setup():
        monkeypatch.setattr(lumen_limits, "user_rate_limits", {})
        monkeypatch.setattr(lumen_limits, "RATE_LIMIT_MAX_REQUESTS", 2)
        monkeypatch.setattr(lumen_chat_state, "get_state", lambda chat_id: {})
        monkeypatch.setattr(lumen_rich, "is_guest_message", lambda message: False)
        monkeypatch.setattr(bot, "message_mentions_bot", lambda message: False)
        monkeypatch.setattr(lumen_rich, "_safe_reply", AsyncMock())
        monkeypatch.setattr(lumen_transport, "_tg_call", AsyncMock())
        monkeypatch.setattr(lumen_commands, "inline_draw", AsyncMock())
        monkeypatch.setattr(lumen_commands, "inline_tts", AsyncMock())
        return SimpleNamespace(
            # a real Telegram message has message_id: without it, tests of the response
            # paths failed with AttributeError instead of the behavior under test (review 30.11.2026).
            text="", caption=None, chat=SimpleNamespace(id=123, type=bot.ChatType.PRIVATE),
            from_user=SimpleNamespace(id=456), reply=AsyncMock(), reply_to_message=None,
            message_id=777,
        )
    return _setup


@pytest.fixture(autouse=True)
def _restore_environment():
    """Test environment does not carry over to the next one.

    Runtime reads of os.environ (29 names outside the import list) left another test's
    values for the whole run, and the result depended on file order (review 30.11.2026,
    test-infra panel)."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture(autouse=True)
def _settled_quota_day():
    """Quota day is settled before the test and restored after.

    Without this, /stats counters and user_daily records that ended up in GLOBAL_QUOTA at
    quota_day=None were silently zeroed by the first rollover, and some tests depended on
    file launch order (review 30.11.2026, V2)."""
    import lumen.quotas as lq
    missing = object()
    keys = ("quota_day", "stats", "user_daily")
    # stats/user_daily mutate in place: a saved reference would return the same mutated
    # dictionary, and isolation would rely only on _bot_global_state_guard (round 9, critic F).
    saved = {key: copy.deepcopy(lumen_quotas.GLOBAL_QUOTA[key]) if key in lumen_quotas.GLOBAL_QUOTA else missing
             for key in keys}
    import lumen.chat_state as lcs
    # getattr: the fixture need not fail wholesale because of a renamed field
    # (review 30.11.2026, round 8).
    saved_throttle = (getattr(lq, "_last_quota_check_monotonic", missing),
                      getattr(lq, "_quota_rollover_due_mono", missing))
    # Day rollover marks the quota dirty: without restoration these two fields drifted
    # upward on every test.
    saved_flush = (lcs._quota_dirty, lcs._quota_generation)
    if lumen_quotas.GLOBAL_QUOTA.get("quota_day") is None:
        lumen_quotas._reset_quota_if_new_day(force=True)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is missing:
                lumen_quotas.GLOBAL_QUOTA.pop(key, None)
            else:
                lumen_quotas.GLOBAL_QUOTA[key] = value
        # We do not recreate a missing field: None in _quota_rollover_due_mono disables
        # rollover throttling for all subsequent tests (round 9, critic F).
        for name, value in zip(("_last_quota_check_monotonic", "_quota_rollover_due_mono"),
                               saved_throttle):
            if value is missing:
                if hasattr(lq, name):
                    delattr(lq, name)
            else:
                setattr(lq, name, value)
        lcs._quota_dirty, lcs._quota_generation = saved_flush


@pytest.fixture(autouse=True)
def _fresh_tiktok_semaphores():
    """Recreate TikTok's semaphores per test because reused semaphores remain bound to the first event loop and fail on the next asyncio.run (review 17.11.2026)."""
    import asyncio as _asyncio
    original_probe = bot._tiktok_probe_semaphore
    original_download = bot._tiktok_slide_download_semaphore
    bot._tiktok_probe_semaphore = _asyncio.Semaphore(bot.TIKTOK_VIDEO_SLIDE_PROBE_CONCURRENCY)
    bot._tiktok_slide_download_semaphore = _asyncio.Semaphore(bot.TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY)
    yield
    bot._tiktok_probe_semaphore = original_probe
    bot._tiktok_slide_download_semaphore = original_download
