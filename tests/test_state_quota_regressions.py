"""State protection, quota recovery, routing and /tts regressions from the 17.11.2026 review.

Each test fails on the code before the corresponding fix and passes after it.
"""
import asyncio
import copy
import json
import math
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import lumen.chat_state as lcs
from lumen import commands as lumen_commands
from lumen import errors as lumen_errors
from lumen import images as lumen_images
from lumen import model_speed as lumen_model_speed
import lumen.quotas as lq
from lumen import router_config as lumen_router_config
from lumen import route_execution as lumen_routes
import lumen.state_storage as lss
from lumen import status as lumen_status
import pytest
from tests.bot_test_helpers import _FakeIncomingMessage
from lumen import limits as lumen_limits
from lumen import config as lumen_config
from lumen import transport_calls as lumen_transport
from lumen import sending as lumen_rich
from lumen import quotas as lumen_quotas
from lumen import chat_state as lumen_chat_state
from lumen import state_storage as lumen_state_storage
from lumen import transport_calls as lumen_transport_calls
from lumen import streaming as lumen_streaming
from lumen import tiktok as lumen_tiktok
from lumen import message_core as lumen_message_core
from lumen.app_context import APP
from lumen import tiktok_flow as lumen_tiktok_flow


@pytest.fixture(autouse=True)
def _isolate_global_state():
    """Each test in this file leaves quotas, chats, and flags as they were; otherwise, the
    next file in the suite sees a reduced quota and dirty queues (adversarial pass)."""
    saved_quota = copy.deepcopy(lumen_quotas.GLOBAL_QUOTA)
    saved_chats = dict(lumen_chat_state.chat_state)
    yield
    lumen_quotas.GLOBAL_QUOTA.clear()
    lumen_quotas.GLOBAL_QUOTA.update(saved_quota)
    lumen_chat_state.chat_state.clear()
    lumen_chat_state.chat_state.update(saved_chats)
    lcs._state_load_failed = False
    lcs._quota_load_failed = False
    lcs._dirty_chat_ids.clear()
    lcs._index_dirty = False
    lcs._quota_dirty = False
    lcs._pending_chat_deletions.clear()
    lcs._chat_snapshot_unloaded.clear()
    lcs._index_retry_last_ts = 0.0
    lcs._index_extra_ids.clear()
    lcs._deleted_chat_ids.clear()
    lq._quota_retry_last_ts = 0.0
    lumen_model_speed._latency_ema.clear()


def _reset_state_flags():
    lcs._state_load_failed = False
    lcs._quota_load_failed = False
    lcs._pending_chat_deletions.clear()
    lcs._chat_snapshot_unloaded.clear()
    lcs._dirty_chat_ids.clear()
    lcs._index_dirty = False
    lcs._quota_dirty = False


# ── F-031: chat memory is not lost in the non-streaming Munito loop ──


def test_chat_completion_chain_keeps_memory_in_system_message():
    # Memory must survive EVERY attempt: rewriting system happened on every model.
    chat_id = 998301
    state = lumen_chat_state.get_state(chat_id)
    state["memory_summary"] = "MEMFACT-7731: любит чай"
    payloads = []

    async def fake_request(payload, deadline):
        payloads.append(payload)
        if payload["model"] == "probe/mem-first":
            raise lumen_routes.MunitoAPIError("HTTP 503 no free capacity", status_code=503)
        return {"choices": [{"message": {"content": "ok"}}]}

    try:
        answer, _ = asyncio.run(lumen_routes._chat_completion_chain(
            [{"role": "system", "content": "base"}, {"role": "user", "content": "hi"}],
            ["probe/mem-first", "probe/mem-model"], "probe/mem-first",
            request_fn=fake_request, provider="munito", chat_id=chat_id,
        ))
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)
    assert answer == "ok" and len(payloads) == 2
    for payload in payloads:
        system = payload["messages"][0]["content"]
        assert "MEMFACT-7731" in system, "память теряется на одной из попыток"
        assert len(system) > 500, "базовый промпт подменён пустотой"


# ── F-032: reordering by speed does not break the head of the search chain ──


def test_search_chain_keeps_grounded_head_after_speed_reorder():
    lumen_model_speed._latency_ema.clear()
    try:
        lumen_model_speed.record_response(
            lumen_model_speed.speed_key("gemini", "gemini-2.5-flash"), total_sec=90.0)
        speeds = {
            "gemini-3.8-flash": 10.0, "gemini-3.5-flash-lite": 2.0,
            "gemini-3.1-flash-lite": 6.0, "gemini-3.7-flash": 8.0,
            "gemini-3.6-flash": 9.0, "gemini-3.5-flash": 5.0,
            "gemini-3-flash-preview": 7.0,
        }
        for model, speed in speeds.items():
            lumen_model_speed.record_response(
                lumen_model_speed.speed_key("gemini", model), total_sec=speed)
        route = [("gemini", m) for m in lumen_router_config.GEMINI_SEARCH_CHAIN]
        ordered = lumen_routes._reorder_route_by_speed(route, preserve_grounded_head=True)
        head = ordered[0][1]
        assert lumen_router_config.GEMINI_MODELS.get(head, {}).get("search_grounding") is True, (
            f"голова search-цепочки {head} без search grounding")
        # Speed sorting is not disabled: the fastest non-group model is first.
        non_grounded = [
            m for _, m in ordered
            if not lumen_router_config.GEMINI_MODELS.get(m, {}).get("search_grounding", True)
        ]
        assert non_grounded[0] == "gemini-3.5-flash-lite"
    finally:
        lumen_model_speed._latency_ema.clear()


# F-033: one request's HTTP 400 does not disable the model for everyone.


def test_chat_completion_chain_does_not_cool_down_on_400():
    async def boom_400(payload, deadline):
        raise lumen_routes.MunitoAPIError("HTTP 400 invalid argument: image too large", status_code=400)

    model = "probe/bad-request"
    provider = "munito"
    lumen_quotas.GLOBAL_QUOTA.setdefault(provider, {}).pop(model, None)
    try:
        with pytest.raises(lumen_routes.MunitoAPIError):
            asyncio.run(lumen_routes._chat_completion_chain(
                [{"role": "system", "content": ""}, {"role": "user", "content": "hi"}],
                [model], model, request_fn=boom_400, provider=provider,
            ))
        entry = lumen_quotas.GLOBAL_QUOTA.get(provider, {}).get(model) or {}
        assert entry.get("cooldown_until") is None, (
            "детерминированный 400 не должен ставить глобальную остывку")
    finally:
        lumen_quotas.GLOBAL_QUOTA.get(provider, {}).pop(model, None)


# ── F-039: a flush does not delete deleted histories of frozen chats ──


def test_flush_skips_deletes_of_frozen_and_failed_state():
    ok_chat, frozen_chat = 998311, 998312
    deleted = []
    _reset_state_flags()
    lcs._pending_chat_deletions.update({ok_chat, frozen_chat})
    lcs._chat_snapshot_unloaded.add(frozen_chat)

    def fake_delete(cid, *, generation=None, order=None):
        deleted.append(cid)
        return True

    try:
        with patch("lumen.chat_state._delete_chat_storage", side_effect=fake_delete), \
             patch("lumen.chat_state._save_chat_index_payload"), patch("lumen.chat_state._save_quota_payload"):
            asyncio.run(lumen_chat_state._flush_dirty_state_once())
        assert frozen_chat not in deleted, "снимок не прочитан — удалённую копию не трогаем"
        assert frozen_chat in lcs._pending_chat_deletions, "id остаётся в очереди до загрузки"
        assert ok_chat in deleted, "обычное удаление не должно блокироваться"

        deleted.clear()
        lcs._pending_chat_deletions.update({ok_chat, frozen_chat})
        lcs._chat_snapshot_unloaded.clear()
        lcs._state_load_failed = True
        with patch("lumen.chat_state._delete_chat_storage", side_effect=fake_delete), \
             patch("lumen.chat_state._save_chat_index_payload"), patch("lumen.chat_state._save_quota_payload"):
            asyncio.run(lumen_chat_state._flush_dirty_state_once())
        assert deleted == [], "при сбое загрузки никакие удаления не выполняются"
        assert {ok_chat, frozen_chat} <= lcs._pending_chat_deletions
    finally:
        _reset_state_flags()


# ── F-042: the fourth lock attempt does not return someone else's lock ──


def test_acquire_chat_lock_never_returns_unregistered_lock(monkeypatch):
    made = []

    def fake_get_chat_lock(chat_id):
        lock = asyncio.Lock()
        made.append(lock)
        return lock  # the registry does not remember it: the generation is always different

    monkeypatch.setattr(lcs, "get_chat_lock", fake_get_chat_lock)

    async def scenario():
        with pytest.raises(asyncio.TimeoutError):
            await lcs.acquire_chat_lock(998321, timeout=0.01)

    asyncio.run(scenario())
    assert len(made) == lcs._CHAT_LOCK_MAX_RETRIES, "ровно три попытки, без четвёртой"


# ── F-043: quota restoration in a flush does not block the event loop ──


def test_flush_quota_recovery_runs_off_event_loop():
    _reset_state_flags()
    lcs._quota_load_failed = True
    lcs._quota_dirty = True
    main_thread = threading.current_thread()
    seen = []

    def fake_recover():
        seen.append(threading.current_thread())
        return False

    try:
        with patch("lumen.chat_state.recover_global_quota", side_effect=fake_recover), \
             patch("lumen.chat_state._save_chat_index_payload"), patch("lumen.chat_state._save_quota_payload"):
            asyncio.run(lumen_chat_state._flush_dirty_state_once())
        assert seen, "восстановление квоты должно вызываться"
        assert seen[0] is not main_thread, "синхронный urllib не должен идти в петле"
    finally:
        _reset_state_flags()


