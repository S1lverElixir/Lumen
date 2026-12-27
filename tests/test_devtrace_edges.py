"""Devtrace privacy scrubbing, writer rotation and export/tail edge branches."""

import io
import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from pathlib import Path

from lumen import devtrace as dt


def test_trace_salt_explicit_and_broken_config_import(monkeypatch):
    monkeypatch.setenv("DEV_TRACE_SALT", " share-salt ")
    assert dt._trace_salt() == "share-salt"
    monkeypatch.setenv("DEV_TRACE_SALT", "")
    import lumen
    monkeypatch.delattr(lumen, "config", raising=False)
    monkeypatch.setitem(sys.modules, "lumen.config", None)
    assert dt._trace_salt() == ""


def test_make_private_best_effort_on_posix(monkeypatch, tmp_path):
    target = tmp_path / "trace.jsonl"
    target.write_text("x", encoding="utf-8")
    calls = []
    monkeypatch.setattr(dt.os, "name", "posix")
    monkeypatch.setattr(dt.os, "chmod", lambda path, mode: calls.append((path, mode)))
    dt._make_private(target)
    assert calls == [(target, 0o600)]

    def broken_chmod(path, mode):
        raise OSError("denied")

    monkeypatch.setattr(dt.os, "chmod", broken_chmod)
    dt._make_private(target)


def test_collection_gate_and_trace_path_defaults(monkeypatch, tmp_path, caplog):
    import lumen.chat_state as lcs

    monkeypatch.setattr(lcs, "_collection_settings_available", lambda: (_ for _ in ()).throw(RuntimeError("q")))
    assert dt.enabled() is False
    assert dt._collection_allowed("not-int") is False
    assert dt._collection_allowed(True) is False
    monkeypatch.setattr(lcs, "_collection_enabled", lambda chat_id: (_ for _ in ()).throw(RuntimeError("boom")))
    assert dt._collection_allowed(5) is False
    monkeypatch.setattr(lcs, "_collection_enabled", lambda chat_id: chat_id == 5)
    assert dt._collection_allowed(5) is True

    monkeypatch.setenv("DEV_TRACE_PATH", "")
    log_path = tmp_path / "bot.log"
    monkeypatch.setenv("BOT_LOG_PATH", str(log_path))
    assert dt.trace_path() == tmp_path / "devtrace.jsonl"
    monkeypatch.setenv("DEV_TRACE_MAX_BYTES", "bad")
    assert dt.max_bytes() == dt._DEFAULT_MAX_BYTES
    monkeypatch.setenv("DEV_TRACE_MAX_BYTES", "100")
    assert dt.max_bytes() == dt._DEFAULT_MAX_BYTES
    assert dt._clip(12345, 3) == "123"


def test_current_secrets_handles_non_callable_getter():
    import bot
    original_getter = bot._current_log_secrets
    bot._current_log_secrets = None
    try:
        assert dt._current_secrets() == ()
    finally:
        bot._current_log_secrets = original_getter


def test_replace_mn_multi_ascii_and_overlapping_spans():
    assert dt._replace_mn_multi("abcd", ["bc", "cd"]) == "a<REDACTED>d"
    assert dt._replace_mn_multi("abcdef", ["bc"]) == "a<REDACTED>def"
    assert dt._replace_mn_multi("abc", ["a", "a"]) == "<REDACTED>bc"


def test_canonical_and_scan_last_ts_errors(tmp_path):
    assert dt._canonical_ts("not-a-timestamp") is None
    assert dt._canonical_ts("2026-13-99T99:99:99.000000+00:00") is None

    valid = json.dumps({"ts": "2026-01-01T00:00:00+00:00"}, ensure_ascii=False).encode("utf-8")
    bad = b"\xff\xfe not utf8\n"
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(valid + b"\n" + bad)
    assert dt._scan_last_ts(trace) == datetime.fromisoformat("2026-01-01T00:00:00+00:00")

    big = tmp_path / "big.jsonl"
    big.write_bytes(b"x" * ((1 << 20) + 100))
    assert dt._scan_last_ts(big) is None


def test_next_writer_ts_handles_ceiling_and_horizon_overflow(monkeypatch, tmp_path):
    path = tmp_path / "trace.jsonl"
    monkeypatch.setattr(dt, "_last_written_path", str(path))
    monkeypatch.setattr(dt, "_last_written_ts", datetime.max.replace(tzinfo=timezone.utc))
    monkeypatch.setattr(dt, "_clock_anomaly_last_ts", 0.0)
    result = dt._next_writer_ts(path)
    assert result == datetime.max.replace(tzinfo=timezone.utc)

    monkeypatch.setattr(dt, "_last_written_ts", None)
    monkeypatch.setattr(dt, "_FUTURE_HORIZON", timedelta.max)
    before = datetime.now(timezone.utc)
    result = dt._next_writer_ts(path)
    assert result >= before


