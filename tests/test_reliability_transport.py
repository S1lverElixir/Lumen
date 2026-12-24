"""tests/test_reliability_transport.py — the media relay watchdog.

The watchdog is the only thing that moves the media relay away from a dead
node. Its loop had no exception guard and no done-callback: one failing probe
ended the failover for the rest of the process lifetime, silently - the bot kept
pushing media through a dead relay until the next restart.
"""
import asyncio
import logging

import pytest

from lumen import transport_calls as lumen_transport_calls


def test_media_relay_watchdog_survives_a_failing_tick(monkeypatch, caplog):
    """A failed tick is logged and the loop continues."""
    calls = []

    async def failing_probe(base):
        calls.append(base)
        if len(calls) >= 3:
            raise asyncio.CancelledError
        raise RuntimeError("probe exploded")

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(lumen_transport_calls, "_probe_telegram_base", failing_probe)
    monkeypatch.setattr(lumen_transport_calls, "_media_base_url", "https://relay.example")
    monkeypatch.setattr(lumen_transport_calls.asyncio, "sleep", _no_sleep)

    with caplog.at_level(logging.WARNING, logger="bot"):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(lumen_transport_calls._telegram_media_relay_watchdog())

    assert len(calls) >= 3, (
        f"the watchdog stopped after {len(calls)} tick(s): one failed probe ended "
        "the media relay failover for the whole process lifetime"
    )
    assert "watchdog tick failed" in caplog.text, (
        "the failed tick left no log record: the death of the watchdog was invisible"
    )
