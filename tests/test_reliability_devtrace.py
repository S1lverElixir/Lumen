"""tests/test_reliability_devtrace.py — the diagnostic trace stays bounded.

read_tail read the whole trace file set (four files of up to 20 MB) into memory
to return a few hundred records: on a container with a small memory budget the
owner-only /devtrace request could take the process down.
"""
import json

from lumen import devtrace as lumen_devtrace


def test_devtrace_tail_read_is_bounded(monkeypatch, tmp_path):
    """The tail read must not pull the whole trace file set into memory."""
    trace = tmp_path / "devtrace.jsonl"
    record = {
        "v": 2, "kind": "answer", "ts": "2026-12-24T10:00:00+00:00",
        "chat_id": 1, "chat_hash": "h", "user_hash": "u", "message_id": 1,
        "is_group": False, "user": "x", "route": [], "provider": "", "model": "",
        "latency_ms": 1, "ctx_tail": [], "flags": {}, "reply": "y",
    }
    with open(trace, "w", encoding="utf-8") as handle:
        for index in range(20000):
            item = dict(record)
            item["ts"] = "2026-12-24T10:%02d:%02d+00:00" % (index // 60 % 60, index % 60)
            handle.write(json.dumps(item) + "\n")
    monkeypatch.setenv("DEV_TRACE_PATH", str(trace))

    limits = []
    original = lumen_devtrace._decoded_lines

    def _recording(raw_file, byte_limit=None):
        limits.append(byte_limit)
        return original(raw_file, byte_limit)

    monkeypatch.setattr(lumen_devtrace, "_decoded_lines", _recording)
    entries = lumen_devtrace.read_tail(5)
    assert entries, "the tail read returned nothing"
    assert limits, "the tail read did not go through _decoded_lines"
    assert all(limit is not None and limit <= lumen_devtrace.TAIL_READ_MAX_BYTES for limit in limits), (
        f"the tail read asked for {limits} bytes; the whole file set does not fit in memory"
    )
