"""tests/test_reliability_storage.py — the local file backend.

* A write is atomic, but a process killed between the write and the rename left
  a full-size "<id>.json.tmpXXXXXXXX" behind. Nothing swept them: on the
  ephemeral container disk they pile up until the disk is full.
* The rename itself was never fsynced: the file contents reached the disk, the
  directory entry did not, so a host crash could lose the rename and the chat
  silently reverted to the previous snapshot.
"""
import json
from unittest.mock import patch

from lumen import chat_state as lcs
from lumen import state_storage as lss


def test_stale_temp_snapshots_are_swept_at_startup(tmp_path):
    """A temp file from a killed write must not survive the next start."""
    chats_dir = tmp_path / "chats"
    chats_dir.mkdir(parents=True, exist_ok=True)
    stale = chats_dir / "123.json.tmpdeadbeef"
    stale.write_text("half-written snapshot", encoding="utf-8")
    keep = chats_dir / "123.json"
    keep.write_text("{}", encoding="utf-8")

    removed = lss._sweep_stale_temp_files(chats_dir)
    assert removed == 1
    assert not stale.exists()
    assert keep.exists(), "the sweep must not touch the real snapshots"


def test_startup_load_sweeps_the_chats_directory(monkeypatch, tmp_path):
    """The sweep is part of the startup load, not only a helper nobody calls."""
    chats_dir = tmp_path / "chats"
    chats_dir.mkdir(parents=True, exist_ok=True)
    stale = chats_dir / "123.json.tmpdeadbeef"
    stale.write_text("half-written snapshot", encoding="utf-8")

    calls = []

    def fake_sweep(directory):
        calls.append(directory)
        return lss._sweep_stale_temp_files(directory)

    monkeypatch.setattr(lcs, "_sweep_stale_temp_files", fake_sweep)
    monkeypatch.setattr(lcs, "_CHATS_DIR", chats_dir)
    monkeypatch.setattr(lcs.lumen_config, "USE_UPSTASH", False)
    with patch("lumen.chat_state._storage_read_text", side_effect=lambda key, path: None):
        lcs.load_state_from_disk()
    assert calls, "the startup load did not sweep the chats directory"
    assert not stale.exists()


def test_write_fsyncs_the_directory_after_the_rename(tmp_path, monkeypatch):
    """The rename must reach the disk, not only the file contents."""
    chats_dir = tmp_path / "chats"
    chats_dir.mkdir(parents=True, exist_ok=True)
    target = chats_dir / "123.json"
    fsynced = []
    monkeypatch.setattr(lss, "_fsync_directory", lambda directory: fsynced.append(directory))

    cfg = lss.StorageConfig(
        use_upstash=False, upstash_url="", upstash_token="", chats_dir=chats_dir,
    )
    lss._storage_write_text(cfg, "lumen:chat:123", target, json.dumps({"a": 1}))
    assert fsynced == [chats_dir], "the directory was not fsynced after the rename"
    assert target.exists()


def test_directory_fsync_is_a_noop_where_it_is_not_supported(monkeypatch, tmp_path):
    """Windows has no directory handle to sync: the call must not raise."""
    monkeypatch.setattr(lss.os, "name", "nt")
    lss._fsync_directory(tmp_path)