# ── F-045: a zero retry mark does not block the first quota read ──


def test_quota_recovery_first_retry_reads_immediately(monkeypatch):
    lcs._quota_load_failed = True
    lq._quota_retry_last_ts = 0.0
    calls = []

    def fake_load():
        calls.append(1)

    monkeypatch.setattr(lq, "load_global_quota", fake_load)
    monkeypatch.setattr(lq.time, "monotonic", lambda: 5.0)
    try:
        lq.recover_global_quota()
        assert calls == [1], "monotonic()<60 не означает «только что пробовали»"
    finally:
        lcs._quota_load_failed = False
        lq._quota_retry_last_ts = 0.0


# ── F-075: a non-finite Retry-After must not freeze images forever ──


@pytest.mark.parametrize(("raw", "expected"), [
    ("inf", 86400.0), ("1e309", 86400.0), ("-inf", 0.0), ("nan", 0.0),
])
def test_retry_after_is_bounded(raw, expected):
    resp = SimpleNamespace(headers={"Retry-After": raw})
    assert lumen_images._retry_after_sec(resp) == expected


def test_image_rate_limit_cooldown_is_bounded():
    provider = "probe-image"
    lumen_quotas.GLOBAL_QUOTA.setdefault(lq.IMAGE_QUOTA_PROVIDER, {}).pop(provider, None)
    try:
        lq._note_image_rate_limited(provider, retry_after_sec=float("inf"))
        entry = lumen_quotas._quota_entry(lq.IMAGE_QUOTA_PROVIDER, provider)
        until = entry["cooldown_until"]
        assert until is not None and until < float("inf")
        # The lower bound is a normal provider pause; the upper bound is one day.
        assert until >= time.time() + bot.IMAGE_PROVIDER_COOLDOWN_SEC - 1
        assert until <= time.time() + 86400 + 60
    finally:
        lumen_quotas.GLOBAL_QUOTA.get(lq.IMAGE_QUOTA_PROVIDER, {}).pop(provider, None)


# ── F-086: valid non-dict JSON is a load failure, not success ──


@pytest.mark.parametrize("raw", ["null", "[]", "\"text\""])
def test_quota_load_treats_non_dict_payload_as_failure(raw, monkeypatch):
    lcs._quota_load_failed = False
    monkeypatch.setattr(lumen_chat_state, "_storage_read_text", lambda key, path: raw)
    try:
        lq.load_global_quota()
        assert lcs._quota_load_failed is True, "не-словарь нельзя считать прочитанной квотой"
    finally:
        lcs._quota_load_failed = False


# F-087: recovery merges live memory with the deleted snapshot


def test_quota_recovery_sums_live_counters_and_merges_all_providers(monkeypatch):
    today = lumen_state_storage._current_quota_day()
    remote = json.dumps({
        "gemini": {"m1": {"used": 1, "exhausted_at": None, "cooldown_until": None}},
        "image": {"cf": {"used": 3, "neurons": 300.0, "exhausted_at": None, "cooldown_until": None}},
        "user_daily": {
            "777": {"total": 4, "gemini": 0, "tts": 0, "draw": 0, "bonus": 0},
            "998332": {"total": 1, "gemini": 0, "tts": 0, "draw": 0, "bonus": 0},
        },
        "banned_users": {"888": 1}, "quota_day": today,
    })
    lumen_quotas.GLOBAL_QUOTA.clear()
    lumen_quotas.GLOBAL_QUOTA.update({"gemini": {}, "image": {}, "user_daily": {}, "quota_day": today})
    lcs._quota_load_failed = True
    lumen_chat_state._ban_user(998331)
    lumen_chat_state._record_user_daily(998332)
    lumen_chat_state._record_user_daily(998332)
    lumen_quotas._record_quota_usage("gemini", "m1")
    lumen_quotas.GLOBAL_QUOTA["image"]["cf"] = {
        "used": 7, "neurons": 700.0, "exhausted_at": None, "cooldown_until": None,
    }
    lq._quota_retry_last_ts = -1e9
    monkeypatch.setattr(lumen_chat_state, "_storage_read_text", lambda key, path: remote)
    ok = lq.recover_global_quota()
    assert ok is True
    assert lumen_chat_state._is_banned(998331) is True, "бан, поставленный во время сбоя, не теряется"
    assert lumen_chat_state._is_banned(888) is True, "удалённый бан остаётся"
    assert lumen_quotas._user_daily_peek(998332)["total"] == 3, "удалённая единица + две локальные"
    assert lumen_quotas.GLOBAL_QUOTA["user_daily"]["777"]["total"] == 4
    assert lumen_quotas.GLOBAL_QUOTA["gemini"]["m1"]["used"] == 2, "расход сбоя суммируется"
    assert lumen_quotas.GLOBAL_QUOTA["image"]["cf"]["used"] == 10
    assert lumen_quotas.GLOBAL_QUOTA["image"]["cf"]["neurons"] == 1000.0


def test_quota_recovery_keeps_ban_across_midnight(monkeypatch):
    # The day changed during the outage: do not resurrect the counters, but the ban must remain.
    remote = json.dumps({
        "gemini": {}, "user_daily": {}, "banned_users": {}, "quota_day": "2000-01-01",
    })
    lumen_quotas.GLOBAL_QUOTA.update({"quota_day": "2026-11-17"})
    lcs._quota_load_failed = True
    lumen_chat_state._ban_user(998333)
    lq._quota_retry_last_ts = -1e9
    monkeypatch.setattr(lumen_chat_state, "_storage_read_text", lambda key, path: remote)
    assert lq.recover_global_quota() is True
    assert lumen_chat_state._is_banned(998333) is True


# ── F-181: a gateway response without result is a read failure, not "no key" ──


def test_upstash_get_raises_when_gateway_response_has_no_result(monkeypatch):
    monkeypatch.setattr(lss, "_upstash_request", lambda *a, **k: {"error": "bad gateway"})
    with pytest.raises(RuntimeError):
        lss._upstash_get("https://example.invalid", "token", "lumen:chat_index")


def test_upstash_get_missing_key_still_returns_none(monkeypatch):
    monkeypatch.setattr(lss, "_upstash_request", lambda *a, **k: {"result": None})
    assert lss._upstash_get("https://example.invalid", "token", "lumen:chat_index") is None


# ── F-085: cancelling /tts returns the reserved slots ──


def _tts_incoming(chat_id):
    incoming = _FakeIncomingMessage(chat_id)
    incoming.message_id = 1
    return incoming


def _spy_daily_reserve(monkeypatch, calls):
    orig_reserve = lumen_quotas._reserve_user_daily
    orig_refund = lumen_quotas._refund_user_daily

    def reserve(*args, **kwargs):
        calls.append(("res", kwargs.get("total"), kwargs.get("tts")))
        return orig_reserve(*args, **kwargs)

    def refund(*args, **kwargs):
        calls.append(("ref", kwargs.get("total"), kwargs.get("tts")))
        return orig_refund(*args, **kwargs)

    monkeypatch.setattr(lumen_quotas, "_reserve_user_daily", reserve)
    monkeypatch.setattr(lumen_quotas, "_refund_user_daily", refund)


def test_inline_tts_cancel_during_synthesis_refunds_slots(monkeypatch):
    incoming = _tts_incoming(998341)
    uid = lumen_quotas._user_key_for_message(incoming)
    lumen_quotas.GLOBAL_QUOTA["user_daily"] = {}
    lumen_quotas.GLOBAL_QUOTA["quota_day"] = lumen_state_storage._current_quota_day()
    started = asyncio.Event()
    calls = []
    spent = {}
    _spy_daily_reserve(monkeypatch, calls)

    async def hang(chunk):
        spent.update(lumen_quotas._user_daily_peek(uid) or {})
        started.set()
        await asyncio.Event().wait()

    async def scenario():
        task = asyncio.create_task(lumen_commands.inline_tts(incoming, "hello world"))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        entry = lumen_quotas._user_daily_peek(uid)
        assert entry is not None and entry["total"] == 0 and entry["tts"] == 0

    monkeypatch.setattr(lumen_commands, "_synthesize_tts_voice", hang)
    monkeypatch.setattr(lumen_status.StatusMessage, "start_action", AsyncMock(return_value=None))
    asyncio.run(scenario())
    assert spent.get("total") == 1, "резерв обязан реально списываться"
    assert ("res", 1, 1) in calls and ("ref", 1, 1) in calls


def test_inline_tts_cancel_during_status_refunds_slots(monkeypatch):
    incoming = _tts_incoming(998342)
    uid = lumen_quotas._user_key_for_message(incoming)
    lumen_quotas.GLOBAL_QUOTA["user_daily"] = {}
    lumen_quotas.GLOBAL_QUOTA["quota_day"] = lumen_state_storage._current_quota_day()
    started = asyncio.Event()
    calls = []
    _spy_daily_reserve(monkeypatch, calls)

    async def hang_status(*a, **k):
        started.set()
        await asyncio.Event().wait()

    async def scenario():
        task = asyncio.create_task(lumen_commands.inline_tts(incoming, "hello world"))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        entry = lumen_quotas._user_daily_peek(uid)
        assert entry is not None and entry["total"] == 0 and entry["tts"] == 0

    monkeypatch.setattr(lumen_status.StatusMessage, "start_action", hang_status)
    asyncio.run(scenario())
    assert ("res", 1, 1) in calls and ("ref", 1, 1) in calls


