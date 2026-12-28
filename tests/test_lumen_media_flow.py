"""media_flow: download retry and cap branches, history buckets and edit references."""
import asyncio
import time
from types import SimpleNamespace

import pytest

import bot
from lumen import media_flow as lumen_media_flow
from lumen import transport_calls as lumen_transport_calls
from lumen.app_context import APP


class _FakeContent:
    def __init__(self, chunks):
        self._chunks = chunks

    async def iter_chunked(self, _size):
        for chunk in self._chunks:
            yield chunk


class _FakeResp:
    def __init__(self, chunks, headers=None):
        self.headers = headers or {}
        self.content = _FakeContent(chunks)

    def raise_for_status(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, resp):
        self._resp = resp

    def get(self, url, timeout=None):
        return self._resp


def _patch_session(monkeypatch, resp):
    async def get_session():
        return _FakeSession(resp)
    monkeypatch.setattr(lumen_transport_calls, "_get_telegram_session", get_session)


def _no_sleep_module():
    async def no_sleep(seconds):
        return None
    return SimpleNamespace(wait_for=asyncio.wait_for, sleep=no_sleep)


def test_download_without_file_path_reports_the_reason_class(monkeypatch):
    async def get_file(file_id):
        return SimpleNamespace(file_path=None, path=None)

    monkeypatch.setattr(APP, "bot", SimpleNamespace(get_file=get_file))
    with pytest.raises(RuntimeError, match="MediaPathError"):
        asyncio.run(lumen_media_flow._download_telegram_file_bytes("fid", retries=0))


