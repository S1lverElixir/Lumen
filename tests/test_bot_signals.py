"""Graceful SIGTERM/SIGINT handling around uvicorn shutdown."""

import signal
import threading
from types import SimpleNamespace

import bot


def test_capture_signals_installs_exit_handlers_and_restores_them(monkeypatch):
    server = SimpleNamespace(should_exit=False)
    installed = []
    restored = []

    def fake_signal(sig, handler):
        if callable(handler):
            installed.append((sig, handler))
            return f"previous-{sig}"
        restored.append((sig, handler))
        return handler

    monkeypatch.setattr(signal, "signal", fake_signal)
    with bot._capture_signals_gracefully(server):
        assert [sig for sig, _ in installed] == [signal.SIGINT, signal.SIGTERM]
        stop_handler = dict(installed)[signal.SIGTERM]
        stop_handler(signal.SIGTERM, None)
        assert server.should_exit is True

    assert restored == [
        (signal.SIGINT, f"previous-{signal.SIGINT}"),
        (signal.SIGTERM, f"previous-{signal.SIGTERM}"),
    ]


def test_capture_signals_is_noop_on_non_main_thread(monkeypatch):
    calls = []
    monkeypatch.setattr(signal, "signal", lambda *a: calls.append(a))
    errors = []

    def scenario():
        try:
            server = SimpleNamespace(should_exit=False)
            with bot._capture_signals_gracefully(server):
                pass
            assert server.should_exit is False
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=scenario)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == []
    assert calls == []


def test_capture_signals_ignores_unsupported_signal_install_and_restore(monkeypatch):
    server = SimpleNamespace(should_exit=False)

    def broken_signal(sig, handler):
        raise OSError("signal not supported")

    monkeypatch.setattr(signal, "signal", broken_signal)
    with bot._capture_signals_gracefully(server):
        assert server.should_exit is False

def test_capture_signals_suppresses_restore_failure(monkeypatch):
    server = SimpleNamespace(should_exit=False)

    restore_attempts = []

    def fake_signal(sig, handler):
        if callable(handler):
            return f"previous-{sig}"
        restore_attempts.append((sig, handler))
        raise OSError("restore failed")

    monkeypatch.setattr(signal, "signal", fake_signal)
    with bot._capture_signals_gracefully(server):
        assert server.should_exit is False
    assert restore_attempts == [
        (signal.SIGINT, f"previous-{signal.SIGINT}"),
        (signal.SIGTERM, f"previous-{signal.SIGTERM}"),
    ]