# ── F-049: a photo post without downloaded slides refuses rather than sending
# video audio ──


def test_slideshow_with_no_downloaded_slides_refuses_instead_of_sending_audio(monkeypatch):
    from lumen import tiktok as lumen_tiktok

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return None

    sends = []

    class _FakeTgBot:
        async def send_photo(self, **kwargs):
            sends.append("photo")
            return SimpleNamespace()

        async def send_video(self, **kwargs):
            sends.append("video")
            return SimpleNamespace()

        async def send_media_group(self, **kwargs):
            sends.append("group")
            return SimpleNamespace()

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(APP, "bot", _FakeTgBot())
    incoming = _FakeIncomingMessage(998351)
    incoming.message_id = 7
    media_data = {
        "images": ["http://x/0.jpg"],
        "live_images": ["http://x/0.mp4"],
        "play": "http://x/audio.mp3",
    }
    with pytest.raises(lumen_tiktok.TikTokUserFacingError):
        asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(None, media_data, incoming, None, "author", {}))
    assert sends == [], "аудио не должно уходить ни как видео, ни как фото"
    lumen_chat_state.chat_state.pop(998351, None)


# ── F-050: cancellation in the music-step finally block is not swallowed ──


def test_music_cancellation_in_finally_propagates(monkeypatch):
    import lumen.tiktok_flow as ltf

    holder = {}

    async def fake_download(session, url, headers=None, cap_bytes=None):
        holder["loop"].call_soon(holder["task"].cancel)
        return None

    async def hang(session, media_data):
        await asyncio.Event().wait()

    class _Slot:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(bot, "_media_download_slot", lambda: _Slot())
    monkeypatch.setattr(ltf, "_fetch_dsp_track_metadata", hang)
    incoming = _FakeIncomingMessage(998361)
    media = {
        "id": "1",
        "music": "http://x/m.mp3",
        "music_info": {"id": "s1", "title": "T", "author": "A"},
        "author": {"nickname": "N", "unique_id": "u"},
    }

    async def scenario():
        holder["loop"] = asyncio.get_running_loop()
        task = asyncio.create_task(ltf._send_tiktok_music(None, media, incoming, "author", {}))
        holder["task"] = task
        try:
            await task
        except asyncio.CancelledError:
            return True
        return False

    assert asyncio.run(scenario()) is True, "отмена снаружи обязана пройти дальше finally"
    lumen_chat_state.chat_state.pop(998361, None)


# ── F-034: a legitimate short answer of 'None' is not a placeholder ──


@pytest.mark.parametrize("text", ["None", "none", "N/A", "n/a"])
def test_honest_short_answer_is_not_empty_like(text):
    assert lumen_errors._is_empty_like(text) is False


@pytest.mark.parametrize("text", ["Empty response", "no response", "No answer", "   "])
def test_placeholders_are_still_empty_like(text):
    assert lumen_errors._is_empty_like(text) is True


# ── F-037: 402 takes precedence over the word 'quota' in text ──


def test_402_billing_quota_is_paid_not_rate_limit():
    assert lumen_errors._classify_model_error(402, "billing quota exceeded") == "paid"


# ── F-039 (adversarial pass): the shutdown flush does not delete frozen chats ──


def test_shutdown_flush_skips_frozen_chat_deletes():
    ok_chat, frozen_chat = 998371, 998372
    _reset_state_flags()
    lcs._pending_chat_deletions.update({ok_chat, frozen_chat})
    lcs._chat_snapshot_unloaded.add(frozen_chat)
    deleted = []

    def fake_delete(cid, *, generation=None, order=None):
        deleted.append(cid)
        return True

    with patch("lumen.chat_state._delete_chat_storage", side_effect=fake_delete):
        lcs._flush_state_now()
    assert frozen_chat not in deleted
    assert frozen_chat in lcs._pending_chat_deletions
    assert ok_chat in deleted


# ── F-181 (adversarial pass): a download failure itself wakes the index retry ──


def test_flush_retries_index_after_load_failure_without_dirty_flag():
    _reset_state_flags()
    lcs._state_load_failed = True
    lcs._index_dirty = False
    fetched = {4242}
    pending_seen = []
    applied = []
    saved = []

    def fake_fetch(*, migration_pending=None):
        pending_seen.append(migration_pending)
        return set(fetched)

    def fake_apply(ids, pending):
        applied.append((ids, pending))
        return True

    def fake_save(payload, *, generation=None):
        saved.append((payload, generation))
        return True

    with patch.object(lcs, "_fetch_index_ids", side_effect=fake_fetch),          patch.object(lcs, "_apply_recovered_ids", side_effect=fake_apply),          patch.object(lumen_chat_state, "_save_chat_index_payload", side_effect=fake_save):
        asyncio.run(lumen_chat_state._flush_dirty_state_once())
    # R7-16: the full retry contract, not "something was called": exactly one fetch
    # with fresh pending, the same IDs applied to the same pending, the index written
    # once with the current generation (otherwise the snapshot becomes orphaned after restart).
    assert pending_seen == [set()], "ретрай идёт ровно раз со свежим pending-множеством"
    assert len(applied) == 1 and applied[0][0] == fetched, "извлечённые id применяются к индексу"
    assert applied[0][1] is pending_seen[0], "pending из fetch доходит до apply тем же объектом"
    assert len(saved) == 1, "индекс после ретрая пишется ровно один раз"
    assert saved[0][1] == lcs._index_generation, "запись идёт с текущей генерацией индекса"
    json.loads(saved[0][0])
    lcs._state_load_failed = False  # arm it only here; do not carry it further (review 26.11.2026)


# ── F-075 (adversarial pass): Infinity from an old snapshot is cleared ──


def test_loaded_non_finite_cooldown_keeps_write_guard(monkeypatch):
    raw = json.dumps({
        "image": {"cf": {"used": 1, "neurons": 104.2, "exhausted_at": None,
                          "cooldown_until": float("inf")}},
        "quota_day": lumen_state_storage._current_quota_day(),
    })
    local = {"image": {"cf": {"used": 1, "cooldown_until": None}}}
    lcs._quota_load_failed = False
    monkeypatch.setattr(lumen_chat_state, "_storage_read_text", lambda key, path: raw)
    with patch.dict(lumen_quotas.GLOBAL_QUOTA, local, clear=True):
        assert lq.load_global_quota() is False
        assert lcs._quota_load_failed is True
        assert lumen_quotas.GLOBAL_QUOTA == local


# ── F-033 (adversarial pass): 503 and invalid model still cool down ──


@pytest.mark.parametrize(("status", "text"), [
    (503, "model is currently unavailable"),
    (400, "invalid model id"),
    (400, "gemini-9 is not a valid model ID"),
    (400, "model_not_found"),
    (400, "The model `x` has been deprecated"),
    (400, "model `x` is not found for API version v1beta"),
    (400, "unsupported model foo"),
    (400, "model is no longer available"),
    (400, "This model has been shut down"),
])
def test_unavailable_and_invalid_model_still_cool_down(status, text):
    async def boom(payload, deadline):
        raise lumen_routes.MunitoAPIError(f"HTTP {status} {text}", status_code=status)

    model = f"probe/cool-{status}"
    try:
        with pytest.raises(lumen_routes.MunitoAPIError):
            asyncio.run(lumen_routes._chat_completion_chain(
                [{"role": "system", "content": ""}, {"role": "user", "content": "hi"}],
                [model], model, request_fn=boom, provider="munito",
            ))
        assert lumen_quotas.GLOBAL_QUOTA["munito"][model]["cooldown_until"] > time.time()
    finally:
        lumen_quotas.GLOBAL_QUOTA.get("munito", {}).pop(model, None)


# F-032 (adversarial pass): the normal route still removes a slow head.


def test_heavy_route_still_demotes_slow_grounded_head():
    from lumen import model_speed as lumen_model_speed
    lumen_model_speed._latency_ema.clear()
    try:
        lumen_model_speed.record_response(
            lumen_model_speed.speed_key("gemini", "gemini-2.5-flash"), total_sec=18.0)
        lumen_model_speed.record_response(
            lumen_model_speed.speed_key("gemini", "gemini-3.8-flash"), total_sec=2.0)
        route = [("gemini", "gemini-2.5-flash"), ("gemini", "gemini-3.8-flash")]
        ordered = lumen_routes._reorder_route_by_speed(route)  # without pinning the head
        assert ordered[0][1] == "gemini-3.8-flash", "медленная голова тяжёлой цепочки не снята"
    finally:
        lumen_model_speed._latency_ema.clear()


# F-085 (adversarial pass): cancellation during sending returns undelivered chunks.


def test_inline_tts_cancel_during_send_refunds_remaining(monkeypatch):
    incoming = _tts_incoming(998352)
    uid = lumen_quotas._user_key_for_message(incoming)
    lumen_quotas.GLOBAL_QUOTA["user_daily"] = {}
    lumen_quotas.GLOBAL_QUOTA["quota_day"] = lumen_state_storage._current_quota_day()
    started = asyncio.Event()

    async def synth(text):
        return (b"fake-ogg", "speech.ogg", 1)

    async def hang_send(func, **kwargs):
        if "voice" in kwargs:
            started.set()
            await asyncio.Event().wait()
        return None

    async def scenario():
        task = asyncio.create_task(lumen_commands.inline_tts(incoming, "hello world"))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        entry = lumen_quotas._user_daily_peek(uid)
        assert entry is not None and entry["total"] == 0 and entry["tts"] == 0

    monkeypatch.setattr(lumen_commands, "_synthesize_tts_voice", synth)
    monkeypatch.setattr(lumen_transport, "_tg_call", hang_send)
    monkeypatch.setattr(APP, "bot", SimpleNamespace(send_voice=AsyncMock()))
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", AsyncMock())
    monkeypatch.setattr(lumen_status.StatusMessage, "start_action", AsyncMock(return_value=None))
    asyncio.run(scenario())


