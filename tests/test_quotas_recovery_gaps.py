"""Edge branches of quota validation, loading, recovery and daily accounting."""

import asyncio
import copy
import logging
import time
from unittest.mock import patch

import pytest

from lumen import chat_state as lumen_chat_state
from lumen import quotas as lq
from lumen import state_storage as lumen_state_storage


DAY = lumen_state_storage._current_quota_day()


@pytest.mark.parametrize("payload", [
    {"gemini": {"m": "not-a-dict"}},
    {"gemini": {"m": {"exhausted_at": "not-a-number"}}},
    {"gemini": {"m": {"neurons": -1}}},
    {lq.SEARCH_USAGE_KEY: "not-a-dict"},
    {lq.SEARCH_USAGE_KEY: {"month": 5, "calls": 0}},
    {lq.SEARCH_USAGE_KEY: {"month": "2026-12", "calls": -1}},
    {lumen_chat_state.TRACE_OPTOUT_KEY: []},
    {"quota_day": 5},
    {"last_storage_write_ts": "not-a-number"},
])
def test_validate_global_quota_rejects_malformed_snapshots(payload):
    assert lq._validate_global_quota(payload) is False


def test_merge_consent_maps_newer_clean_after_supersedes_stale_optout():
    now = time.time()
    local = {
        lumen_chat_state.TRACE_OPTOUT_KEY: {},
        lumen_chat_state.TRACE_CLEAN_AFTER_KEY: {"42": now},
    }
    with patch.dict(lq.GLOBAL_QUOTA, {
        lumen_chat_state.TRACE_OPTOUT_KEY: {"42": now - 30},
        lumen_chat_state.TRACE_CLEAN_AFTER_KEY: {},
    }, clear=True):
        lq._merge_consent_maps(local)
        assert "42" not in lq.GLOBAL_QUOTA[lumen_chat_state.TRACE_OPTOUT_KEY]
        assert lq.GLOBAL_QUOTA[lumen_chat_state.TRACE_CLEAN_AFTER_KEY]["42"] == now


def test_merge_consent_maps_keeps_optout_against_future_clean_stamp():
    now = time.time()
    future = now + lumen_chat_state._CONSENT_CLOCK_SKEW_SEC + 60
    local = {
        lumen_chat_state.TRACE_OPTOUT_KEY: {},
        lumen_chat_state.TRACE_CLEAN_AFTER_KEY: {"42": future},
    }
    with patch.dict(lq.GLOBAL_QUOTA, {
        lumen_chat_state.TRACE_OPTOUT_KEY: {"42": now},
        lumen_chat_state.TRACE_CLEAN_AFTER_KEY: {},
    }, clear=True):
        lq._merge_consent_maps(local)
        assert lq.GLOBAL_QUOTA[lumen_chat_state.TRACE_OPTOUT_KEY].get("42") == now


def test_gemini_reservation_is_atomic_and_refunded(monkeypatch):
    import bot
    uid = 991234567
    monkeypatch.setitem(vars(bot), "DAILY_USER_GEMINI_LIMIT", 1)
    monkeypatch.setitem(vars(bot), "DAILY_USER_MESSAGE_LIMIT", 10)
    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", False)
    first = lq._reserve_user_daily(uid, total=1, gemini=1)
    assert first is not None
    assert lq._user_daily_peek(uid)["gemini"] == 1
    second = lq._reserve_user_daily(uid, total=1, gemini=1)
    assert second is None
    lq._release_user_daily_reservation(uid, first)
    entry = lq._user_daily_peek(uid)
    assert entry["total"] == 0
    assert entry["gemini"] == 0


def test_record_user_daily_releases_reserved_gemini_when_another_provider_answers(monkeypatch):
    import bot
    uid = 991234568
    monkeypatch.setitem(vars(bot), "DAILY_USER_GEMINI_LIMIT", 2)
    monkeypatch.setitem(vars(bot), "DAILY_USER_MESSAGE_LIMIT", 10)
    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", False)
    reservation = lq._reserve_user_daily(uid, total=1, gemini=1)
    assert reservation is not None
    token = lq._user_daily_reservation.set(reservation)
    try:
        lq._record_user_daily(uid, gemini=False)
    finally:
        lq._user_daily_reservation.reset(token)
    entry = lq._user_daily_peek(uid)
    assert entry["total"] == 1
    assert entry["gemini"] == 0
    reservation2 = lq._reserve_user_daily(uid, total=1, gemini=1)
    assert reservation2 is not None
    token = lq._user_daily_reservation.set(reservation2)
    try:
        lq._record_user_daily(uid, gemini=True)
    finally:
        lq._user_daily_reservation.reset(token)
    entry = lq._user_daily_peek(uid)
    assert entry["total"] == 2
    assert entry["gemini"] == 1


