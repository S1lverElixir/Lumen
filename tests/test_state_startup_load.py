"""Startup load of chat state: a transient storage read is retried before the fail-closed
guards freeze a chat, the index or the whole state."""
import json
from unittest.mock import patch

from lumen import chat_state as lcs
from lumen import state_storage as lss

CID = 990421


def _snapshot(text: str = "привет") -> str:
    return json.dumps(lss._serialize_chat_state(
        {"history": [{"role": "user", "content": text}], "lang": "ru"},
    ))


def _reader(fail_once: set[str], calls: dict[str, int], *, chat_ids=(CID,), always_fail_chats=False):
    """A storage reader that raises once per key in fail_once, then serves a per-chat store."""
    def fake_read(key, path):
        name = str(key)
        calls[name] = calls.get(name, 0) + 1
        if name in fail_once and calls[name] == 1:
            raise RuntimeError("upstash 429")
        if name == lcs.CHAT_INDEX_KEY:
            return json.dumps(list(chat_ids))
        for chat_id in chat_ids:
            if name == lcs._chat_storage_key(chat_id):
                if always_fail_chats:
                    raise RuntimeError("upstash down")
                return _snapshot()
        return None

    return fake_read


def _load(fake_read):
    with patch("lumen.chat_state._storage_read_text", side_effect=fake_read):
        lcs.load_state_from_disk()


def _cleanup(*chat_ids):
    for chat_id in chat_ids:
        lcs.chat_state.pop(chat_id, None)
        lcs._chat_snapshot_unloaded.discard(chat_id)
        lcs._index_extra_ids.discard(chat_id)
    lcs._state_load_failed = False
    lcs._replacement_journal_load_failed = False


def test_transient_chat_read_failure_is_retried_and_the_chat_loads():
    # One failed request inside the fan-out used to freeze the chat for the whole process
    # lifetime: its history was hidden from the person and never saved until a redeploy.
    calls: dict[str, int] = {}
    try:
        _load(_reader({lcs._chat_storage_key(CID)}, calls))
        assert lcs.chat_state[CID]["history"] == [{"role": "user", "content": "привет"}]
        assert CID not in lcs._chat_snapshot_unloaded
        assert calls[lcs._chat_storage_key(CID)] == 2
    finally:
        _cleanup(CID)


def test_transient_index_read_failure_is_retried_instead_of_the_legacy_fallback():
    # A single 429 on the index sent loading into the legacy blob and kept every indexed
    # chat quarantined; the retry keeps the normal path.
    calls: dict[str, int] = {}
    try:
        _load(_reader({lcs.CHAT_INDEX_KEY}, calls))
        assert lcs._state_load_failed is False
        assert calls[lcs.CHAT_INDEX_KEY] == 2
        assert lcs.chat_state[CID]["lang"] == "ru"
        assert CID not in lcs._chat_snapshot_unloaded
    finally:
        _cleanup(CID)


def test_transient_journal_read_failure_is_retried_instead_of_loading_nothing():
    # An unreadable journal means "load nothing and block every write": worth one more
    # attempt before the whole bot runs without its chats.
    calls: dict[str, int] = {}
    try:
        _load(_reader({lcs.CHAT_REPLACEMENTS_KEY}, calls))
        assert lcs._replacement_journal_load_failed is False
        assert calls[lcs.CHAT_REPLACEMENTS_KEY] == 2
        assert lcs.chat_state[CID]["history"] == [{"role": "user", "content": "привет"}]
    finally:
        _cleanup(CID)


def test_persistent_read_failure_still_freezes_the_chat_after_the_last_attempt():
    # Retrying never weakens the guard: storage that stays down leaves the chat quarantined
    # exactly as before, after the last attempt and not more.
    calls: dict[str, int] = {}
    try:
        _load(_reader(set(), calls, always_fail_chats=True))
        assert CID not in lcs.chat_state
        assert CID in lcs._chat_snapshot_unloaded
        assert calls[lcs._chat_storage_key(CID)] == lcs._STARTUP_READ_ATTEMPTS
    finally:
        _cleanup(CID)