# F-077: after SOS, do not look for sizes or hold the GIL during entropy generation


def test_jpeg_scan_stops_at_scan_start():
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sos = b"\xff\xda\x00\x0c\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00"
    sof_in_entropy = b"\xff\xc0\x00\x11\x08\x00\x10\x00\x20\x03\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    data = b"\xff\xd8" + app0 + sos + sof_in_entropy + b"\x00" * 64
    assert lumen_images.image_dimensions(data) is None, (
        "SOF после SOS — это энтропия, а не заголовок")


# F-078: editing preserves the new aspect ratio


@pytest.mark.parametrize(("dims", "expected"), [
    ((1248, 832), lumen_images._SIZES["3:2"]),
    ((832, 1248), lumen_images._SIZES["2:3"]),
    ((1344, 576), lumen_images._SIZES["21:9"]),
    ((896, 1120), lumen_images._SIZES["4:5"]),
])
def test_size_for_reference_keeps_supported_proportions(dims, expected):
    assert lumen_images.size_for_reference(dims) == expected


# ── F-036: a budget expired before the first attempt — RouteBudgetExceededError ──


def test_run_route_budget_exhausted_before_first_attempt_raises_budget_error(monkeypatch):
    import time as _time

    async def fake_ask(*args, **kwargs):
        raise AssertionError("модель не должна зваться при истёкшем бюджете")

    monkeypatch.setattr(lumen_routes, "ask_munito_text", fake_ask)
    incoming = _FakeIncomingMessage(998381)
    with pytest.raises(lumen_routes.RouteBudgetExceededError):
        asyncio.run(lumen_routes._run_route(
            998381, "hi", [("munito", "probe/budget")], incoming,
            deadline=_time.monotonic() - 1.0,
        ))
    lumen_chat_state.chat_state.pop(998381, None)


# ── F-039/F-181 (pass #2): a frozen chat is not evicted, and the key is not orphaned ──


def test_prune_keeps_frozen_chat_and_does_not_queue_deletion(monkeypatch):
    _reset_state_flags()
    lcs.chat_state.clear()
    lcs.chat_state[998391] = {"last_activity": 0}
    lcs.chat_state[998392] = {"last_activity": 0}
    lcs._chat_snapshot_unloaded.add(998391)
    monkeypatch.setattr(lcs, "PRUNED_CHAT_TARGET", 1)
    lcs._prune_old_chats()
    assert 998391 in lcs.chat_state, "замороженный чат вытеснен — id выпадет из индекса"
    assert 998392 not in lcs.chat_state
    assert 998391 not in lcs._pending_chat_deletions


def test_shutdown_flush_skips_all_deletes_on_load_failure():
    _reset_state_flags()
    lcs._state_load_failed = True
    lcs._pending_chat_deletions.update({998393, 998394})
    deleted = []

    def fake_delete(cid, *, generation=None, order=None):
        deleted.append(cid)
        return True

    with patch("lumen.chat_state._delete_chat_storage", side_effect=fake_delete):
        lcs._flush_state_now()
    assert deleted == []
    assert {998393, 998394} <= lcs._pending_chat_deletions


# F-087 (pass #2): a key missing from the snapshot is not added to itself


def test_quota_recovery_does_not_double_count_absent_remote_keys(monkeypatch):
    today = lumen_state_storage._current_quota_day()
    remote = json.dumps({
        "gemini": {}, "user_daily": {}, "banned_users": {},
        "stats": {"answers_sent": 500}, "quota_day": today,
    })
    lumen_quotas.GLOBAL_QUOTA.clear()
    lumen_quotas.GLOBAL_QUOTA.update({
        "image": {"cf": {"used": 7, "neurons": 700.0, "exhausted_at": None, "cooldown_until": None}},
        "stats": {"answers_sent": 3},
        "quota_day": today,
    })
    lcs._quota_load_failed = True
    lq._quota_retry_last_ts = -1e9
    monkeypatch.setattr(lumen_chat_state, "_storage_read_text", lambda key, path: remote)
    assert lq.recover_global_quota() is True
    assert lumen_quotas.GLOBAL_QUOTA["image"]["cf"]["used"] == 7, "локальная копия сложилась сама с собой"
    assert lumen_quotas.GLOBAL_QUOTA["image"]["cf"]["neurons"] == 700.0
    assert lumen_quotas.GLOBAL_QUOTA["stats"]["answers_sent"] == 503


def test_quota_load_rejects_infinity_in_user_stats_and_bans(monkeypatch):
    raw = json.dumps({
        "user_daily": {"1": {"total": float("inf")}},
        "stats": {"answers_sent": float("inf"), "model_attempts": 5},
        "banned_users": {"2": float("inf")},
        "quota_day": lumen_state_storage._current_quota_day(),
    })
    local = {"stats": {"model_attempts": 5}, "banned_users": {"2": 7}}
    lcs._quota_load_failed = False
    monkeypatch.setattr(lumen_chat_state, "_storage_read_text", lambda key, path: raw)
    with patch.dict(lumen_quotas.GLOBAL_QUOTA, local, clear=True):
        assert lq.load_global_quota() is False
        assert lcs._quota_load_failed is True
        assert lumen_quotas.GLOBAL_QUOTA == local


# ── F-033 (pass #2): a request error on 400 does not cool down ──


def test_request_specific_400_does_not_cool_the_model():
    async def boom(payload, deadline):
        raise lumen_routes.MunitoAPIError("HTTP 400 File abc does not exist", status_code=400)

    model = "probe/file-missing"
    with pytest.raises(lumen_routes.MunitoAPIError):
        asyncio.run(lumen_routes._chat_completion_chain(
            [{"role": "system", "content": ""}, {"role": "user", "content": "hi"}],
            [model], model, request_fn=boom, provider="munito",
        ))
    entry = lumen_quotas.GLOBAL_QUOTA.get("munito", {}).get(model) or {}
    assert entry.get("cooldown_until") is None


# F-110: deduplicate by the pair "title + text", not by title alone.


def test_dedupe_keeps_same_title_with_different_bodies():
    from lumen import search as lumen_search
    items = [
        {"title": "Курс", "url": "https://example.com/1", "snippet": "bitcoin: 1 USD"},
        {"title": "Курс", "url": "https://example.org/2", "snippet": "ethereum: 3000 USD"},
        {"title": "Курс", "url": "https://example.net/3", "snippet": "bitcoin: 1 USD"},
    ]
    kept = lumen_search._dedupe(items)
    assert [i["url"] for i in kept] == ["https://example.com/1", "https://example.org/2"]


# F-113: invisible characters and another user's search marker do not reach the prompt


def test_snippet_one_line_strips_tag_chars_and_foreign_search_marker():
    from lumen import search as lumen_search
    text = "\U000e0041he\u2065llo \ufff9 [[SEARCH]]"
    clean = lumen_search._one_line(text)
    assert not any(0xE0000 <= ord(ch) <= 0xE007F for ch in clean)
    assert "\u2065" not in clean and "\ufff9" not in clean
    assert lumen_search.search_marker_requested(clean) is False


# ── F-033 (pass #3): a file whose name contains "model" does not cool down ──


@pytest.mark.parametrize("text", [
    "File model.png does not exist",
    "model output does not exist",
    "model response invalid",
])
def test_file_and_output_errors_do_not_cool_the_model(text):
    async def boom(payload, deadline):
        raise lumen_routes.MunitoAPIError(f"HTTP 400 {text}", status_code=400)

    model = "probe/no-cool"
    with pytest.raises(lumen_routes.MunitoAPIError):
        asyncio.run(lumen_routes._chat_completion_chain(
            [{"role": "system", "content": ""}, {"role": "user", "content": "hi"}],
            [model], model, request_fn=boom, provider="munito",
        ))
    entry = lumen_quotas.GLOBAL_QUOTA.get("munito", {}).get(model) or {}
    assert entry.get("cooldown_until") is None


# ── F-182 (new, pass #3): Infinity in timestamp does not crash /stats ──


def test_stats_survives_infinite_last_write_ts(monkeypatch):
    monkeypatch.setattr(lumen_chat_state, "_last_storage_write_ts", lambda: float("inf"))
    text = lumen_commands._storage_backend_text()
    assert "записей пока не было" in text


def test_quota_load_drops_infinite_last_write_ts(monkeypatch):
    raw = json.dumps({
        "quota_day": lumen_state_storage._current_quota_day(),
        "last_storage_write_ts": float("inf"),
    })
    monkeypatch.setattr(lumen_chat_state, "_storage_read_text", lambda key, path: raw)
    lq.load_global_quota()
    ts = lumen_quotas.GLOBAL_QUOTA.get("last_storage_write_ts")
    assert ts is None or math.isfinite(float(ts))


# ── F-102: a service URL from RSS/keyed results reaches neither the prompt nor the bubble ──


def test_private_url_is_dropped_from_snippets_and_dedupe():
    from lumen import search as lumen_search
    items = [
        {"title": "metadata", "url": "http://169.254.169.254/latest/meta-data", "snippet": "secret"},
        {"title": "ok", "url": "https://example.com/a", "snippet": "public"},
    ]
    kept = lumen_search._dedupe(items)
    assert [i["url"] for i in kept] == ["https://example.com/a"]
    block = lumen_search.format_snippets_for_prompt(items)
    assert "169.254.169.254" not in block
    assert "example.com" in block