def test_is_finite_number_treats_json_overflow_int_as_not_finite():
    assert lq._is_finite_number(10 ** 400) is False
    assert lq._is_finite_number(10 ** 10) is True
    assert lq._is_finite_number(True) is False
    assert lq._is_finite_number(float("nan")) is False


def test_apply_loaded_quota_skips_malformed_buckets_and_entries(caplog):
    loaded = {
        "gemini": ["not-a-dict"],
        "groq": {"bad": "not-a-dict", "ok": {"used": "bad", "exhausted_at": "nan", "neurons": "x"}},
        lq.USER_DAILY_KEY: {"1": "not-a-dict", "2": {"total": "bad"}, "3": {"total": 1}},
        lq.STATS_KEY: {"messages_received": "bad", "answers_sent": 3},
        lq.SEARCH_USAGE_KEY: {"month": [], "calls": "bad"},
        lumen_chat_state.BANNED_KEY: {"not-int": 1, "5": "bad-ts", "6": 10},
        lumen_chat_state.BAN_META_KEY: {
            "not-int": {"reason": "x"},
            "7": {"reason": "orphan"},
            "6": {"reason": "  spam  ", "username": "@user", "name": "Name"},
            "8": "not-a-dict",
        },
        lumen_chat_state.TRACE_OPTOUT_KEY: {"bad": 1, "9": "bad", "10": 2.5},
        lumen_chat_state.TRACE_CLEAN_AFTER_KEY: [],
        "quota_day": "2026-12-14",
        "last_storage_write_ts": 123.5,
    }
    with patch.dict(lq.GLOBAL_QUOTA, {}, clear=True), caplog.at_level(logging.WARNING, logger="bot"):
        lq._apply_loaded_quota(loaded)
        quota = copy.deepcopy(lq.GLOBAL_QUOTA)

    assert "Skip provider gemini" in caplog.text
    assert "gemini" not in quota
    assert set(quota["groq"]) == {"ok"}
    assert quota["groq"]["ok"] == {"used": 0, "exhausted_at": None, "neurons": 0.0}
    assert quota[lq.USER_DAILY_KEY] == {"3": {"total": 1, "gemini": 0, "tts": 0, "draw": 0, "bonus": 0}}
    assert quota[lq.STATS_KEY]["messages_received"] == 0
    assert quota[lq.STATS_KEY]["answers_sent"] == 3
    assert quota[lq.SEARCH_USAGE_KEY] == {"month": "", "calls": 0}
    assert quota[lumen_chat_state.BANNED_KEY] == {"6": 10}
    assert quota[lumen_chat_state.BAN_META_KEY] == {
        "6": {"reason": "spam", "username": "user", "name": "Name"},
    }
    assert quota[lumen_chat_state.TRACE_OPTOUT_KEY] == {"10": 2.5}
    assert quota[lumen_chat_state.TRACE_CLEAN_AFTER_KEY] == {}
    assert quota["last_storage_write_ts"] == 123.5


def test_apply_loaded_quota_defaults_non_dict_search_usage_and_ignores_bool_timestamp():
    loaded = {
        lq.SEARCH_USAGE_KEY: ["bad"],
        "last_storage_write_ts": True,
    }
    with patch.dict(lq.GLOBAL_QUOTA, {}, clear=True):
        lq._apply_loaded_quota(loaded)
        quota = copy.deepcopy(lq.GLOBAL_QUOTA)
    assert quota[lq.SEARCH_USAGE_KEY] == {"month": "", "calls": 0}
    assert "last_storage_write_ts" not in quota