def test_record_usable_limits():
    assert dt._record_usable({"x": float("nan")}) is False
    assert dt._record_usable({"x": "\ud800"}) is False
    assert dt._record_usable({str(i): i for i in range(20001)}) is False
    assert dt._record_usable([list(range(11000)), list(range(11000))]) is False
    assert dt._record_usable(object()) is False
    assert dt._record_usable({"text": "ok", "n": 1, "flag": True, "none": None}) is True


def test_decoded_lines_byte_limit_and_bad_utf8():
    assert list(dt._decoded_lines([b"abcdef\n", b"gh"], byte_limit=4)) == ["abcd"]
    lines = list(dt._decoded_lines([b"good\n\xff\nlast\n"]))
    assert lines == ["good", "last", ""]


def test_open_snapshot_skips_fstat_errors(monkeypatch, tmp_path):
    target = tmp_path / "trace.jsonl"
    target.write_text("x", encoding="utf-8")
    monkeypatch.setattr(dt, "os", SimpleNamespace(fstat=lambda fd: (_ for _ in ()).throw(OSError("stat failed"))))
    assert dt._open_snapshot([target]) == []


def test_append_rotates_and_rejects_too_larger_or_unusable_records(monkeypatch, tmp_path):
    trace = tmp_path / "trace.jsonl"
    monkeypatch.setattr(dt, "trace_path", lambda: trace)
    monkeypatch.setattr(dt, "_collection_allowed", lambda chat_id: True)
    monkeypatch.setattr(dt, "_last_written_path", "")
    monkeypatch.setattr(dt, "_last_written_ts", None)
    monkeypatch.setattr(dt, "max_bytes", lambda: 200)
    assert dt._append("inbound", {"chat_id": 1, "text": "hello"}) is True
    assert trace.exists()

    assert dt._append("inbound", {"chat_id": 1, "text": "\n" * 40000}) is False
    assert dt._append("inbound", {"chat_id": 1, "bad": object()}) is False

    trace.write_text("x" * 300 + "\n", encoding="utf-8")
    assert dt._append("inbound", {"chat_id": 1, "text": "second"}) is True
    assert trace.exists()
    assert (tmp_path / "trace.jsonl.1").exists()

    trace.write_bytes(b'{"partial": 1}')
    assert dt._append("inbound", {"chat_id": 1, "text": "after torn"}) is True
    raw = trace.read_bytes().replace(b"\r\n", b"\n")
    assert b'{"partial": 1}\n' in raw


def test_read_since_invalid_limit_horizon_and_oserror_file(monkeypatch, tmp_path):
    trace = tmp_path / "trace.jsonl"
    monkeypatch.setattr(dt, "trace_path", lambda: trace)
    assert dt.read_since(limit="bad") == []
    monkeypatch.setattr(dt, "_FUTURE_HORIZON", timedelta.max)
    assert dt.read_since(limit=10) == []

    class BrokenFile:
        def __iter__(self):
            raise OSError("read failed")

        def close(self):
            pass

    monkeypatch.setattr(dt, "_open_snapshot", lambda paths: [(BrokenFile(), 10)])
    assert dt.read_since(limit=10) == []


def test_read_tail_breaks_skips_and_outer_oserror(monkeypatch):
    line1 = json.dumps({"ts": "2026-01-01T00:00:01+00:00", "kind": "inbound", "v": 2}).encode() + b"\n"
    line2 = json.dumps({"ts": "2026-01-01T00:00:00+00:00", "kind": "inbound", "v": 2}).encode() + b"\n"
    monkeypatch.setattr(dt, "trace_path", lambda: Path("trace.jsonl"))
    files = [(io.BytesIO(line1), len(line1)), (io.BytesIO(line2), len(line2))]

    class BrokenFile:
        def __iter__(self):
            raise OSError("boom")

        def close(self):
            pass

    monkeypatch.setattr(dt, "_open_snapshot", lambda paths: [(BrokenFile(), 10)] + files)
    result = dt.read_tail(1)
    assert len(result) == 1
    assert result[0]["ts"] == "2026-01-01T00:00:01+00:00"

    monkeypatch.setattr(dt, "_open_snapshot", lambda paths: (_ for _ in ()).throw(OSError("open")))
    assert dt.read_tail(10) == []