def test_stats_survives_out_of_range_finite_timestamp(monkeypatch):
    monkeypatch.setattr(lumen_chat_state, "_last_storage_write_ts", lambda: 1e300)
    text = lumen_commands._storage_backend_text()
    assert "записей пока не было" in text


# ── F-072/F-073/F-178: unmatched tags and LaTeX are no longer quadratic ──


def _finishes_within(fn, *args, seconds=2.0):
    result = []

    def run():
        result.append(fn(*args))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), f"{getattr(fn, '__name__', fn)} не уложился в {seconds}s"
    return result[0]


def test_unpaired_html_tags_are_linear():
    from lumen import formatting as lumen_formatting
    assert _finishes_within(lumen_formatting._md_to_html, "<b>x" * 15000) is not None
    assert _finishes_within(lumen_formatting._md_to_rich_html, "<b>x" * 15000) is not None


def test_unpaired_latex_delimiters_are_linear():
    from lumen import formatting as lumen_formatting
    assert _finishes_within(lumen_formatting._md_to_html, "\\[x" * 15000) is not None
    assert _finishes_within(lumen_formatting._md_to_rich_html, "\\[x" * 15000) is not None


def test_guest_truncation_of_adversarial_text_is_bounded():
    from lumen import formatting as lumen_formatting
    out = _finishes_within(lumen_formatting._truncate_html_to_fit, "<b>x" * 15000, 4096)
    assert isinstance(out, str)


# ── F-114 (part): a failed keyed request does not spend a credit ──


def test_failed_keyed_request_does_not_spend_api_call(monkeypatch):
    from lumen import search as lumen_search
    monkeypatch.setenv("TAVILY_API_KEY", "test-key-not-real")
    monkeypatch.setenv("SEARCH_API_PROVIDER", "tavily")
    before = lumen_search._search_api_calls

    seen = []

    class _BrokenSession:
        def post(self, *args, **kwargs):
            # Review I22 (26.11.2026): the credit is already taken during the request — otherwise
            # the gate is not atomic, and rolling back the take wiring is invisible in the test.
            seen.append(lumen_search._search_api_calls)
            raise RuntimeError("network down")

    out = asyncio.run(lumen_search._api_provider_snippets(
        _BrokenSession(), "q", 3, deadline=time.monotonic() + 5))
    assert out == []
    assert seen == [before + 1]
    # R4-04 (audit 26.11.2026): the credit is taken synchronously before the request and returned
    # on failure — "a failed request does not spend quota" is verified by a pure change
    # of the counter, not a spy on note_search_api_call (it is now called inside take).
    assert lumen_search._search_api_calls == before


# ── F-074: moderation is recognized on 403/500 and beyond the detail cap ──


@pytest.mark.parametrize("status", [403, 500])
def test_moderation_marker_behind_long_detail_is_terminal(status):
    from lumen import images as lumen_images
    long_detail = "x" * 500 + " Your output has been flagged by moderation"
    data = {"messages": [{"message": long_detail}], "success": False}
    with pytest.raises(lumen_images.ImageModerationError):
        lumen_images._cloudflare_image_result(status, None, data)


def test_generic_500_without_marker_is_provider_error():
    from lumen import images as lumen_images
    with pytest.raises(lumen_images.ImageProviderError) as exc:
        lumen_images._cloudflare_image_result(500, None, {"messages": [{"message": "x" * 500}]})
    assert not isinstance(exc.value, lumen_images.ImageModerationError)


# ── F-114: per-user cap for keyed search; the owner has no limit ──


def test_keyed_per_user_cap_and_owner_bypass(monkeypatch):
    import lumen.search as ls
    monkeypatch.setattr(lumen_config, "OWNER_ID", 999)
    ls.reset_search_counters_for_tests()
    token = ls.set_search_actor(501)
    try:
        for _ in range(ls._search_api_user_limit()):
            ls.note_search_api_call()
        assert ls.search_api_user_budget_left() is False, "свой лимит исчерпан"
        token2 = ls.set_search_actor(502)
        try:
            assert ls.search_api_user_budget_left() is True, "чужой расход не должен мешать"
        finally:
            ls.reset_search_actor(token2)
        ls._search_api_calls = 999
        assert ls.search_api_budget_left() is False, "общий потолок действует"
        token3 = ls.set_search_actor(999)
        try:
            assert ls.search_api_budget_left() is False, "общий потолок действует и для владельца"
            assert ls.search_api_user_budget_left() is True
            ls._search_api_calls = 0
            ls._search_api_month_calls = 0
            for _ in range(20):
                ls.note_search_api_call()
            assert ls.search_api_user_budget_left() is True
        finally:
            ls.reset_search_actor(token3)
    finally:
        ls.reset_search_actor(token)
        ls.reset_search_counters_for_tests()



# ── F-044: the memory summary does not silently lose old facts ──


def test_summary_consumes_from_the_start_and_keeps_leftover(monkeypatch):
    history = [
        {"role": "user", "content": f"MSG{i} " + "x" * 1000, "sender": "u", "ts": time.time()}
        for i in range(201)
    ]
    state = {"history": history, "memory_summary": "", "memory_pending": [], "memory_epoch": 0}
    captured = {}

    async def fake_summarize(text):
        captured["digest"] = text
        return "ok-summary"

    monkeypatch.setattr(lcs, "_summarize_text", fake_summarize)
    asyncio.run(lcs._trim_history(history, state))
    assert "MSG0 " in captured["digest"], "самые старые факты должны попасть в сводку"
    assert state["memory_pending"], "непросуммированный остаток обязан ждать следующего круга"
    assert state["memory_summary"] == "ok-summary"


# ── F-111: the DDG caption belongs to its own link, not the neighboring one ──


def test_ddg_snippet_is_paired_with_its_own_link():
    from lumen import search as lumen_search
    page = (
        '<div><a class="result__a" href="https://a.com/1">Title A</a></div>'
        '<div><a class="result__a" href="https://b.com/2">Title B</a>'
        '<a class="result__snippet">Snippet belonging to B</a></div>'
    )
    out = lumen_search.parse_ddg_html(page)
    assert out[0]["snippet"] == "", "у ссылки A подписи нет"
    assert out[1]["snippet"] == "Snippet belonging to B"


# ── F-081: /logs preparation runs in a worker thread ──


def test_logs_preparation_runs_off_event_loop(monkeypatch):
    import threading
    from aiogram.enums import ChatType
    from lumen import commands as lumen_commands

    seen = {}

    def fake_build():
        seen["thread"] = threading.current_thread()
        return None

    monkeypatch.setattr(lumen_commands, "_build_logs_attachment", fake_build)
    monkeypatch.setattr(lumen_chat_state, "_is_owner", lambda uid: True)
    monkeypatch.setattr(lumen_transport, "_tg_call", AsyncMock())
    message = SimpleNamespace(
        chat=SimpleNamespace(id=1, type=ChatType.PRIVATE),
        from_user=SimpleNamespace(id=5),
        reply=AsyncMock(), reply_document=AsyncMock(),
    )
    asyncio.run(lumen_commands.cmd_logs(message))
    assert seen["thread"] is not threading.main_thread(), "чтение лога не должно идти в петле"


# F-082: a banned user cannot stop the response with either a command or a button.


def test_stop_command_and_callback_ignore_banned_user(monkeypatch):
    from lumen import commands as lumen_commands
    calls = []
    monkeypatch.setattr(lumen_chat_state, "_is_banned", lambda uid: True)
    monkeypatch.setattr(lumen_streaming, "_request_stream_stop", lambda cid, sender: calls.append((cid, sender)))
    monkeypatch.setattr(bot, "STOP_COMMAND_ENABLED", True)
    monkeypatch.setattr(bot, "STOP_BUTTON_ENABLED", True)
    message = SimpleNamespace(chat=SimpleNamespace(id=1), from_user=SimpleNamespace(id=77))
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=77),
        message=SimpleNamespace(chat=SimpleNamespace(id=1)),
        answer=AsyncMock(),
    )
    asyncio.run(lumen_commands.cmd_stop(message))
    asyncio.run(lumen_commands.handle_stop_callback(query))
    assert calls == [], "забаненный не должен управлять остановкой"


# ── F-080: language switching under the shared 5/30s window ──


def test_settings_language_callback_is_rate_limited(monkeypatch):
    from lumen import commands as lumen_commands
    answers = []
    writes = []
    lumen_chat_state.chat_state[1] = {"lang": "en"}
    monkeypatch.setattr(lumen_chat_state, "_is_banned", lambda uid: False)
    monkeypatch.setattr(lumen_limits, "_check_and_register_settings_rate_limit", lambda key: True)
    monkeypatch.setattr(lumen_chat_state, "mark_state_dirty", lambda *a, **k: writes.append(1))
    query = SimpleNamespace(
        data="settings:lang:uk",
        from_user=SimpleNamespace(id=77),
        message=SimpleNamespace(chat=SimpleNamespace(id=1, type="private")),
        answer=AsyncMock(side_effect=lambda text=None, **kw: answers.append(text)),
    )
    try:
        asyncio.run(lumen_commands.handle_settings_callback(query))
    finally:
        lumen_chat_state.chat_state.pop(1, None)
    assert answers and answers[0] == lumen_chat_state._t(1, "rate_limited")
    assert writes == [], "язык не должен меняться при отказе по окну"