def test_merge_recovered_quota_handles_dirty_local_shapes_and_month_rules(monkeypatch, caplog):
    monkeypatch.setattr(lq, "_merge_consent_maps", lambda local: None)
    remote = {
        "quota_day": DAY,
        lq.USER_DAILY_KEY: {
            "1": {"total": 1, "gemini": 0, "tts": 0, "draw": 0, "bonus": 1},
        },
        lq.STATS_KEY: {"messages_received": 1, "answers_sent": 0},
        lq.SEARCH_USAGE_KEY: {"month": "2026-11", "calls": 5},
        "gemini": {
            "m": {"used": 1, "neurons": 1.0, "exhausted_at": 10.0, "cooldown_until": None},
        },
        "groq": {"keep": {"used": 1}},
    }
    local = {
        "quota_day": DAY,
        lq.USER_DAILY_KEY: {
            "1": {"total": "bad", "gemini": 0, "tts": 0, "draw": 0, "bonus": "bad"},
            "2": "not-a-dict",
        },
        lq.STATS_KEY: {"messages_received": "bad", "answers_sent": 2},
        lq.SEARCH_USAGE_KEY: {"month": "2026-12", "calls": 9},
        "gemini": {
            "m": {"used": "bad", "neurons": "bad", "exhausted_at": "bad", "cooldown_until": "bad"},
            "broken": "not-a-dict",
        },
        "groq": "not-a-dict",
    }
    with patch.dict(lq.GLOBAL_QUOTA, remote, clear=True):
        assert lq._merge_recovered_quota(local) is True
        merged = copy.deepcopy(lq.GLOBAL_QUOTA)

    assert merged[lq.USER_DAILY_KEY]["1"] == {"total": 1, "gemini": 0, "tts": 0, "draw": 0, "bonus": 1}
    assert "2" not in merged[lq.USER_DAILY_KEY]
    assert merged[lq.STATS_KEY]["messages_received"] == 1
    assert merged[lq.STATS_KEY]["answers_sent"] == 2
    assert merged[lq.SEARCH_USAGE_KEY] == {"month": "2026-12", "calls": 9}
    assert merged["gemini"]["m"] == {"used": 1, "neurons": 1.0, "exhausted_at": 10.0, "cooldown_until": None}
    assert merged["groq"] == {"keep": {"used": 1}}


def test_merge_recovered_quota_uses_max_calls_for_same_search_month(monkeypatch):
    monkeypatch.setattr(lq, "_merge_consent_maps", lambda local: None)
    remote = {
        "quota_day": DAY,
        lq.SEARCH_USAGE_KEY: {"month": "2026-12", "calls": 5},
    }
    local = {
        "quota_day": DAY,
        lq.SEARCH_USAGE_KEY: {"month": "2026-12", "calls": 12},
    }
    with patch.dict(lq.GLOBAL_QUOTA, remote, clear=True):
        assert lq._merge_recovered_quota(local) is True
        assert lq.GLOBAL_QUOTA[lq.SEARCH_USAGE_KEY] == {"month": "2026-12", "calls": 12}


def test_merge_recovered_quota_ignores_malformed_search_usage(monkeypatch):
    monkeypatch.setattr(lq, "_merge_consent_maps", lambda local: None)
    remote = {"quota_day": DAY, lq.SEARCH_USAGE_KEY: {"month": "2026-12", "calls": 5}}
    local = {"quota_day": DAY, lq.SEARCH_USAGE_KEY: {"month": "2026-12", "calls": "bad"}}
    with patch.dict(lq.GLOBAL_QUOTA, remote, clear=True):
        assert lq._merge_recovered_quota(local) is True
        assert lq.GLOBAL_QUOTA[lq.SEARCH_USAGE_KEY] == {"month": "2026-12", "calls": 5}


def test_merge_consent_maps_creates_missing_remote_bucket_and_skips_bad_stamps(monkeypatch):
    monkeypatch.setattr(lumen_chat_state, "_trim_consent_map", lambda bucket: None)
    local = {
        lumen_chat_state.TRACE_OPTOUT_KEY: {"5": 4.0},
        lumen_chat_state.TRACE_CLEAN_AFTER_KEY: {"5": 2.0, "6": "bad"},
    }
    with patch.dict(lq.GLOBAL_QUOTA, {}, clear=True):
        lq._merge_consent_maps(local)
        assert lq.GLOBAL_QUOTA[lumen_chat_state.TRACE_OPTOUT_KEY] == {"5": 4.0}
        assert lq.GLOBAL_QUOTA[lumen_chat_state.TRACE_CLEAN_AFTER_KEY] == {"5": 2.0}


def test_restore_local_recreates_missing_ban_and_meta_buckets(monkeypatch):
    monkeypatch.setattr(lq, "MAX_USER_DAILY_KEYS", 1)
    monkeypatch.setattr(lq, "_merge_consent_maps", lambda local: None)
    used = {"total": 1, "gemini": 0, "tts": 0, "draw": 0, "bonus": 0}
    local = {"quota_day": DAY, lq.USER_DAILY_KEY: {"1": dict(used)}}
    remote = {
        "quota_day": DAY,
        lq.USER_DAILY_KEY: {"2": dict(used)},
        lumen_chat_state.BANNED_KEY: {"9": 10},
        lumen_chat_state.BAN_META_KEY: {"9": {"reason": "remote"}},
    }
    with patch.dict(lq.GLOBAL_QUOTA, remote, clear=True):
        monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", True)
        assert lq._merge_recovered_quota(local) is False
        restored = copy.deepcopy(lq.GLOBAL_QUOTA)
    assert restored[lumen_chat_state.BANNED_KEY] == {"9": 10}
    assert restored[lumen_chat_state.BAN_META_KEY] == {"9": {"reason": "remote"}}


