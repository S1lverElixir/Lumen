"""tests/test_reliability_shutdown.py — shutdown reliability contracts.

Two failure modes of the restart path, both proven locally with fakes:

* the final state flush ran through asyncio.to_thread: the 15 s wait_for
  cancelled only the await, the worker thread kept going, and asyncio.run()
  joins the default executor when the loop closes — so a storage backend that
  stopped answering kept the process alive until every dirty chat had been
  written (one 10 s Upstash call each). The container was killed in the middle
  of that, and the chats written after the kill point were lost.
* the drain cancelled the pending update tasks and then waited for them without
  a bound. A cancelled task still runs its own cleanup (Telegram calls with a
  45 s budget each), so the shutdown — and with it the final flush — waited for
  minutes.
"""
import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import bot
from lumen import chat_state as lumen_chat_state

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_final_flush_does_not_keep_the_process_alive(monkeypatch):
    """A stuck final flush must not extend the life of the process.

    The old code ran the flush through asyncio.to_thread: the wait_for
    cancelled only the await, and the loop close joined the default executor,
    so the interpreter stayed alive for the whole (unbounded) flush.
    """
    monkeypatch.setattr(lumen_chat_state, "_flush_state_now", lambda: time.sleep(5))

    async def _run():
        bot._run_bounded_blocking(
            lumen_chat_state._flush_state_now, 0.5, name="final_state_flush",
        )

    started = time.monotonic()
    asyncio.run(_run())
    elapsed = time.monotonic() - started
    assert elapsed < 3.0, (
        f"the shutdown waited {elapsed:.1f}s for a stuck final flush; "
        "the platform kills the container mid-flush and the rest is lost"
    )


def test_stuck_final_flush_does_not_keep_the_process_alive(tmp_path):
    """End to end: a process whose final flush hangs must still be able to exit.

    A non-daemon worker thread (or asyncio.to_thread, whose default executor is
    joined when the loop closes) keeps the interpreter alive until the flush
    ends. On the platform that means the container is killed mid-flush and the
    chats written after that point are lost.
    """
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import sys, time\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "import bot\n"
        "from lumen import chat_state as lcs\n"
        "lcs._flush_state_now = lambda: time.sleep(30)\n"
        "bot._run_bounded_blocking(lcs._flush_state_now, 0.5, name='final_state_flush')\n"
        "print('exiting')\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env.update({
        "BOT_TOKEN": "test-token-not-real",
        "GEMINI_API_KEY": "test-key-not-real",
        "STATE_DIR": str(tmp_path / "state"),
        "BOT_LOG_PATH": str(tmp_path / "bot.log"),
    })
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, str(probe)], cwd=str(REPO_ROOT), env=env,
            timeout=20, capture_output=True, text=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise AssertionError(
            "the process stayed alive for a stuck final flush; "
            "the container is killed mid-flush and the rest of the state is lost"
        ) from exc
    elapsed = time.monotonic() - started
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert elapsed < 15.0, f"the process took {elapsed:.1f}s to exit"


def test_final_flush_reports_a_failure_without_raising(monkeypatch):
    """A failing final flush is logged, not raised: the shutdown must continue."""

    def _boom():
        raise RuntimeError("storage is down")

    monkeypatch.setattr(lumen_chat_state, "_flush_state_now", _boom)
    try:
        finished = bot._run_bounded_blocking(
            lumen_chat_state._flush_state_now, 1.0, name="final_state_flush",
        )
    except Exception as exc:  # pragma: no cover - the failure path must not raise
        raise AssertionError(f"the final flush must not raise: {exc!r}") from exc
    assert finished is True


def test_drain_inflight_tasks_does_not_wait_for_cancelled_cleanup(monkeypatch):
    """Cancelling a task does not stop its cleanup; the drain must not wait for it."""
    bot._inflight_tasks.clear()
    original_timeout = bot.INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC
    bot.INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC = 0.05

    async def slow_cleanup():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            # The real stream cleanup sends Telegram messages after the cancel.
            await asyncio.sleep(5)
            raise

    async def _run():
        bot._track_inflight_task(asyncio.create_task(slow_cleanup()))
        started = time.monotonic()
        await bot._drain_inflight_tasks()
        return time.monotonic() - started

    try:
        elapsed = asyncio.run(_run())
    finally:
        bot.INFLIGHT_TASKS_SHUTDOWN_TIMEOUT_SEC = original_timeout
    assert elapsed < 2.0, (
        f"the drain waited {elapsed:.1f}s for a cancelled task's cleanup; "
        "the final state flush never starts before the container is killed"
    )