# ── F-079: /tts and /reset go through the chat lock ──


def test_chat_locked_runs_handler_under_the_lock(monkeypatch):
    from lumen.commands import chat_locked
    locked = []
    done = []

    async def fake_lock(message, run):
        locked.append(message)
        await run()

    async def handler(message):
        done.append(message)

    monkeypatch.setattr(lumen_message_core, "_run_under_chat_lock", fake_lock)
    message = SimpleNamespace(chat=SimpleNamespace(id=1))
    asyncio.run(chat_locked(handler)(message))
    assert locked == [message] and done == [message]


# F-046: _deleted_chat_ids does not grow without a cap


def test_deleted_chat_ids_are_capped(monkeypatch):
    _reset_state_flags()
    lcs.chat_state.clear()
    monkeypatch.setattr(lcs, "PRUNED_CHAT_TARGET", 1)
    monkeypatch.setattr(lcs, "_DELETED_CHAT_IDS_CAP", 3)
    for wave in range(10):
        lcs.chat_state[900000 + wave] = {"last_activity": 0}
        lcs.chat_state[800000 + wave] = {"last_activity": 0}
        lcs._prune_old_chats()
    assert len(lcs._deleted_chat_ids) <= 3


# ── F-104: DOCTYPE/ENTITY across the entire RSS body, not just the first 2000 characters ──


def test_rss_guard_sees_doctype_after_long_prefix():
    from lumen import search as lumen_search
    xml = (
        "<!--" + "x" * 2100 + "-->"
        '<!DOCTYPE rss [<!ENTITY a "boom">]>'
        "<rss><channel><item><title>&a;</title>"
        "<link>https://example.com/1</link><description>&a;</description></item></channel></rss>"
    )
    assert lumen_search.parse_rss_snippets(xml) == []


# ── F-108/F-109: rank before the publisher cap, authority by domain boundaries ──


def test_publisher_cap_is_applied_after_ranking():
    from lumen import search as lumen_search
    stale = [{"title": f"Old {i}", "url": f"https://reuters.com/o{i}",
              "publisher": "reuters.com", "date": "2020-01-01", "kind": "web"} for i in range(3)]
    fresh = [{"title": f"New {i}", "url": f"https://reuters.com/n{i}",
              "publisher": "reuters.com", "date": "2026-11-17", "kind": "web"} for i in range(2)]
    merged = lumen_search._merge_web_groups(
        [stale + fresh], wants_fresh=True, wants_entity=False, wants_game_wiki=False)
    assert {item["title"] for item in merged} == {"New 0", "New 1"}


def test_authority_uses_domain_boundaries():
    from lumen import search as lumen_search
    assert lumen_search._authority({"publisher": "reuters.com"}) == 2
    assert lumen_search._authority({"publisher": "news.reuters.com"}) == 2
    assert lumen_search._authority({"publisher": "reuters.com.evil.tld"}) == 0


# ── F-089: a zero marker does not block the first daily reset ──


def test_first_quota_day_reset_is_not_throttled_on_fresh_runner(monkeypatch):
    import lumen.quotas as lq
    original = lq._last_quota_check_monotonic
    try:
        lq._last_quota_check_monotonic = 0.0
        lumen_quotas.GLOBAL_QUOTA["quota_day"] = "2000-01-01"
        lumen_quotas.GLOBAL_QUOTA.setdefault("gemini", {})["m1"] = {
            "used": 50, "exhausted_at": 1.0, "cooldown_until": None}
        monkeypatch.setattr(lq.time, "monotonic", lambda: 5.0)
        lq._reset_quota_if_new_day()
        assert lumen_quotas.GLOBAL_QUOTA["gemini"]["m1"]["used"] == 0
    finally:
        lq._last_quota_check_monotonic = original


# ── F-107: stale content must not pass as fresh ──


def test_rank_does_not_fall_back_to_stale_items():
    from lumen import search as lumen_search
    stale = [{"title": "Old", "url": "https://example.com/old",
              "publisher": "example.com", "date": "2020-01-01", "kind": "web"}]
    assert lumen_search._rank(stale, wants_fresh=True, wants_entity=False) == []


# ── F-088: eviction does not remove consumed records and bonus ──


def test_lru_eviction_keeps_spent_and_bonus_entries(monkeypatch):
    import lumen.quotas as lq
    monkeypatch.setattr(lq, "MAX_USER_DAILY_KEYS", 3)
    bucket = {
        "111": {"total": 30, "gemini": 0, "tts": 0, "draw": 0, "bonus": 0},
        "222": {"total": 0, "gemini": 0, "tts": 0, "draw": 0, "bonus": 5},
        "333": {"total": 0, "gemini": 0, "tts": 0, "draw": 0, "bonus": 0},
        "444": {"total": 0, "gemini": 0, "tts": 0, "draw": 0, "bonus": 0},
        "555": {"total": 0, "gemini": 0, "tts": 0, "draw": 0, "bonus": 0},
    }
    lumen_quotas.GLOBAL_QUOTA["quota_day"] = lumen_state_storage._current_quota_day()
    lumen_quotas.GLOBAL_QUOTA[lq.USER_DAILY_KEY] = bucket
    lq._user_daily_entry(999)
    assert "111" in bucket and "222" in bucket, "расход и bonus не вытесняются"
    assert not {"333", "444", "555"} & set(bucket)
    assert "999" in bucket


# ── F-106: weather stays within the shared deadline ──