def test_reset_quota_if_new_day_survives_malformed_daily_entries(monkeypatch):
    monkeypatch.setattr(lumen_state_storage, "_current_quota_day", lambda: "2026-12-14")
    monkeypatch.setattr(lumen_state_storage, "_quota_day_reset_in_sec", lambda: 100)
    quota = {
        "quota_day": "2026-12-13",
        lq.USER_DAILY_KEY: {
            "1": {"total": 3, "gemini": 1, "tts": 1, "draw": 1, "bonus": 2},
            "2": {"total": 1, "bonus": "bad"},
            "3": "not-a-dict",
        },
        lq.STATS_KEY: {"messages_received": 4, "answers_sent": 2, "all_failed": 1, "fallbacks": 1, "daily_limit_denials": 1},
    }
    with patch.dict(lq.GLOBAL_QUOTA, quota, clear=True):
        lq._reset_quota_if_new_day(force=True)
        assert lq.GLOBAL_QUOTA["quota_day"] == "2026-12-14"
        assert lq.GLOBAL_QUOTA[lq.USER_DAILY_KEY] == {
            "1": {"total": 0, "gemini": 0, "tts": 0, "draw": 0, "bonus": 2},
        }
        assert all(lq.GLOBAL_QUOTA[lq.STATS_KEY][field] == 0 for field in lq._STATS_FIELDS)


def test_image_neurons_total_counts_bad_or_non_finite_weights_by_usage(monkeypatch):
    monkeypatch.setattr(lq, "_reset_quota_if_new_day", lambda: None)
    quota = {
        "image": {
            "a": "not-a-dict",
            "b": {"neurons": float("nan"), "used": 2},
            "c": {"neurons": "bad", "used": "bad"},
        },
    }
    with patch.dict(lq.GLOBAL_QUOTA, quota, clear=True):
        assert lq._image_neurons_total() == 2 * lq.IMAGE_UNIT_NEURONS


def test_image_provider_block_reason_handles_budget_and_garbage_cooldown(monkeypatch):
    monkeypatch.setattr(lq, "_reset_quota_if_new_day", lambda: None)
    quota = {"image": {
        "budget": {"exhausted_at": 123},
        "garbage": {"cooldown_until": "not-a-number"},
        "cooldown": {"cooldown_until": time.time() + 3600},
    }}
    with patch.dict(lq.GLOBAL_QUOTA, quota, clear=True):
        assert lq._image_provider_block_reason("budget") == "budget"
        assert lq._image_provider_block_reason("garbage") is None
        assert lq._image_provider_block_reason("cooldown") == "cooldown"
        assert lq._image_provider_block_reason("missing") is None


def test_recover_global_quota_async_returns_true_already_loaded(monkeypatch):
    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", False)
    assert asyncio.run(lq.recover_global_quota_async()) is True


