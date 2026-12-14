"""TikTok helper, SSRF/metadata fallback and orchestration error branches."""

import asyncio
import json
import logging
import socket
from types import SimpleNamespace

from lumen import tiktok as tt
from lumen import tiktok_flow as tf


class _Content:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def iter_chunked(self, n):
        async def gen():
            for chunk in self._chunks:
                yield chunk
        return gen()


class _Resp:
    def __init__(self, status=200, chunks=(b"",), headers=None, url=None):
        self.status = status
        self.headers = headers or {}
        self.content = _Content(chunks)
        self.url = url

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def test_tiktok_log_safe_url_and_env_helpers(monkeypatch):
    assert tt._log_safe_url("https://user:pass@EXAMPLE.com:8443/a/b?token=1#x") == "https://example.com:8443/<path>"
    assert tt._log_safe_url("https://[2001:DB8::1]:443/x?y=1") == "https://[2001:db8::1]:443/<path>"
    assert tt._log_safe_url("https://example.com:bad/x") == "<invalid-url>"
    assert tt._log_safe_url("ftp://example.com/x") == "<invalid-url>"
    assert tt._log_safe_url("https://exa%6dple.com/x") == "<invalid-url>"
    assert tt._log_safe_url("https://-bad.example/x") == "<invalid-url>"
    assert tt._log_safe_url("https://" + "a" * 64 + ".example/x") == "<invalid-url>"
    assert tt._log_safe_url("https://") == "<invalid-url>"

    monkeypatch.setattr(tt.lumen_limits, "_env_number", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("bad")))
    assert tt._env_number_or_default("TIKTOK_DOWNLOAD_MAX_BYTES", 12345) == 12345


def test_tiktok_host_resolves_to_public(monkeypatch):
    assert tt._host_resolves_to_public(None) is False
    assert tt._host_resolves_to_public("") is False
    assert tt._host_resolves_to_public("localhost") is False
    assert tt._host_resolves_to_public("93.184.216.34") is True
    assert tt._host_resolves_to_public("10.0.0.1") is False

    def public_addrs(host, port, type=None):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(tt.socket, "getaddrinfo", public_addrs)
    assert tt._host_resolves_to_public("example.com") is True

    monkeypatch.setattr(tt.socket, "getaddrinfo", lambda *a, **kw: (_ for _ in ()).throw(socket.gaierror("nx")))
    assert tt._host_resolves_to_public("example.com") is False
    monkeypatch.setattr(tt.socket, "getaddrinfo", lambda *a, **kw: [])
    assert tt._host_resolves_to_public("example.com") is False
    monkeypatch.setattr(tt.socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("not-an-ip", 0))])
    assert tt._host_resolves_to_public("example.com") is False
    monkeypatch.setattr(tt.socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("10.0.0.2", 0))])
    assert tt._host_resolves_to_public("example.com") is False


def test_tiktok_read_capped_body_bad_content_length_and_decode_failure(monkeypatch):
    async def scenario():
        resp = _Resp(headers={"Content-Length": "bad"}, chunks=[b"abc"])
        assert await tt._read_capped_body(resp, "https://example.com/a") == b"abc"

        monkeypatch.setattr(tt, "_tikwm_throttle", lambda: asyncio.sleep(0))

        class Session:
            def __init__(self, response):
                self.response = response

            def get(self, *args, **kwargs):
                return self.response

        bad_json = Session(_Resp(status=200, chunks=[b"not-json"], headers={}))
        assert await tt._fetch_tikwm_media_data(bad_json, "https://www.tiktok.com/@a/video/1", {}, proxy_base_url="https://proxy.example") is None
        code_err = Session(_Resp(status=200, chunks=[json.dumps({"code": 5, "data": {}}).encode()], headers={}))
        assert await tt._fetch_tikwm_media_data(code_err, "https://www.tiktok.com/@a/video/1", {}, proxy_base_url="https://proxy.example") is None

    asyncio.run(scenario())