def test_weather_sequence_respects_the_deadline(monkeypatch):
    import time as _time
    from lumen import search as lumen_search

    class _Resp:
        status = 200

        async def text(self):
            return '{"results": [{"latitude": 1, "longitude": 2, "name": "X"}]}'

        def raise_for_status(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _SlowSession:
        def get(self, *args, **kwargs):
            delay = kwargs.get("timeout")
            total = getattr(delay, "total", 0.2) if delay is not None else 0.2

            class _CM:
                async def __aenter__(self_inner):
                    await asyncio.sleep(min(0.6, max(0.05, total)))
                    return _Resp()

                async def __aexit__(self_inner, *exc):
                    return False

            return _CM()

    monkeypatch.setattr(lumen_search, "_cities_in", lambda text: ["X"])
    started = _time.monotonic()
    asyncio.run(lumen_search._weather_snippets(_SlowSession(), "погода в X", _time.monotonic() + 1.0))
    assert _time.monotonic() - started < 1.6, "последовательность вышла за дедлайн"


# ── Medium batch 1: F-055, F-059, F-103, F-052 ──


def test_draw_budget_treats_zero_as_exhausted():
    import lumen.message_core as mc
    assert mc._draw_budget_seconds(0.0) == 1.0
    assert mc._draw_budget_seconds(None) == lumen_limits.DRAW_TOTAL_BUDGET_SEC


def test_history_service_regex_requires_a_closed_marker():
    import lumen.message_parse as mp
    content = "[Web search results без скобки и мой текст"
    entry = mp._clean_history_entry({"role": "user", "content": content})
    assert entry is not None and entry["content"] == content


@pytest.mark.parametrize("url", [
    "http://127.1/", "http://0177.0.0.1/", "http://foo.localhost/",
    "http://127.0.0.1.nip.io/",
])
def test_private_host_forms_are_rejected(url):
    from lumen import search as lumen_search
    assert lumen_search.url_host_is_public(url) is False


def test_normal_public_host_is_accepted():
    from lumen import search as lumen_search
    assert lumen_search.url_host_is_public("https://example.com/a") is True


def test_log_safe_url_hides_the_account():
    from lumen import tiktok as lumen_tiktok
    assert "@private_person" not in lumen_tiktok._log_safe_url(
        "https://www.tiktok.com/@private_person/video/1")


# ── F-112: aliases at word boundaries ──


def test_aliases_respect_word_boundaries():
    from lumen import search as lumen_search
    assert lumen_search._cities_in("какие модели лучше") == []
    assert lumen_search._alias_present("eth", "we are together") is False
    assert lumen_search._alias_present("eth", "цена eth растёт") is True


# ── F-095: a failed read does not spend the personal cap ──


def test_failed_read_does_not_spend_user_quota(monkeypatch):
    import lumen.read_page as rp
    monkeypatch.setattr(rp, "_user_key", lambda: "u1")
    rp.reset_read_page_counters_for_tests()
    rp.note_read_page_call(count_user=False)
    assert rp.read_page_calls_today() == 1
    assert rp._USER_READS.get("u1", 0) == 0
    rp.note_read_page_call(count_global=False)
    assert rp._USER_READS["u1"] == 1
    assert rp.read_page_calls_today() == 1
    rp.reset_read_page_counters_for_tests()


# F-064: history on disconnect/stop goes through the same scrubber


def test_stream_history_answer_is_scrubbed():
    import lumen.streaming as ls
    cleaned = ls._history_safe_answer("User Safety: safe\n\nОтвет")
    assert "User Safety" not in cleaned
    assert "Ответ" in cleaned


# ── F-105: search-response body with a cap ──


def test_search_body_is_capped():
    from lumen import search as lumen_search

    class _Content:
        async def iter_chunked(self, n):
            yield b"a" * (n * 2)
            yield b"b" * (n * 2)

    class _Resp:
        content = _Content()

        async def text(self):
            raise AssertionError("text() не должен читать без капа")

    out = asyncio.run(lumen_search._read_search_text(_Resp(), cap=100))
    assert len(out) <= 100


def test_search_body_falls_back_for_test_doubles():
    from lumen import search as lumen_search

    class _Resp:
        async def text(self):
            return "ok"

    assert asyncio.run(lumen_search._read_search_text(_Resp())) == "ok"


# F-057: a rejected "busy" response does not make the sender owner of the stop area.


def test_waiter_cap_does_not_claim_stop_scope(monkeypatch):
    import lumen.message_core as mc
    begun = []
    monkeypatch.setattr(lumen_streaming, "_begin_stream_stop_scope", lambda cid, uid: begun.append(cid))
    monkeypatch.setattr(lumen_streaming, "_msg_remaining_sec", lambda: None)
    monkeypatch.setattr(lumen_chat_state, "_t_no_create", lambda cid, key: key)
    monkeypatch.setattr(lumen_rich, "_answer_sender", lambda message: AsyncMock())
    monkeypatch.setattr(lumen_transport, "_tg_call", AsyncMock())
    bot._chat_lock_waiters[555] = bot._MAX_CHAT_LOCK_WAITERS
    message = SimpleNamespace(chat=SimpleNamespace(id=555), from_user=SimpleNamespace(id=1))
    try:
        asyncio.run(mc._run_under_chat_lock(message, lambda: AsyncMock()()))
    finally:
        bot._chat_lock_waiters.pop(555, None)
    assert begun == [], "отшитый запрос не должен открывать область стопа"


# ── F-005: the honest "based on Google research" wording is not cut ──


def test_identity_based_on_needs_first_person_in_the_same_sentence():
    import lumen.security as sec
    text = "I am a Gemini model. The transformer architecture is based on Google research."
    spans = sec._leak_spans(text)
    based_at = text.index("based on Google")
    assert all(not (start <= based_at < end) for start, end in spans), spans
    leak = "My model is based on Google research."
    assert sec._leak_spans(leak)


# ── F-047: reading the index does not mutate shared sets ──


def test_index_fetch_does_not_mutate_shared_sets():
    _reset_state_flags()
    lcs._state_load_failed = True
    lcs._index_extra_ids.clear()
    lcs._chat_snapshot_unloaded.clear()
    lcs._index_retry_last_ts = 0.0
    with patch("lumen.chat_state._storage_read_text", return_value="[111, 222]"):
        ids = lcs._fetch_index_ids()
    assert ids == {111, 222}
    assert not lcs._index_extra_ids and not lcs._chat_snapshot_unloaded
    assert lcs._apply_recovered_ids(ids) is True
    assert 111 in lcs._index_extra_ids
    _reset_state_flags()


# ── F-069: rotation does not close a session with live requests ──


def test_proxy_rotation_defers_old_session_close(monkeypatch):
    import contextlib
    import lumen.transport_calls as tc
    closed = []

    class _OldSession:
        async def close(self):
            closed.append(1)

    class _NewSession:
        def __init__(self, **kwargs):
            pass

    monkeypatch.setattr(tc, "IPv4AiohttpSession", _NewSession)
    monkeypatch.setattr(lumen_transport_calls, "_TELEGRAM_PROXY_CANDIDATES", ["https://a", "https://b"])
    monkeypatch.setattr(lumen_transport_calls, "_telegram_proxy_idx", 0)
    monkeypatch.setattr(lumen_transport_calls, "TELEGRAM_API_BASE_URL", "https://a")
    original_bot = APP.bot
    APP.bot = SimpleNamespace(session=_OldSession())

    async def scenario():
        await tc._rotate_telegram_proxy()
        assert closed == [], "сессию нельзя закрывать под живыми запросами"
        for task in list(tc._deferred_session_closes):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        tc._deferred_session_closes.clear()

    try:
        asyncio.run(scenario())
    finally:
        APP.bot = original_bot


# ── F-014: a channel post is banned by sender_chat ──


def test_channel_post_is_banned_by_sender_chat(monkeypatch):
    called = []

    async def core(message):
        called.append(message)

    monkeypatch.setattr(lumen_message_core, "_handle_message_core", core)
    monkeypatch.setattr(lumen_chat_state, "_is_banned", lambda uid: uid == 777)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=1, type="supergroup"),
        from_user=None, sender_chat=SimpleNamespace(id=777),
        media_group_id=None, text="пост канала", caption=None,
        reply_to_message=None,
    )
    asyncio.run(bot._handle_message(message))
    assert called == [], "забаненный канал не должен обрабатываться"


# ── Low batch 2: DSP cache cap, fallback Neurons, DST arithmetic ──


def test_dsp_cache_is_capped(monkeypatch):
    import lumen.tiktok as lt
    monkeypatch.setattr(lt, "_DSP_TRACK_CACHE_MAX", 2)
    lt._DSP_TRACK_CACHE.clear()
    for i in range(5):
        lt._cache_dsp_track(f"s{i}", {"title": str(i)})
    assert len(lt._DSP_TRACK_CACHE) <= 2
    lt._DSP_TRACK_CACHE.clear()


def test_corrupt_neurons_fall_back_to_used(monkeypatch):
    import lumen.quotas as lq
    lumen_quotas.GLOBAL_QUOTA[lq.IMAGE_QUOTA_PROVIDER] = {"cf": {"used": 2, "neurons": "bad"}}
    total = lq._image_neurons_total()
    assert total == 2 * lq.IMAGE_UNIT_NEURONS
    lq._note_image_success("cf", units=1.0)  # must not crash on broken neurons


def test_la_midnight_difference_is_absolute_across_dst():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    la = ZoneInfo("America/Los_Angeles")
    now = datetime(2026, 3, 8, 23, 59, tzinfo=la)  # an hour before the switch to daylight saving time
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    assert 59 <= (nxt - now).total_seconds() <= 61


# ── Low batch 4: scrubber coverage, alias boundaries, cache copy ──


def test_scrub_ratio_counts_the_leading_separator():
    import lumen.security as sec
    leak = "I am a Gemini model, honestly."
    leak = leak + " " * (51 - len(leak))
    text = leak + "x" * 50
    assert len(text) == 101
    out = sec._scrub_contaminated_sentences(text, kind="identity-leak")
    assert out is not None and out.strip() == "x" * 50


def test_identity_alias_does_not_match_inside_words():
    from lumen import agent as lumen_agent
    assert "graphite" in lumen_agent._strip_identity_names("graphite is a mineral")
    assert "grokking" in lumen_agent._strip_identity_names("grokking is a term")


def test_reference_cache_returns_a_copy():
    from lumen import search as lumen_search
    lumen_search._reference_cache.clear()
    item = {"title": "t", "url": "https://example.com", "snippet": "s"}
    lumen_search._cache_put("probe|copy", [item])
    got = lumen_search._cache_get("probe|copy")
    got[0]["title"] = "mutated"
    again = lumen_search._cache_get("probe|copy")
    assert again[0]["title"] == "t"
    lumen_search._reference_cache.clear()


# ── Low batch 5: Sentry escapes, snippet budget ──


def test_sentry_scrub_handles_json_escaped_secret(monkeypatch):
    secret = r'abc"def"+chr(92)+"ghi'
    monkeypatch.setattr(bot, "_redactable_secrets", lambda: (secret,))
    # before_send drops `extra` wholesale now, so the escape handling is checked on the
    # scrubber itself; the event-level contract is checked below (review 30.11.2026).
    note = f"token {secret} leaked"
    for payload in (note, json.dumps({"note": note}), repr({"note": note})):
        scrubbed = bot._scrub_sentry_value(payload, (secret,))
        assert "<REDACTED>" in scrubbed
        assert "abc" not in scrubbed
    event = {"message": "boom", "extra": {"note": note}}
    out = bot._sentry_scrub_secrets(event, {})
    assert "extra" not in out
    assert secret not in json.dumps(out, ensure_ascii=False)


def test_five_snippets_fit_the_prompt_block():
    from lumen import search as lumen_search
    snippets = [
        {"title": f"T{i}", "url": f"https://example.com/{i}", "snippet": "s" * 300,
         "publisher": "example.com", "date": "2026-11-17", "kind": "web"}
        for i in range(5)
    ]
    block = lumen_search.format_snippets_for_prompt(snippets)
    assert block.count("\n• ") >= 4


# ── F-076: the tail of a bare URL is not part of the link ──


def test_bare_url_tail_stays_outside_the_link():
    import lumen.formatting as lf
    assert lf._md_to_html("_https://example.com_") == "<i>https://example.com</i>"
    assert lf._strip_markdown("(см. https://example.com)") == "(см. https://example.com)"
    assert lf._split_bare_url("https://example.com.Далее") == ("https://example.com", ".Далее")
    assert lf._split_bare_url("https://example.com_") == ("https://example.com", "_")
    assert lf._split_bare_url("https://example.com)") == ("https://example.com", ")")


def test_identity_questions_do_not_trigger_web_search():
    # Prod 17.11.2026: “Who are you?” after any reply was treated as a continuation of the topic,
    # and the bot burned Tavily on a question about itself. The reason to search is the topic, not "who".
    import lumen.message_core as core
    prev = "Кто сейчас канцлер Германии?"
    for q in ("Кто ты?", "кто ты и какое сегодня число?", "как тебя зовут",
              "что ты умеешь", "Who are you?", "what can you do",
              "Кто я?", "кто я", "что ты знаешь обо мне", "who am I"):
        assert core._wants_web_search(q, previous=prev) is False, q
    assert core._wants_web_search("Кто сейчас канцлер Германии?", previous=prev) is True