def test_recover_global_quota_async_surfaces_retry_exception(monkeypatch, caplog):
    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", True)
    monkeypatch.setattr(lq, "_quota_recovery_due", lambda: True)
    monkeypatch.setattr(lumen_chat_state, "recover_global_quota", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    resets = []
    monkeypatch.setattr(lq, "_reset_quota_if_new_day", lambda **kw: resets.append(kw))
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert asyncio.run(lq.recover_global_quota_async()) is False
    assert lumen_chat_state._quota_load_failed is True
    assert "Retry failed: boom" in caplog.text
    assert resets == [{}]


def test_recover_global_quota_async_rejects_invalid_snapshot_result(monkeypatch, caplog):
    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", True)
    monkeypatch.setattr(lq, "_quota_recovery_due", lambda: True)
    monkeypatch.setattr(lumen_chat_state, "recover_global_quota", lambda: "not-a-dict")
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert asyncio.run(lq.recover_global_quota_async()) is False
    assert lumen_chat_state._quota_load_failed is True
    assert "Retry returned an invalid quota snapshot" in caplog.text


def test_recover_global_quota_read_only_returns_value_and_exception(monkeypatch):
    token = lq._quota_recovery_read_only.set(True)
    try:
        monkeypatch.setattr(lq, "_read_global_quota", lambda: {"ok": 1})
        assert lq.recover_global_quota() == {"ok": 1}
        error = RuntimeError("read failed")
        monkeypatch.setattr(lq, "_read_global_quota", lambda: (_ for _ in ()).throw(error))
        assert lq.recover_global_quota() is error
    finally:
        lq._quota_recovery_read_only.reset(token)


def test_recover_global_quota_short_circuits_and_handles_load_exception(monkeypatch, caplog):
    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", False)
    assert lq.recover_global_quota() is True
    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", True)
    monkeypatch.setattr(lq, "_quota_recovery_due", lambda: False)
    assert lq.recover_global_quota() is False
    monkeypatch.setattr(lq, "_quota_recovery_due", lambda: True)
    monkeypatch.setattr(lq, "load_global_quota", lambda: (_ for _ in ()).throw(RuntimeError("disk down")))
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lq.recover_global_quota() is False
    assert "Retry failed: disk down" in caplog.text


def test_save_global_quota_reports_storage_failure(monkeypatch, caplog):
    monkeypatch.setattr(lumen_chat_state, "_quota_load_failed", False)
    monkeypatch.setattr(lumen_chat_state, "_storage_write_text", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lq.save_global_quota() is False
    assert "Failed to save global quota" in caplog.text


def test_record_user_daily_counts_reserved_tts_once_and_survives_capacity_refusal(monkeypatch, caplog):
    monkeypatch.setattr(lq, "_reset_quota_if_new_day", lambda **kw: None)
    monkeypatch.setattr(lumen_chat_state, "_is_owner", lambda uid: False)
    monkeypatch.setattr(lumen_chat_state, "mark_quota_dirty", lambda: None)
    reservation = lq._UserDailyReservation(user_id=7, quota_day=DAY, total=1, tts=0, draw=0)
    quota = {
        "quota_day": DAY,
        lq.USER_DAILY_KEY: {
            "7": {"total": 1, "gemini": 0, "tts": 0, "draw": 0, "bonus": 0},
        },
    }
    token = lq._user_daily_reservation.set(reservation)
    try:
        with patch.dict(lq.GLOBAL_QUOTA, quota, clear=True):
            lq._record_user_daily(7, tts=True)
            entry = lq.GLOBAL_QUOTA[lq.USER_DAILY_KEY]["7"]
            assert reservation.claimed is True
            assert reservation.tts_counted is True
            assert entry == {"total": 1, "gemini": 0, "tts": 1, "draw": 0, "bonus": 0}
    finally:
        lq._user_daily_reservation.reset(token)

    monkeypatch.setattr(lq, "_user_daily_entry", lambda uid: (_ for _ in ()).throw(lq._UserDailyCapacityError()))
    token = lq._user_daily_reservation.set(
        lq._UserDailyReservation(user_id=8, quota_day=DAY, total=1, tts=0, draw=0)
    )
    try:
        with patch.dict(lq.GLOBAL_QUOTA, {"quota_day": DAY}, clear=True), caplog.at_level(logging.WARNING, logger="bot"):
            lq._record_user_daily(8)
            token2 = lq._user_daily_reservation.set(None)
            try:
                lq._record_user_daily(9)
            finally:
                lq._user_daily_reservation.reset(token2)
    finally:
        lq._user_daily_reservation.reset(token)
    assert caplog.text.count("Daily user capacity reached") == 2

def test_record_user_daily_does_not_double_count_reserved_tts(monkeypatch):
    monkeypatch.setattr(lq, "_reset_quota_if_new_day", lambda **kw: None)
    monkeypatch.setattr(lumen_chat_state, "_is_owner", lambda uid: False)
    monkeypatch.setattr(lumen_chat_state, "mark_quota_dirty", lambda: None)
    reservation = lq._UserDailyReservation(user_id=7, quota_day=DAY, total=1, tts=1, draw=0)
    token = lq._user_daily_reservation.set(reservation)
    quota = {
        "quota_day": DAY,
        lq.USER_DAILY_KEY: {
            "7": {"total": 1, "gemini": 0, "tts": 1, "draw": 0, "bonus": 0},
        },
    }
    try:
        with patch.dict(lq.GLOBAL_QUOTA, quota, clear=True):
            lq._record_user_daily(7, tts=True)
            assert reservation.claimed is True
            assert reservation.tts_counted is True
            assert reservation.tts == 0
            assert lq.GLOBAL_QUOTA[lq.USER_DAILY_KEY]["7"] == {
                "total": 1, "gemini": 0, "tts": 1, "draw": 0, "bonus": 0,
            }
    finally:
        lq._user_daily_reservation.reset(token)