def test_tiktok_download_url_bin_branches(monkeypatch):
    monkeypatch.setattr(tt, "_host_resolves_to_public", lambda host: True)

    class Session:
        def __init__(self, response=None, exc=None):
            self.response = response
            self.exc = exc
            self.calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            if self.exc:
                raise self.exc
            return self.response

    async def scenario():
        ok = Session(_Resp(headers={"Content-Length": "bad"}, chunks=[b"ok"]))
        assert await tt._download_url_bin(ok, "https://example.com/a") == b"ok"

        failing = Session(exc=RuntimeError("network"))
        assert await tt._download_url_bin(failing, "https://example.com/a") is None

        redirect = _Resp(status=302, headers={"Location": "https://example.com/next"})
        monkeypatch.setattr(tt, "_checked_redirect_url", lambda current, location: "https://example.com/next")
        loop_session = Session(redirect)
        assert await tt._download_url_bin(loop_session, "https://example.com/a") is None
        assert loop_session.calls == tt._DOWNLOAD_MAX_REDIRECTS + 1

    asyncio.run(scenario())


def test_tiktok_itunes_track_branches(monkeypatch):
    class Session:
        def __init__(self, response=None, exc=None):
            self.response = response
            self.exc = exc

        def get(self, *args, **kwargs):
            if self.exc:
                raise self.exc
            return self.response

    async def scenario():
        assert await tt._itunes_track(Session(_Resp(status=404)), "1") == (None, False)
        assert await tt._itunes_track(Session(_Resp(status=500)), "1") == (None, True)
        assert await tt._itunes_track(Session(exc=RuntimeError("x")), "1") == (None, True)
        huge_body = json.dumps({"results": [{"trackName": "T", "artistName": "A"}]}).encode()
        huge = Session(_Resp(status=200, chunks=[huge_body], headers={"Content-Length": "9999999"}))
        assert await tt._itunes_track(huge, "1") == (None, True)

        payloads = [
            (b"{}", (None, False)),
            (json.dumps({"results": ["bad"]}).encode(), (None, True)),
            (json.dumps({"results": [{"trackName": ""}]}).encode(), (None, False)),
            (json.dumps({"results": [{"trackName": "T", "artistName": "A", "artworkUrl100": "https://x/100x100bb.jpg"}]}).encode(),
             ({"title": "T", "artist": "A", "cover": "https://x/600x600bb.jpg"}, False)),
        ]
        for body, expected in payloads:
            resp = _Resp(status=200, chunks=[body], headers={})
            assert await tt._itunes_track(Session(resp), "1") == expected

    asyncio.run(scenario())


def test_tiktok_ffprobe_thumbnail_and_dsp_helpers(monkeypatch, caplog):
    class Proc:
        returncode = 0

        async def communicate(self):
            return b"width=640\nheight=480\nduration=12.4\n", b""

        async def wait(self):
            return 0

    async def make_proc(*args, **kwargs):
        return Proc()

    monkeypatch.setattr(tt.asyncio, "create_subprocess_exec", make_proc)
    assert asyncio.run(tt._probe_video_dimensions("/tmp/v.mp4")) == (12, 640, 480)

    async def fail_proc(*args, **kwargs):
        raise RuntimeError("missing ffprobe")

    monkeypatch.setattr(tt.asyncio, "create_subprocess_exec", fail_proc)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert asyncio.run(tt._probe_video_dimensions("/tmp/v.mp4")) == (0, 0, 0)
        assert asyncio.run(tt._probe_audio_duration("/tmp/a.mp3")) == 0
    assert "Video probe failed" in caplog.text and "Audio probe failed" in caplog.text

    monkeypatch.setattr(tt.tempfile, "TemporaryDirectory", lambda: (_ for _ in ()).throw(RuntimeError("no tmp")))
    assert asyncio.run(tt._generate_video_thumbnail("/tmp/v.mp4", 10)) is None

    async def fail_to_thread(*args, **kwargs):
        raise RuntimeError("thread failed")

    monkeypatch.setattr(tt.asyncio, "to_thread", fail_to_thread)
    assert asyncio.run(tt._probe_and_thumbnail_from_bytes(b"data")) == (0, 0, 0, None)

    assert tt._find_tt2dsp_song_id({"a": [{"tt_to_dsp_song_infos": ["bad", {"x": 1}]}], "b": {"tt_to_dsp_song_infos": [{"SongId": 99}]}}) == "99"
    assert tt._find_tt2dsp_song_id({"x": ["no song"]}) is None