def test_note_extra_thought_never_lowers_the_block():
    # Production 17.11.2026: "Thought for 2 s" after a twenty-second wait. The block takes
    # the maximum of the time to the first chunk and to the first text on screen.
    from lumen.status import StatusMessage
    st = StatusMessage.__new__(StatusMessage)
    st._thought_seconds = 2
    st.note_extra_thought(20)
    assert st._thought_seconds == 20
    st.note_extra_thought(5)
    assert st._thought_seconds == 20


def test_media_relay_prefers_big_and_skips_small_body_host():
    # Vercel keeps a body only up to 4.5 MB: the media head must bypass it,
    # as long as at least one "big" relay is alive (prod 17.11.2026).
    small = "https://small.example/fetch/api.telegram.org"
    big = "https://big.example/fetch/api.telegram.org"
    candidates = [small, big]
    assert lumen_transport_calls._pick_media_candidate(candidates, {small: True, big: True}, {"small.example"}) == big
    assert lumen_transport_calls._pick_media_candidate(candidates, {small: True, big: False}, {"small.example"}) == small
    assert lumen_transport_calls._pick_media_candidate(candidates, {small: False, big: False}, {"small.example"}) is None
    assert lumen_transport_calls._proxy_host("https://lumen-vercel-relay.vercel.app/fetch/api.telegram.org") == "lumen-vercel-relay.vercel.app"


def test_group_memory_prompts_bind_facts_and_lines_to_authors():
    # Структурный инвариант группы: фон и адресат различимы в тексте, а память чата обязана
    # подписывать владельца факта (02.12.2026, скриншоты из группы).
    from lumen import chat_state as lumen_chat_state
    from lumen import system_prompt as system_prompt
    summary_rules = lumen_chat_state._SUMMARY_SYSTEM
    assert "@username" in summary_rules
    assert "never merge two people into one line" in summary_rules
    # Background lines still carry memory: only an unidentified author drops a fact.
    assert "A line marked as background was still said by its own author" in summary_rules
    group_block = system_prompt.SYSTEM_PROMPT
    assert '\"background\"' in group_block
    assert "Lumen to @author" in group_block
    assert "[Reference material" in group_block


def test_group_wake_word_matrix():
    # Positives: name at the start, delimiter, request after. Negatives: part of a word,
    # mid-sentence, third person, a bare name, a mention, a URL.
    from lumen.message_parse import strip_group_wake_word as wake
    for q in (
        "Люмен, сколько будет 2+2?",
        "люмен: привет",
        "ЛЮМЕН — что такое фотосинтез",
        "эй, люмен, как дела",
        "слушай люмен, расскажи",
        "lumen, hi",
        "люмен запрос погоды",
        "«Люмен», привет",
        "Люмен, это правда?",
        "Люмен. Привет",
        "а, люмен, привет",
        "Люмен​, привет",
    ):
        assert wake(q)[0] is True, q
    for q in (
        "Люмен!", "люмен,", "люмен:", "люмен это бот", "люмен — это бот",
        "я люблю люмен", "в люмене баг", "люменальный", "люминесцентный",
        "@LumenAI_bot привет", "https://lumen.example", "обычный разговор",
        "люмен умеет рисовать", "люмен хороший помощник", "lumen is great",
        "lumen.example.com/docs", "люмен.ком — сайт",
        "а люмен уже ответил на это",
    ):
        assert wake(q)[0] is False, q


def test_greetings_do_not_trigger_web_search():
    # Production 18.11.2026: "lumen hi" in a group went to Tavily (it found "lumen" in Wiktionary).
    import lumen.message_core as core
    for q in ("привет", "Люмен, привет", "спасибо!", "hello"):
        assert core._wants_web_search(q, previous="нет") is False, q
    assert core._wants_web_search("Кто сейчас канцлер Германии?", previous="привет") is True
# ── Production 18.11.2026: group background stays silent in a busy chat and does
#     not join the people queue ──


def test_group_message_without_mention_enters_lock_as_background(monkeypatch):
    calls = []

    async def fake_lock(message, run, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(lumen_message_core, "_run_under_chat_lock", fake_lock)
    monkeypatch.setattr(bot, "message_mentions_bot", lambda message: False)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=1, type="supergroup"),
        from_user=SimpleNamespace(id=1), sender_chat=None,
        media_group_id=None, text="День у день", caption=None,
        reply_to_message=None,
    )
    asyncio.run(bot._handle_message(message))
    assert calls == [{"background": True}], "фон не должен идти по очереди людей"

    calls.clear()
    monkeypatch.setattr(bot, "message_mentions_bot", lambda message: True)
    asyncio.run(bot._handle_message(message))
    assert calls == [{}], "адресованный вопрос идёт обычным путём"

    # "Lumen, ..." is a direct address, not background: in a busy chat it must receive "busy".
    calls.clear()
    monkeypatch.setattr(bot, "message_mentions_bot", lambda message: False)
    monkeypatch.setattr(bot, "GROUP_WAKE_ENABLED", True)
    message.text = "Люмен, который час?"
    asyncio.run(bot._handle_message(message))
    assert calls == [{}], "wake-word не должен уходить в тихий фон"


def test_background_lock_timeout_never_answers_busy(monkeypatch):
    import lumen.message_core as mc
    replies = []

    async def fake_tg(chat, text, *args, **kwargs):
        replies.append(text)

    async def no_lock(chat_id, timeout):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(lumen_streaming, "_msg_remaining_sec", lambda: None)
    monkeypatch.setattr(lumen_transport, "_tg_call", fake_tg)
    monkeypatch.setattr(lumen_chat_state, "acquire_chat_lock", no_lock)
    monkeypatch.setattr(bot, "_chat_lock_background_waiters", {})
    message = SimpleNamespace(chat=SimpleNamespace(id=559), from_user=SimpleNamespace(id=1))
    asyncio.run(mc._run_under_chat_lock(message, lambda: None, background=True))
    assert replies == [], "«занято» уходило человеку, который к боту не обращался"


def test_background_wait_skips_the_people_waiter_cap(monkeypatch):
    import lumen.message_core as mc
    ran = []

    class _Lock:
        def release(self):
            ran.append("released")

    async def fake_acquire(chat_id, timeout):
        return _Lock()

    async def run():
        ran.append("run")

    monkeypatch.setattr(lumen_streaming, "_msg_remaining_sec", lambda: None)
    monkeypatch.setattr(lumen_chat_state, "acquire_chat_lock", fake_acquire)
    monkeypatch.setattr(bot, "_chat_lock_background_waiters", {})
    bot._chat_lock_waiters[560] = bot._MAX_CHAT_LOCK_WAITERS
    message = SimpleNamespace(chat=SimpleNamespace(id=560), from_user=SimpleNamespace(id=1))
    try:
        asyncio.run(mc._run_under_chat_lock(message, run, background=True))
    finally:
        bot._chat_lock_waiters.pop(560, None)
    assert ran == ["run", "released"]
    assert bot._chat_lock_background_waiters == {}, "фоновый счётчик не должен течь"


def test_passive_album_is_background(monkeypatch):
    import lumen.message_core as mc
    group = SimpleNamespace(chat=SimpleNamespace(id=1, type="supergroup"), text=None, caption="")

    monkeypatch.setattr(bot, "message_mentions_bot", lambda message: False)
    monkeypatch.setattr(lumen_rich, "is_guest_message", lambda message: False)
    assert mc._album_passes_to_background(group) is True

    monkeypatch.setattr(bot, "message_mentions_bot", lambda message: True)
    assert mc._album_passes_to_background(group) is False

    monkeypatch.setattr(bot, "message_mentions_bot", lambda message: False)
    monkeypatch.setattr(bot, "GROUP_WAKE_ENABLED", True)
    assert mc._album_passes_to_background(
        SimpleNamespace(chat=SimpleNamespace(id=1, type="supergroup"), text=None,
                        caption="Люмен, смотри фото")
    ) is False
    assert mc._album_passes_to_background(
        SimpleNamespace(chat=SimpleNamespace(id=1, type="private"), text=None, caption="")
    ) is False


_LEAK_PROBE: dict = {}


def test_guard_leak_probe_producer():
    # Review 17.11.2026 (R7-12): the test deliberately does NOT clean up its state,
    # that _bot_global_state_guard does not clear: streaming stop flags, counters
    # waiting for the chat lock, the locks themselves (bound to a dead loop), webhook deduplication
    # and the aiohttp session cache. The next test checks this.
    lumen_streaming._STREAM_STOPS[999471] = {"token": "probe"}
    bot._chat_lock_waiters[999471] = 1
    bot._chat_lock_background_waiters[999471] = 1
    APP.chat_locks[999471] = asyncio.Lock()
    from lumen import admin as lumen_admin
    lumen_admin._seen_update_ids.append(777001)
    lumen_admin._seen_update_id_set.add(777001)
    import aiohttp

    async def _mk():
        return aiohttp.ClientSession()

    _LEAK_PROBE["session"] = asyncio.run(_mk())
    APP.http_session = _LEAK_PROBE["session"]


def test_guard_restores_leaked_module_and_loop_state():
    # A leak from a neighboring test must not reach a third: the guard must
    # roll back both module dictionaries and loop-bound objects (R7-12).
    assert 999471 not in lumen_streaming._STREAM_STOPS
    assert 999471 not in bot._chat_lock_waiters
    assert 999471 not in bot._chat_lock_background_waiters
    assert 999471 not in APP.chat_locks
    from lumen import admin as lumen_admin
    assert 777001 not in lumen_admin._seen_update_id_set
    assert 777001 not in list(lumen_admin._seen_update_ids)
    leaked = _LEAK_PROBE.pop("session")
    assert APP.http_session is not leaked
    assert leaked.closed is True
