"""tests/test_reliability_repair.py — a chat with an unreadable snapshot.

Such a chat was frozen for the whole process lifetime: every new message of
that chat was answered from an empty history and never saved, so the loss grew
without bound. Now the unreadable copy is kept aside (a tool can still salvage
it) and the chat continues like a chat whose key is missing.
"""
import json
from unittest.mock import patch

from lumen import chat_state as lumen_chat_state


def test_unreadable_snapshot_is_preserved_aside():
    """The copy is written to its own key, so overwriting the chat loses nothing."""
    chat_id = 999601
    raw = "{not json"
    with patch("lumen.chat_state._storage_write_text") as writer:
        assert lumen_chat_state._preserve_corrupt_snapshot(chat_id, raw) is True
    writer.assert_called_once()
    key, _path, text = writer.call_args[0]
    assert key == f"lumen:chat:{chat_id}:corrupt"
    assert text == raw


def test_empty_copy_is_not_preserved():
    """Nothing to keep: no write, and the chat stays frozen."""
    with patch("lumen.chat_state._storage_write_text") as writer:
        assert lumen_chat_state._preserve_corrupt_snapshot(999602, None) is False
        assert lumen_chat_state._preserve_corrupt_snapshot(999602, "") is False
    writer.assert_not_called()


def test_chat_with_unreadable_snapshot_lives_again():
    """The chat is released, stays in the index and gets a fresh snapshot."""
    chat_id = 999603
    good = 999604
    remote = {
        lumen_chat_state.CHAT_INDEX_KEY: json.dumps([good, chat_id]),
        f"lumen:chat:{good}": json.dumps({"history": [{"role": "user", "content": "keep"}]}),
        f"lumen:chat:{chat_id}": "{not json",
    }
    orig = (
        set(lumen_chat_state._chat_snapshot_unloaded),
        set(lumen_chat_state._chat_snapshot_missing),
        set(lumen_chat_state._index_extra_ids),
        set(lumen_chat_state._dirty_chat_ids),
    )
    try:
        lumen_chat_state.chat_state.pop(good, None)
        lumen_chat_state.chat_state.pop(chat_id, None)
        with patch("lumen.chat_state._storage_read_text", side_effect=lambda key, path: remote.get(key)), \
                patch("lumen.quotas.load_global_quota"), \
                patch("lumen.chat_state._storage_write_text") as writer:
            lumen_chat_state.load_state_from_disk()
            preserved = [
                call for call in writer.call_args_list
                if call[0][0] == f"lumen:chat:{chat_id}:corrupt"
            ]
        assert preserved, "the unreadable copy was not kept aside"
        assert preserved[0][0][2] == "{not json"
        assert chat_id not in lumen_chat_state._chat_snapshot_unloaded, (
            "the chat stayed frozen: every new message of it was lost"
        )
        assert chat_id in lumen_chat_state._index_extra_ids
        assert chat_id in lumen_chat_state._dirty_chat_ids, (
            "no fresh snapshot is written for the released chat"
        )
        assert lumen_chat_state.chat_state[good]["history"] == [{"role": "user", "content": "keep"}]
    finally:
        (lumen_chat_state._chat_snapshot_unloaded,
         lumen_chat_state._chat_snapshot_missing,
         lumen_chat_state._index_extra_ids,
         lumen_chat_state._dirty_chat_ids) = orig
        lumen_chat_state.chat_state.pop(good, None)
        lumen_chat_state.chat_state.pop(chat_id, None)