def test_tiktok_flow_status_helpers_and_media_normalization(monkeypatch, caplog):
    assert tf._static_image_extension(b"\xff\xd8\xffrest") == ".jpg"
    assert tf._static_image_extension(b"\x89PNG\r\n\x1a\nrest") == ".png"
    assert tf._static_image_extension(b"RIFF\x00\x00\x00\x00WEBP") == ".webp"
    assert tf._static_image_extension(b"other") is None

    bare = SimpleNamespace(message="m")
    assert tf._status_message(bare) is bare
    assert tf._status_message(None) is None

    actions = []

    # isinstance check uses the real class; exercise the bare-message branches.
    async def fake_edit(msg, text):
        actions.append(("edit", msg, text))
        return True

    async def fake_delete(msg):
        actions.append(("delete", msg))

    monkeypatch.setattr(tf.lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(tf.lumen_rich, "_delete_message_quietly", fake_delete)
    asyncio.run(tf._status_set("msg", "new"))
    asyncio.run(tf._status_set(None, "new"))
    asyncio.run(tf._status_stop("msg"))
    asyncio.run(tf._status_delete("msg"))
    assert actions == [("edit", "msg", "new"), ("delete", "msg")]

    assert tf._normalize_tikwm_media_data(None) is None
    assert tf._normalize_tikwm_media_data({}) is None
    normalized = tf._normalize_tikwm_media_data({
        "images": "bad", "live_images": None, "author": {"nickname": 5},
        "music_info": None,
    })
    assert normalized["images"] == [] and normalized["live_images"] == []
    assert normalized["author"] == {"nickname": "", "unique_id": "", "avatar": ""}
    assert normalized["music_info"] == {"title": "", "author": "", "cover": "", "avatar": ""}

    assert asyncio.run(tf._fit_audio_thumbnail(b"")) is None
    monkeypatch.setattr(tf.tempfile, "TemporaryDirectory", lambda: (_ for _ in ()).throw(RuntimeError("no tmp")))
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert asyncio.run(tf._fit_audio_thumbnail(b"cover")) == b"cover"
    assert "cover resize failed" in caplog.text


def test_handle_tiktok_error_and_music_page_paths(monkeypatch, caplog):
    from lumen import chat_state as lcs
    from lumen import rich as rich_mod
    from lumen import transport_calls as tc

    class FakeStatus:
        async def stop(self):
            return None

        async def delete(self):
            return None

    async def start_action(*args, **kwargs):
        return FakeStatus()

    monkeypatch.setattr(tf.StatusMessage, "start_action", staticmethod(start_action))
    monkeypatch.setattr(lcs, "_chat_lang", lambda chat_id: "ru")
    monkeypatch.setattr(lcs, "_t", lambda chat_id, key, **kw: key)
    monkeypatch.setattr(rich_mod, "is_guest_message", lambda message: False)
    replied = []

    async def fake_reply(message, text, **kw):
        replied.append(text)

    monkeypatch.setattr(rich_mod, "_safe_reply", fake_reply)
    monkeypatch.setattr(rich_mod, "_edit_message_quietly", lambda msg, text: _async_false())
    monkeypatch.setattr(tc, "_get_http_session", lambda: _async_value(SimpleNamespace()))

    message = SimpleNamespace(chat=SimpleNamespace(id=1))
    async def resolve(session, url):
        return "https://www.tiktok.com/@u/video/1"

    monkeypatch.setattr(tt, "_resolve_tiktok_short", resolve)
    async def fetch_fail(*args, **kwargs):
        raise RuntimeError("fetch boom")

    monkeypatch.setattr(tf, "_fetch_tikwm_media_data_with_proxy_fallback", fetch_fail)
    with caplog.at_level(logging.ERROR, logger="bot"):
        asyncio.run(tf.handle_tiktok(message, "https://vt.tiktok.com/x"))
    assert "TikTok download failed" in caplog.text
    assert replied and replied[0] == "tiktok_generic_fail"

    async def resolve_music(session, url):
        return "https://www.tiktok.com/music/song-12345678"

    monkeypatch.setattr(tt, "_resolve_tiktok_short", resolve_music)
    sound_calls = []

    async def sound(message, status):
        sound_calls.append(status)

    monkeypatch.setattr(tf, "handle_tiktok_sound", sound)
    asyncio.run(tf.handle_tiktok(message, "https://www.tiktok.com/music/song-12345678"))
    assert len(sound_calls) == 1


async def _async_false():
    return False


async def _async_value(value):
    return value
