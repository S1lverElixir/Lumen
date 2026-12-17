"""Regression tests for the bug hunt round 4 (2026-12-17)."""

import time
from unittest.mock import patch

from lumen import chat_state as lumen_chat_state
from lumen import quotas as lq


def test_merge_consent_maps_keeps_newer_local_optout():
    # During a quota outage the person can turn collection on and then off again:
    # local holds optout=now, clean=now-10, while the last remote snapshot still
    # has an older optout. The merge must keep the newer opt-out, not the older
    # remote one that the clean-after pass then lifts.
    now = time.time()
    local = {
        lumen_chat_state.TRACE_OPTOUT_KEY: {"42": now},
        lumen_chat_state.TRACE_CLEAN_AFTER_KEY: {"42": now - 10},
    }
    with patch.dict(lq.GLOBAL_QUOTA, {
        lumen_chat_state.TRACE_OPTOUT_KEY: {"42": now - 20},
        lumen_chat_state.TRACE_CLEAN_AFTER_KEY: {},
    }, clear=True):
        lq._merge_consent_maps(local)
        assert lq.GLOBAL_QUOTA[lumen_chat_state.TRACE_OPTOUT_KEY].get("42") == now