def test_retries_share_a_budget_so_a_dead_backend_costs_seconds_not_minutes():
    # Thousands of chats at 2.5 s of backoff each would turn an outage into a hang: after the
    # budget is spent, the remaining keys get one attempt, as they always did.
    chat_ids = tuple(990500 + i for i in range(12))
    calls: dict[str, int] = {}
    try:
        _load(_reader(set(), calls, chat_ids=chat_ids, always_fail_chats=True))
        attempts = sum(calls.get(lcs._chat_storage_key(cid), 0) for cid in chat_ids)
        assert attempts == len(chat_ids) + lcs._STARTUP_READ_RETRY_BUDGET
        assert all(cid in lcs._chat_snapshot_unloaded for cid in chat_ids)
    finally:
        _cleanup(*chat_ids)


def test_optout_of_a_journal_restored_chat_survives_the_quota_load():
    # The quota snapshot replaces the consent maps wholesale. A chat recovered from the
    # replacement journal merges its own opt-out into those maps, so a quota load that runs
    # afterwards used to re-enable trace collection for that chat until the next restart.
    from lumen import quotas as lq

    cid = 990781
    generation = "11111111111111111111111111111111"
    snapshot = json.loads(_snapshot())
    snapshot["replacement_generation"] = generation
    snapshot["trace_optout"] = 4102444800.0

    def fake_read(key, path):
        name = str(key)
        if name == lcs.CHAT_REPLACEMENTS_KEY:
            return json.dumps({
                "schema_version": lcs.CHAT_REPLACEMENT_SCHEMA_VERSION,
                "pending": {str(cid): generation},
            })
        if name == lcs._chat_storage_key(cid):
            return json.dumps(snapshot)
        if name == lcs.CHAT_INDEX_KEY:
            return json.dumps([])
        return None

    def fake_quota_load():
        # A stored snapshot without this chat's opt-out: the opt-out exists only in the
        # journaled chat snapshot.
        lq._apply_loaded_quota({lcs.TRACE_OPTOUT_KEY: {}})
        return True

    saved_maps = {name: lq.GLOBAL_QUOTA.get(name) for name in (lcs.TRACE_OPTOUT_KEY, lcs.TRACE_CLEAN_AFTER_KEY)}
    lcs._replacement_generations[cid] = generation
    try:
        with patch("lumen.chat_state._storage_read_text", side_effect=fake_read), \
                patch.object(lq, "load_global_quota", side_effect=fake_quota_load):
            lcs.load_state_from_disk()
        assert str(cid) in lcs._trace_optout_map()
        assert lcs._collection_enabled(cid) is False
    finally:
        lcs._replacement_generations.pop(cid, None)
        _cleanup(cid)
        for name, value in saved_maps.items():
            if value is None:
                lq.GLOBAL_QUOTA.pop(name, None)
            else:
                lq.GLOBAL_QUOTA[name] = value

def test_restore_drops_lone_surrogates_so_later_saves_can_encode():
    # json accepts a "\ud800" escape; the strict UTF-8 write does not, so one restored string
    # used to freeze every later save of that chat.
    from lumen import state_storage as lss

    cid = 990782
    snapshot = lss._serialize_chat_state({
        "history": [{"role": "user", "content": "bad " + chr(0xD800)}], "lang": "ru",
    })
    lcs._restore_single_chat(cid, snapshot)
    try:
        restored = lcs.chat_state[cid]["history"][0]["content"]
        # The lone surrogate is gone; the surrounding whitespace is kept, like in
        # every other clean record (audit 16.12.2026: the restore must not rewrite
        # a record that needs no repair).
        assert restored == "bad "
        assert not any(0xD800 <= ord(char) <= 0xDFFF for char in restored)
        json.dumps(lss._serialize_chat_state(lcs.chat_state[cid]), ensure_ascii=False).encode("utf-8")
    finally:
        lcs.chat_state.pop(cid, None)