def test_download_retries_once_then_returns_the_body(monkeypatch):
    calls = {"n": 0}

    async def get_file(file_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("node text that must not surface")
        return SimpleNamespace(file_path="documents/f.png", file_size=3)

    monkeypatch.setattr(APP, "bot", SimpleNamespace(get_file=get_file))
    monkeypatch.setattr(lumen_media_flow, "asyncio", _no_sleep_module())
    _patch_session(monkeypatch, _FakeResp([b"abc"], {"Content-Type": "image/png"}))
    data, mime = asyncio.run(lumen_media_flow._download_telegram_file_bytes("fid", retries=1))
    assert (data, mime) == (b"abc", "image/png")
    assert calls["n"] == 2


def test_non_numeric_content_length_does_not_block_the_body():
    resp = _FakeResp([b"ok"], {"Content-Length": "not-a-number"})
    assert asyncio.run(lumen_media_flow._read_capped_telegram_body(resp, "https://x/file")) == b"ok"


def test_read_capped_telegram_body_accepts_exactly_cap_bytes(monkeypatch):
    from lumen import limits as lumen_limits
    monkeypatch.setattr(lumen_limits, "TELEGRAM_DOWNLOAD_MAX_BYTES", 4)
    resp = _FakeResp([b"abcd"])
    assert asyncio.run(lumen_media_flow._read_capped_telegram_body(resp, "https://x/file")) == b"abcd"
    resp_hdr = _FakeResp([b"ab", b"cd"], {"Content-Length": "4"})
    assert asyncio.run(lumen_media_flow._read_capped_telegram_body(resp_hdr, "https://x/file")) == b"abcd"


def test_download_accepts_declared_file_size_at_cap(monkeypatch):
    from lumen import limits as lumen_limits
    monkeypatch.setattr(lumen_limits, "TELEGRAM_DOWNLOAD_MAX_BYTES", 4)

    async def get_file(file_id):
        return SimpleNamespace(file_path="documents/f.bin", file_size=4)

    monkeypatch.setattr(APP, "bot", SimpleNamespace(get_file=get_file))
    _patch_session(monkeypatch, _FakeResp([b"abcd"], {"Content-Type": "image/png"}))
    data, mime = asyncio.run(lumen_media_flow._download_telegram_file_bytes("fid", retries=0))
    assert (data, mime) == (b"abcd", "image/png")


def test_save_media_replaces_a_non_dict_bucket_map():
    state = {"recent_media_ids": "broken"}
    lumen_media_flow._save_media_to_history(
        SimpleNamespace(file_id="f", mime_type="image/png"), state, 7,
    )
    assert isinstance(state["recent_media_ids"], dict)
    assert list(state["recent_media_ids"]["7"]) == [("f", "image/png")]


def test_fresh_generation_ref_branches(monkeypatch):
    previous = bot.DRAW_EDIT_CONTEXT_TTL_SEC
    bot.DRAW_EDIT_CONTEXT_TTL_SEC = 60
    try:
        now = time.time()
        assert lumen_media_flow._fresh_generation_ref("not a dict", 1) is False
        assert lumen_media_flow._fresh_generation_ref({}, 1) is False
        assert lumen_media_flow._fresh_generation_ref({"last_drawn_at": True}, 1) is False
        assert lumen_media_flow._fresh_generation_ref({"last_drawn_at": now}, 1) is True
        assert lumen_media_flow._fresh_generation_ref(
            {"last_drawn_at": now, "last_drawn_user": 2}, 1,
        ) is False
        assert lumen_media_flow._fresh_generation_ref({"last_drawn_at": now - 3600}, 1) is False
    finally:
        bot.DRAW_EDIT_CONTEXT_TTL_SEC = previous


def test_download_message_attachment_mime_and_filename_fallbacks(monkeypatch):
    async def download(file_id, *, timeout=None, retries=1):
        return b"x", "application/octet-stream"

    monkeypatch.setattr(lumen_media_flow, "_download_telegram_file_bytes", download)
    assert asyncio.run(lumen_media_flow._download_message_attachment(SimpleNamespace())) is None

    data, mime, name = asyncio.run(lumen_media_flow._download_message_attachment(
        SimpleNamespace(file_id="f", mime_type="", file_name="clip.bin"),
    ))
    assert (data, mime, name) == (b"x", "application/octet-stream", "clip.bin")

    async def download_video(file_id, *, timeout=None, retries=1):
        return b"v", "video/mp4"

    monkeypatch.setattr(lumen_media_flow, "_download_telegram_file_bytes", download_video)
    data, mime, name = asyncio.run(lumen_media_flow._download_message_attachment(
        SimpleNamespace(file_id="f"),
    ))
    assert (data, mime) == (b"v", "video/mp4")
    assert name.startswith("attachment")


def test_fetch_media_returns_none_for_no_id_and_for_a_generic_failure(monkeypatch):
    assert asyncio.run(lumen_media_flow._fetch_media("", "image/png")) is None

    async def too_large(file_id, *, timeout=None, retries=1):
        raise lumen_media_flow._MediaTooLargeError(2, 1)

    monkeypatch.setattr(lumen_media_flow, "_download_telegram_file_bytes", too_large)
    with pytest.raises(lumen_media_flow._MediaTooLargeError):
        asyncio.run(lumen_media_flow._fetch_media("f", "image/png"))

    async def broken(file_id, *, timeout=None, retries=1):
        raise RuntimeError("boom")

    monkeypatch.setattr(lumen_media_flow, "_download_telegram_file_bytes", broken)
    assert asyncio.run(lumen_media_flow._fetch_media("f", "image/png")) is None


def test_implicit_edit_reference_without_a_sender_in_a_group_is_empty(monkeypatch):
    message = SimpleNamespace(
        from_user=None,
        chat=SimpleNamespace(id=-1001, type="supergroup"),
        reply_to_message=None,
    )
    result = asyncio.run(lumen_media_flow._resolve_edit_references(
        message, {}, is_private=False, implicit=True,
    ))
    assert result == []


def test_explicit_reference_does_not_add_implicit_generation(monkeypatch):
    first = SimpleNamespace(file_id="p1", mime_type="image/jpeg")
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=5),
        chat=SimpleNamespace(id=1, type="private"),
        reply_to_message=None,
        photo=[first],
        document=None,
    )
    monkeypatch.setattr("lumen.media._msg_media_source", lambda item: first if item is message else None)

    async def download(source):
        return b"explicit", "image/jpeg", "a.jpg"

    fetched = []

    async def fetch(file_id, mime):
        fetched.append(file_id)
        return b"old", "image/jpeg"

    monkeypatch.setattr(lumen_media_flow, "_download_message_attachment", download)
    monkeypatch.setattr(lumen_media_flow, "_fetch_media", fetch)
    state = {
        "last_drawn_at": time.time(), "last_drawn_user": 5,
        "last_drawn_file_id": "old", "last_drawn_file_mime": "image/jpeg",
    }
    result = asyncio.run(lumen_media_flow._resolve_edit_references(
        message, state, is_private=True, implicit=False,
    ))
    assert result == [(b"explicit", "image/jpeg")]
    assert fetched == []


def test_second_reference_too_large_keeps_the_first(monkeypatch):
    first = SimpleNamespace(file_id="p1", mime_type="image/jpeg")
    reply_photo = SimpleNamespace(file_id="p2", mime_type="image/jpeg")
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=5),
        chat=SimpleNamespace(id=1, type="private"),
        reply_to_message=SimpleNamespace(photo=[reply_photo], document=None),
        photo=[first], document=None,
    )

    def source_for(item):
        return first if item is message else reply_photo

    monkeypatch.setattr("lumen.media._msg_media_source", source_for)

    async def download(source):
        return b"first", "image/jpeg", "a.jpg"

    async def too_large(file_id, mime):
        raise lumen_media_flow._MediaTooLargeError(1, 1)

    monkeypatch.setattr(lumen_media_flow, "_download_message_attachment", download)
    monkeypatch.setattr(lumen_media_flow, "_fetch_media", too_large)
    result = asyncio.run(lumen_media_flow._resolve_edit_references(
        message, {}, is_private=True, implicit=False,
    ))
    assert result == [(b"first", "image/jpeg")]
