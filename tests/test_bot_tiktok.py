"""test_bot_tiktok.py covers TikTok: resolution, slideshows, video, music, and concurrency caps.

Split from test_bot.py; shared fakes are in bot_test_helpers.py.
"""
from types import SimpleNamespace
import asyncio
import bot
from aiogram.types import InputMediaPhoto
import functools
from lumen import tiktok as lumen_tiktok
import pytest
import socket
import threading
import time
from tests.bot_test_helpers import (
    _FakeAudioBot,
    _FakeChainResolveResponse,
    _FakeChainResolveSession,
    _FakeDownloadResponse,
    _FakeDownloadSession,
    _FakeIncomingMessage,
    _FakeProc,
    _FakeResolveResponse,
    _FakeResolveSession,
    _FakeSentMessage,
    _FakeTikTokBot,
    _FakeTikTokSession,
    _FakeTikwmApiResponse,
    _FakeTikwmApiSession,
    _run_send_tiktok_music,
)
from lumen import transport_calls as lumen_transport
from lumen import sending as lumen_rich
from lumen import chat_state as lumen_chat_state
from lumen import transport_calls as lumen_transport_calls
from lumen.app_context import APP
from lumen import telegram_transport as lumen_telegram_transport
from lumen import tiktok_flow as lumen_tiktok_flow


def _photo_payload(signature=b"\xff\xd8\xff", size=1024):
    # The fake photo preserves dimensions for budget tests but contains a real signature.
    return signature + b"k" * (size - len(signature))


def _set_slideshow_budget(monkeypatch, value):
    # Keep the patch in one helper so budget tests exercise the same seam.
    monkeypatch.setattr(bot, "TIKTOK_SLIDESHOW_MAX_BYTES", value)


def _set_tikwm_bases(monkeypatch, primary, fallbacks):
    monkeypatch.setattr(bot, "TIKWM_API_BASE_URL", primary)
    monkeypatch.setattr(bot, "_TIKWM_API_BASE_URL_FALLBACKS", fallbacks)


class _RedirectDownloadResponse:
    def __init__(self, status, headers=None):
        self.status = status
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _RedirectDownloadSession:
    def __init__(self, mapping):
        self._mapping = mapping
        self.requested = []

    def get(self, url, *args, **kwargs):
        assert kwargs.get("allow_redirects") is False, "редиректы обязаны проверяться вручную"
        self.requested.append(url)
        return self._mapping[url]


def test_tiktok_video_candidates_prefers_hd_first():
    media_data = {
        "play": "https://tikwm.com/sd.mp4", "size": 1000,
        "hdplay": "https://tikwm.com/hd.mp4", "hd_size": 5000,
        "wmplay": "https://tikwm.com/wm.mp4", "wm_size": 900,
    }
    candidates = lumen_tiktok._tiktok_video_candidates(media_data)
    assert [c["key"] for c in candidates] == ["hdplay", "play", "wmplay"]
    assert candidates[0]["url"] == "https://tikwm.com/hd.mp4"
    assert candidates[0]["size"] == 5000


def test_tiktok_video_candidates_falls_back_when_hd_missing():
    # TikWM does not always return hdplay (for example, if &hd=1 failed or for
    # this particular video simply has no HD version) — the candidate must quietly
    # be absent from the list rather than produce an empty or corrupt record.
    media_data = {"play": "https://tikwm.com/sd.mp4", "size": 1000}
    candidates = lumen_tiktok._tiktok_video_candidates(media_data)
    assert [c["key"] for c in candidates] == ["play"]


def test_tiktok_video_candidates_wmplay_only_as_last_resort():
    media_data = {"wmplay": "https://tikwm.com/wm.mp4", "wm_size": 900}
    candidates = lumen_tiktok._tiktok_video_candidates(media_data)
    assert [c["key"] for c in candidates] == ["wmplay"]


def test_tiktok_video_candidates_relative_url_gets_tikwm_prefix():
    # TikWM sometimes returns a relative path without a domain — as elsewhere in the code
    # (see the original video_url logic in handle_tiktok), such a path must
    # obtain the prefix https://www.tikwm.com.
    media_data = {"play": "/download/sd.mp4", "size": 1000}
    candidates = lumen_tiktok._tiktok_video_candidates(media_data)
    assert candidates[0]["url"] == "https://www.tikwm.com/download/sd.mp4"


def test_tiktok_video_candidates_missing_size_defaults_to_zero():
    # Missing size/hd_size/wm_size in a TikWM response is normal (see the docstring
    # _tiktok_video_candidates) — must not raise an exception; just use size=0
    # (which handle_tiktok treats as "unknown size, try optimistically").
    media_data = {"hdplay": "https://tikwm.com/hd.mp4"}
    candidates = lumen_tiktok._tiktok_video_candidates(media_data)
    assert candidates[0]["size"] == 0


def test_tiktok_video_candidates_empty_when_nothing_available():
    assert lumen_tiktok._tiktok_video_candidates({}) == []


@pytest.mark.parametrize(("user_lang", "chat_lang", "expected"), [
    ("ru", None, "Оригинальный звук"),
    ("uk", None, "Оригінальний звук"),
    ("be", None, "Арыгінальны гук"),
    ("en", None, "Original sound"),
    # Telegram sends a regional variant ("en-US", "pt-BR") — use only the primary subtag.
    ("en-US", None, "Original sound"),
    ("pt-BR", None, "Som original"),
    ("sw", None, "Original sound"),
    ("xx-YY", None, "Original sound"),
    (None, None, "Original sound"),
    ("", None, "Original sound"),
    ("RU", None, "Оригинальный звук"),
    # Chain: sender language → chat language (/settings) → English.
    ("de", "uk", "Originalton"),
    (None, "uk", "Оригінальний звук"),
    ("sw", "kk", "Түпнұсқа дыбыс"),
    ("th", "kk", "เสียงต้นฉบับ"),
    ("sw", "xx", "Original sound"),
])
def test_original_sound_label(user_lang, chat_lang, expected):
    assert lumen_tiktok._original_sound_label(user_lang, chat_lang) == expected


@pytest.mark.parametrize(("url", "expected"), [
    ("https://www.tiktok.com/music/original-sound-7666630127215823637", "7666630127215823637"),
    # A real case from the logs — a Russian-language slug.
    ("https://www.tiktok.com/music/оригинальный-звук-7667114246303812385", "7667114246303812385"),
    ("https://www.tiktok.com/music/original-sound-7666630127215823637/", "7666630127215823637"),
    ("https://www.tiktok.com/@someuser/video/7370000000000000001", None),
    ("https://www.tiktok.com/@someuser/photo/7370000000000000002", None),
    # A named track with its own slug still yields a numeric ID.
    ("https://www.tiktok.com/music/Blinding-Lights-6862178485109294850", "6862178485109294850"),
])
def test_tiktok_music_page_id(url, expected):
    assert lumen_tiktok._tiktok_music_page_id(url) == expected


@pytest.mark.parametrize(("url", "expected"), [
    ("https://www.tiktok.com/@someuser/video/7370000000000000001", True),
    ("https://www.tiktok.com/@someuser/photo/7370000000000000002", True),
    # The same URL with an empty username that actually went to TikWM and received 403.
    ("https://www.tiktok.com/@/photo/7512093374153772309", False),
    ("https://www.tiktok.com/@someuser", False),
    ("https://www.tiktok.com/some-page?ref=@video", False),
    ("", False),
    (None, False),
])
def test_looks_like_resolved_tiktok_url(url, expected):
    assert lumen_tiktok._looks_like_resolved_tiktok_url(url) is expected


def test_resolve_tiktok_short_falls_through_to_get_when_head_gives_malformed_url(monkeypatch):
    # Offline determinism: real DNS is unacceptable in the suite.
    monkeypatch.setattr(socket, "getaddrinfo", _fake_public_dns)
    # REGRESSION for a real incident: HEAD "succeeded" and led to a URL with an EMPTY
    # with a username—previously such a result was accepted immediately and sent to TikWM,
    # which answered 403. It must now be discarded, and the function
    # must attempt GET (which returns a normal URL in this test).
    head_resp = _FakeResolveResponse(200, "https://www.tiktok.com/@/photo/7512093374153772309")
    get_resp = _FakeResolveResponse(200, "https://www.tiktok.com/@realuser/photo/7512093374153772309")
    session = _FakeResolveSession(head_resp, get_resp)
    result = asyncio.run(lumen_tiktok._resolve_tiktok_short(session, "https://vt.tiktok.com/ZS43ubyhA/"))
    assert result == "https://www.tiktok.com/@realuser/photo/7512093374153772309"
    assert session.get_called is True


def test_resolve_tiktok_short_uses_head_result_directly_when_valid(monkeypatch):
    # Offline determinism: real DNS is unacceptable in the suite.
    monkeypatch.setattr(socket, "getaddrinfo", _fake_public_dns)
    # Normal case (no regression): HEAD immediately reached a valid URL, so GET must not
    # be called at all; an extra request would be wasted.
    head_resp = _FakeResolveResponse(200, "https://www.tiktok.com/@realuser/video/1234567890")
    get_resp = _FakeResolveResponse(200, "https://www.tiktok.com/should-not-be-used")
    session = _FakeResolveSession(head_resp, get_resp)
    result = asyncio.run(lumen_tiktok._resolve_tiktok_short(session, "https://vt.tiktok.com/ZS43ubyhA/"))
    assert result == "https://www.tiktok.com/@realuser/video/1234567890"
    assert session.get_called is False


def test_resolve_tiktok_short_returns_get_result_even_if_still_malformed(monkeypatch):
    # Offline determinism: real DNS is unacceptable in the suite.
    monkeypatch.setattr(socket, "getaddrinfo", _fake_public_dns)
    # If GET also failed to produce a normal URL, return what actually arrived
    # (an honest attempt is better than nothing); diagnostics in logs are separate.
    head_resp = _FakeResolveResponse(200, "https://www.tiktok.com/@/photo/999")
    get_resp = _FakeResolveResponse(200, "https://www.tiktok.com/@/photo/999")
    session = _FakeResolveSession(head_resp, get_resp)
    result = asyncio.run(lumen_tiktok._resolve_tiktok_short(session, "https://vt.tiktok.com/ZS43ubyhA/"))
    assert result == "https://www.tiktok.com/@/photo/999"


@pytest.mark.parametrize(("media_data", "images", "expected"), [
    (
        {"live_images": ["https://tikwm.com/live0.mp4", ""]},
        ["https://tikwm.com/photo0.jpg", "https://tikwm.com/photo1.jpg"],
        ["https://tikwm.com/live0.mp4", "https://tikwm.com/photo1.jpg"],
    ),
    (
        {},
        ["https://tikwm.com/photo0.jpg", "https://tikwm.com/photo1.jpg"],
        ["https://tikwm.com/photo0.jpg", "https://tikwm.com/photo1.jpg"],
    ),
    (
        {"live_images": ["https://tikwm.com/live0.mp4"]},
        ["https://tikwm.com/photo0.jpg", "https://tikwm.com/photo1.jpg"],
        ["https://tikwm.com/live0.mp4", "https://tikwm.com/photo1.jpg"],
    ),
    (
        {"live_images": "not-a-list"},
        ["https://tikwm.com/photo0.jpg"],
        ["https://tikwm.com/photo0.jpg"],
    ),
])
def test_slideshow_slide_urls(media_data, images, expected):
    assert lumen_tiktok._slideshow_slide_urls(media_data, images) == expected


@pytest.mark.parametrize(("payload", "expected"), [
    # Actual MP4/MOV container start signature: a 4-byte box size + "ftyp".
    (b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom", True),
    # A7-9: a WebM slide was previously mistaken for a photo.
    (b"\x1a\x45\xdf\xa3" + b"\x00" * 16, True),
    (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00", False),
    (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", False),
    (b"\x00\x00\x00\x18fty", False),
    (b"", False),
])
def test_looks_like_video_bytes(payload, expected):
    assert lumen_tiktok._looks_like_video_bytes(payload) is expected


@pytest.mark.parametrize(("n_items", "expected"), [
    (20, [10, 10]),
    (11, [9, 2]),
    (21, [10, 9, 2]),
    # A single trailing item at TikTok's maximum is unacceptable; the exact layout is not fixed.
    (31, None),
    # TikTok's official maximum (35) is divisible by 10 with a remainder of 5, so no repagination is needed.
    (35, [10, 10, 10, 5]),
    (0, []),
])
def test_chunk_tiktok_media_items(n_items, expected):
    items = list(range(n_items))
    chunks = lumen_tiktok._chunk_tiktok_media_items(items)
    if expected is not None:
        assert [len(c) for c in chunks] == expected
    else:
        for c in chunks:
            assert 2 <= len(c) <= 10
    assert sum(chunks, []) == items


def test_chunk_tiktok_media_items_single_item_not_split_further():
    # One item does not become a valid group (2-10) — this
    # the caller's responsibility (handle_tiktok sends such a case
    # directly via send_photo/send_video, not via sendMediaGroup).
    assert lumen_tiktok._chunk_tiktok_media_items([1]) == [[1]]


def test_handle_tiktok_sound_raises_user_facing_error_immediately():
    incoming = _FakeIncomingMessage(999501)
    with pytest.raises(lumen_tiktok.TikTokUserFacingError):
        asyncio.run(lumen_tiktok_flow.handle_tiktok_sound(incoming, _FakeSentMessage()))


def test_handle_tiktok_sound_answers_guest_without_raising():
    incoming = _FakeIncomingMessage(999502)
    incoming.guest_query_id = "guest123"
    answered = []

    async def fake_answer_guest_text(message, text):
        answered.append(text)

    original = lumen_rich._answer_guest_text
    lumen_rich._answer_guest_text = fake_answer_guest_text
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok_sound(incoming, _FakeSentMessage()))
        assert len(answered) == 1
    finally:
        lumen_rich._answer_guest_text = original


def test_handle_tiktok_guest_gets_dm_hint_not_placeholder():
    # Do not send the file to a guest — instead of a bare “link recognized”, invite them to a private chat (key available in all 25 languages).
    incoming = _FakeIncomingMessage(999503)
    incoming.guest_query_id = "guest456"
    answered = []

    async def fake_answer_guest_text(message, text):
        answered.append(text)

    original = lumen_rich._answer_guest_text
    lumen_rich._answer_guest_text = fake_answer_guest_text
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://vt.tiktok.com/xxxxx/"))
        assert len(answered) == 1
        assert "распознана" not in answered[0]
        # The default chat language is English: compare it with the key verbatim.
        assert answered[0] == lumen_chat_state._t(999503, "tiktok_guest_dm_hint")
    finally:
        lumen_rich._answer_guest_text = original
        lumen_chat_state.chat_state.pop(999503, None)


def test_send_tiktok_music_filename_sanitizes_slashes_and_control_chars():
    # Regression slash/control characters from someone else's name in a multipart name.
    incoming = _FakeIncomingMessage(999602)
    incoming.message_id = 12345
    incoming.from_user = SimpleNamespace(language_code="ru")
    media_data = {
        "music": "https://example.com/sound.mp3",
        "music_info": {"title": "a/b\x01c", "author": "X", "cover": ""},
        "author": {"nickname": "N", "unique_id": "n"},
    }

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"fake-bytes"

    fake_bot = _FakeAudioBot()
    original_download, original_bot = lumen_tiktok._download_url_bin, APP.bot
    lumen_tiktok._download_url_bin = fake_download
    APP.bot = fake_bot
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media_data, incoming, "N", {}))
    finally:
        lumen_tiktok._download_url_bin = original_download
        APP.bot = original_bot
    filename = fake_bot.sent_audio["audio"].filename
    assert "/" not in filename and "\\" not in filename and "\x01" not in filename
    assert filename.endswith(".mp3")


def test_send_tiktok_music_logs_metadata_without_track_text(caplog):
    import logging

    title = "PRIVATE-TRACK-TITLE"
    artist = "PRIVATE-ARTIST"
    media_data = {
        "music": "https://example.com/sound.mp3",
        "music_info": {"title": title, "author": artist, "cover": ""},
        "author": {"nickname": "VideoPosterNickname", "unique_id": "videoposter"},
    }
    with caplog.at_level(logging.INFO, logger="bot"):
        assert _run_send_tiktok_music(media_data, language_code="ru") == (title, artist)
    assert title not in caplog.text
    assert artist not in caplog.text


def test_send_tiktok_music_truly_generic_original_sound_uses_localized_label():
    # raw_music_title is literally "original sound" with no remainder (in this case TikTok
    # usually appends the video author's username in the same chunk; here it is simply absent
    # at all) — this really is an unnamed sound.
    media_data = {
        "music": "https://example.com/sound.mp3",
        "music_info": {"title": "original sound", "author": "SomeArtist", "cover": "https://example.com/cover.jpg"},
        "author": {"nickname": "VideoPosterNickname", "unique_id": "videoposter"},
    }
    title, artist = _run_send_tiktok_music(media_data, language_code="ru")
    assert title == "Оригинальный звук"
    # The executor is the AUTHOR of the AUDIO in music_info.
    assert artist == "SomeArtist"


def test_send_tiktok_music_survives_null_author_from_tikwm():
    # "author": null in TikWM JSON (author deleted/banned): .get("author", {})
    # returns None, and the AttributeError from .get("nickname") was swallowed by a broad
    #     except —
    # the track did not arrive at all, without a single hint.
    media_data = {
        "music": "https://example.com/sound.mp3",
        "music_info": {"title": "Night Drive", "author": "The Rings", "cover": ""},
        "author": None,
    }
    title, artist = _run_send_tiktok_music(media_data, language_code="ru")
    assert title == "Night Drive"
    assert artist == "The Rings"


def test_send_tiktok_music_generic_original_sound_with_only_video_author_suffix():
    # TikWM put the VIDEO author's nickname/username in the title instead of the title:
    # after removing the generic phrase and this nick/username, nothing remains, it means
    # this is also an unnamed case, not a real title.
    media_data = {
        "music": "https://example.com/sound.mp3",
        "music_info": {"title": "original sound - videoposter", "author": "videoposter", "cover": ""},
        "author": {"nickname": "VideoPosterNickname", "unique_id": "videoposter"},
    }
    title, artist = _run_send_tiktok_music(media_data, language_code="be")
    assert title == "Арыгінальны гук"
    assert artist == "videoposter"


def test_tiktok_dsp_song_id_extracts_from_hydration_json():
    # TikTok hides tt2dsp.SongId in the page JSON; iTunes returns the track from it.
    from lumen.tiktok import _extract_tt2dsp_song_id
    html = (
        '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
        '{"__DEFAULT_SCOPE__":{"music":{"tt2dsp":{"tt_to_dsp_song_infos":[{"SongId":"1651938613"}]}}}}'
        '</script>'
    )
    assert _extract_tt2dsp_song_id(html) == "1651938613"
    assert _extract_tt2dsp_song_id("<html></html>") is None


def test_fetch_dsp_track_metadata_resolves_real_title_artist_cover(caplog):
    # TikWM called a commercial sound "original sound - handle".
    # The TikTok tt2dsp -> iTunes Lookup chain yields "Dont Sleep (Interlude)" / Philos.
    import logging
    from lumen import tiktok as lumen_tiktok

    class _Resp:
        def __init__(self, status, body):
            self.status = status
            self._body = body
            self.headers = {}
            body_bytes = body.encode("utf-8")

            class _Content:
                async def iter_chunked(self, n):
                    yield body_bytes

            # _read_capped_body reads through content.iter_chunked; the fake must
            # return the same stream as aiohttp.
            self.content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def text(self, errors=None):
            return self._body

    class _Session:
        def __init__(self):
            self.page = (
                '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
                '{"music":{"tt2dsp":{"tt_to_dsp_song_infos":[{"SongId":"1651938613"}]}}}'
                '</script>'
            )
            self.lookup = (
                '{"resultCount":1,"results":[{"trackName":"Dont Sleep (Interlude)",'
                '"artistName":"Philos","artworkUrl100":'
                '"https://is1-ssl.mzstatic.com/image/thumb/x/100x100bb.jpg"}]}'
            )

        def get(self, url, **kwargs):
            if "itunes.apple.com" in url:
                return _Resp(200, self.lookup)
            return _Resp(200, self.page)

    original_cache = dict(lumen_tiktok._DSP_TRACK_CACHE)
    original_disabled = lumen_tiktok._DSP_DISABLED_UNTIL
    lumen_tiktok._DSP_TRACK_CACHE.clear()
    lumen_tiktok._DSP_DISABLED_UNTIL = 0.0
    try:
        media_data = {
            "id": "7701400021572308244",
            "author": {"unique_id": "hhh31721"},
            "music_info": {"id": "7701400070780586759"},
        }
        with caplog.at_level(logging.INFO, logger="bot"):
            track = asyncio.run(lumen_tiktok._fetch_dsp_track_metadata(_Session(), media_data))
        assert track["title"] == "Dont Sleep (Interlude)"
        assert track["artist"] == "Philos"
        assert "600x600bb" in track["cover"]
        assert track["title"] not in caplog.text
        assert track["artist"] not in caplog.text
    finally:
        lumen_tiktok._DSP_TRACK_CACHE.clear()
        lumen_tiktok._DSP_TRACK_CACHE.update(original_cache)
        lumen_tiktok._DSP_DISABLED_UNTIL = original_disabled


def test_send_tiktok_music_diag_does_not_log_language_code(caplog):
    import logging

    marker = "PRIVATE-LANGUAGE-CODE"
    media_data = {
        "music": "https://media.example/track.mp3",
        "music_info": {"title": "Track", "author": "Artist"},
        "author": {"nickname": "Author"},
    }
    with caplog.at_level(logging.INFO, logger="bot"):
        _run_send_tiktok_music(media_data, language_code=marker)
    assert marker not in caplog.text
    assert f"sender_language_len={len(marker)}" in caplog.text


def test_send_tiktok_music_prefers_dsp_track_metadata(monkeypatch):
    # If DSP metadata is found, it takes priority over TikWM fields.
    from lumen import tiktok_flow as lumen_tiktok_flow

    incoming = _FakeIncomingMessage(999601)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    sent = {}

    class _AudioBot:
        async def send_audio(self, **kwargs):
            sent.update(kwargs)
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"fake-bytes"

    async def fake_dsp(session, media_data):
        return {"title": "Dont Sleep (Interlude)", "artist": "Philos", "cover": ""}

    monkeypatch.setattr(lumen_tiktok_flow, "_fetch_dsp_track_metadata", fake_dsp)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_write_mp3_tags", lambda *a, **k: None)
    monkeypatch.setattr(APP, "bot", _AudioBot())
    media_data = {
        "music": "https://example.com/sound.mp3",
        "music_info": {"title": "original sound - hhh31721", "author": "Hhh"},
        "author": {"nickname": "Hhh", "unique_id": "hhh31721"},
    }
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media_data, incoming, "Hhh", {}))
        assert sent.get("title") == "Dont Sleep (Interlude)"
        assert sent.get("performer") == "Philos"
    finally:
        lumen_chat_state.chat_state.pop(999601, None)


def test_log_safe_url_strips_user_query():
    # INFO logs received the full user URL through ?url=.
    from lumen.tiktok import _log_safe_url
    assert _log_safe_url("https://www.tikwm.com/api/?url=https%3A//vt.tiktok.com/secret&hd=1") == "https://www.tikwm.com/<path>"


def test_tiktok_candidate_rejection_does_not_log_signed_url(caplog):
    import logging

    secret = "SIGNED-USER-TOKEN"
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lumen_tiktok._tiktok_video_candidates({"play": f"ftp://media.example/video?token={secret}"}) == []
    assert secret not in caplog.text


@pytest.mark.parametrize("url, expected", [
    ("https://user:password@example.com/private?token=SECRET", "https://example.com/<path>"),
    ("https://example.com/%40private-account/video/1?token=SECRET", "https://example.com/<path>"),
    ("https://media.example/PRIVATE-PATH-SIGNATURE/video.mp4?token=SECRET", "https://media.example/<path>"),
    ("https://[broken/private", "<invalid-url>"),
    ("https://user:password/private", "<invalid-url>"),
    ("https://user%3Apassword%40example.com/private?token=SECRET", "<invalid-url>"),
    ("PRIVATE-ACCOUNT-TOKEN:/media", "<invalid-url>"),
    ("https://[2001:4860:4860::8888]/private?token=SECRET", "https://[2001:4860:4860::8888]/<path>"),
])
def test_log_safe_url_strips_private_components(url, expected):
    from lumen.tiktok import _log_safe_url
    assert _log_safe_url(url) == expected


def test_tiktok_dsp_no_song_id_does_not_disable_future_lookups():
    # a valid page without tt2dsp (the original audio) caused
    # a shared five-minute cooldown and deprived subsequent licensed tracks
    # metadata. Cooldown applies only when the page was not returned at all.
    import lumen.tiktok as lt

    class _Resp:
        status = 200

        def __init__(self, body):
            self._body = body
            self.headers = {}
            body_bytes = body.encode("utf-8")

            class _Content:
                async def iter_chunked(self, n):
                    yield body_bytes

            self.content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def text(self, errors=None):
            return self._body

    class _Session:
        def __init__(self, body):
            self._body = body

        def get(self, url, **kwargs):
            return _Resp(self._body)

    valid_no_song = (
        '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
        '{"music":{}}</script>'
    )
    old_disabled = lt._DSP_DISABLED_UNTIL
    lt._DSP_DISABLED_UNTIL = 0.0
    try:
        assert asyncio.run(lt._tiktok_dsp_song_id(_Session(valid_no_song), "1", "user"))[0] is None
        assert lt._DSP_DISABLED_UNTIL == 0.0
        # An anti-bot stub without hydration is a genuine failure; a cooldown is appropriate.
        assert asyncio.run(lt._tiktok_dsp_song_id(_Session("<html>challenge</html>"), "2", "user"))[0] is None
        assert lt._DSP_DISABLED_UNTIL > 0.0
    finally:
        lt._DSP_DISABLED_UNTIL = old_disabled


def test_send_tiktok_music_does_not_take_handle_tail_for_a_title():
    # "original sound - hhh31721" + nickname "Hhh" produced a trailing
    # "31721" as the title and "Hhh" as the artist. The full handle must
    # subtracted to the nickname; otherwise an unnamed sound passes itself off as a track.
    media_data = {
        "music": "https://example.com/sound.mp3",
        "music_info": {"title": "original sound - hhh31721", "author": "Hhh", "cover": ""},
        "author": {"nickname": "Hhh", "unique_id": "hhh31721"},
    }
    title, artist = _run_send_tiktok_music(media_data, language_code="ru")
    assert title == "Оригинальный звук"
    assert artist == "Hhh"


def test_send_tiktok_music_named_original_sound_preserves_real_title_and_author():
    # REGRESSION (a real discovered case): "original sound - Night, Blooming
    # Jasmine." — TikTok lets users name the original sound, and TikWM still
    # prefixes "original sound - " before this real title. After subtracting the
    # generic phrase remains "Night, Blooming Jasmine." — this is a MEANINGFUL
    # remainder, it means the sound is actually named, and replacing it with generic-
    # a caption is not allowed: the real title/author must be preserved as-is.
    media_data = {
        "music": "https://example.com/sound.mp3",
        "music_info": {"title": "original sound - Night, Blooming Jasmine.", "author": "Fakemink", "cover": "https://example.com/real_cover.jpg"},
        "author": {"nickname": "coltrdr", "unique_id": "coltrdr"},
    }
    title, artist = _run_send_tiktok_music(media_data, language_code="ru")
    assert title == "Night, Blooming Jasmine."
    assert artist == "Fakemink"
    # The VIDEO author's username (coltrdr) must not appear as an artist—it is not them
    # the sound's author; the sound was merely used in their video.
    assert artist != "coltrdr"


def test_send_tiktok_music_regular_named_track_unaffected():
    # An ordinary licensed song without a single mention of "original sound" in
    # in the title — should not have been touched by this logic in any version.
    media_data = {
        "music": "https://example.com/song.mp3",
        "music_info": {"title": "Blinding Lights", "author": "The Weeknd", "cover": "https://example.com/album_cover.jpg"},
        "author": {"nickname": "SomeUser", "unique_id": "someuser"},
    }
    title, artist = _run_send_tiktok_music(media_data, language_code="ru")
    assert title == "Blinding Lights"
    assert artist == "The Weeknd"


def test_send_tiktok_music_generic_original_sound_in_non_ru_en_source_language_still_localizes():
    # REGRESSION (debugging on August 11, 2026, real complaint): raw_music_title
    # TikTok generates it in the language of the ORIGINAL video's author (see the docstring
    # lumen_tiktok.py), and not necessarily ru/en. Previously, mentions_generic_phrase
    # checked only the literal "original audio"/"original sound"; Ukrainian
    # the phrase "original sound" matched none of them, so is_original_sound
    # incorrectly remained False, and a recipient of a link with Russian (or any
    # other)
    # Telegram interface showed a non-localized Ukrainian raw title
    # instead of a caption in HIS own language.
    media_data = {
        "music": "https://example.com/sound.mp3",
        "music_info": {"title": "оригінальний звук", "author": "videoposter", "cover": ""},
        "author": {"nickname": "VideoPosterNickname", "unique_id": "videoposter"},
    }
    title, artist = _run_send_tiktok_music(media_data, language_code="ru")
    assert title == "Оригинальный звук"
    assert artist == "videoposter"


def test_handle_tiktok_single_video_happy_path():
    # Regression for a space from the tech-debt audit: all 'building blocks' of the TikTok downloader
    # are covered by unit tests, but the orchestrating handle_tiktok itself is not. This test
    # it checks the entire “regular video” path: TikWM responds, the video “downloads”
    # (mocked), sent through bot.send_video.
    tikwm_json = {
        "code": 0,
        "data": {
            "play": "https://tikwm.com/sd.mp4", "size": 1000,
            "author": {"nickname": "TestAuthor"},
        },
    }

    incoming = _FakeIncomingMessage(999420)
    incoming.message_id = 1
    fake_bot = _FakeTikTokBot()

    tikwm_session = _FakeTikTokSession(tikwm_json)

    async def fake_get_http_session():
        return tikwm_session

    async def fake_resolve(session, url):
        return url  # the URL is already "allowed", not short

    async def fake_download_url_bin(session, url, headers=None, cap_bytes=None):
        return b"\x00" * 100  # not video bytes (not ftyp) — irrelevant to this test

    async def fake_probe_dims(path):
        return 0, 0, 0

    async def fake_thumb(path, duration):
        return None

    original_get_session = lumen_transport._get_http_session
    original_resolve = lumen_tiktok._resolve_tiktok_short
    original_download = lumen_tiktok._download_url_bin
    original_probe = lumen_tiktok._probe_video_dimensions
    original_thumb = lumen_tiktok._generate_video_thumbnail
    original_bot = APP.bot

    lumen_transport._get_http_session = fake_get_http_session
    lumen_tiktok._resolve_tiktok_short = fake_resolve
    lumen_tiktok._download_url_bin = fake_download_url_bin
    lumen_tiktok._probe_video_dimensions = fake_probe_dims
    lumen_tiktok._generate_video_thumbnail = fake_thumb
    APP.bot = fake_bot
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://www.tiktok.com/@test/video/123"))
        assert len(fake_bot.sent_videos) == 1
        # Exactly one request to TikWM on the first mirror: extra calls are now visible

        assert len(tikwm_session.requests) == 1
        assert tikwm_session.requests[0].startswith("https://www.tikwm.com/api/?url=")
    finally:
        lumen_transport._get_http_session = original_get_session
        lumen_tiktok._resolve_tiktok_short = original_resolve
        lumen_tiktok._download_url_bin = original_download
        lumen_tiktok._probe_video_dimensions = original_probe
        lumen_tiktok._generate_video_thumbnail = original_thumb
        APP.bot = original_bot


def test_handle_tiktok_normalizes_malformed_containers_before_dispatch(monkeypatch):
    # A malformed optional field must not prevent an otherwise valid video from being sent.
    tikwm_json = {
        "code": 0,
        "data": {
            "play": "https://tikwm.com/sd.mp4", "size": 1000,
            "images": 7,
            "author": "broken",
        },
    }
    incoming = _FakeIncomingMessage(999421)
    incoming.message_id = 1
    fake_bot = _FakeTikTokBot()
    tikwm_session = _FakeTikTokSession(tikwm_json)

    async def fake_get_http_session():
        return tikwm_session

    async def fake_resolve(session, url):
        return url

    async def fake_download_url_bin(session, url, headers=None, cap_bytes=None):
        return b"\x00" * 100

    async def fake_probe_dims(path):
        return 0, 0, 0

    async def fake_thumb(path, duration):
        return None

    monkeypatch.setattr(lumen_transport, "_get_http_session", fake_get_http_session)
    monkeypatch.setattr(lumen_tiktok, "_resolve_tiktok_short", fake_resolve)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download_url_bin)
    monkeypatch.setattr(lumen_tiktok, "_probe_video_dimensions", fake_probe_dims)
    monkeypatch.setattr(lumen_tiktok, "_generate_video_thumbnail", fake_thumb)
    monkeypatch.setattr(APP, "bot", fake_bot)

    asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://www.tiktok.com/@test/video/123"))

    assert len(fake_bot.sent_videos) == 1
    assert len(tikwm_session.requests) == 1


def test_handle_tiktok_slideshow_video_probing_respects_concurrency_cap(caplog):
    # Regression from a code-review finding (August 28, 2026): probing video slides
    # slideshow (real ffprobe/ffmpeg subprocesses for each) previously had no
    # concurrency limit — a slideshow with multiple video slides could
    # cause an uncontrolled surge of subprocesses in a resource-constrained container
    # resources. More video slides than TIKTOK_VIDEO_SLIDE_PROBE_CONCURRENCY —
    # verify that the number of genuinely concurrent probes never exceeds the limit.
    import logging

    n_video_slides = bot.TIKTOK_VIDEO_SLIDE_PROBE_CONCURRENCY + 3
    private_field = "PRIVATE-TIKWM-FIELD-TOKEN"
    video_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"  # passes _looks_like_video_bytes
    tikwm_json = {
        "code": 0,
        "data": {
            "images": [f"https://tikwm.com/slide{i}.jpg" for i in range(n_video_slides)],
            "author": {"nickname": "TestAuthor"},
            private_field: "untrusted",
        },
    }

    incoming = _FakeIncomingMessage(999433)
    incoming.message_id = 1
    fake_bot = _FakeTikTokBot()

    current_concurrent = 0
    max_concurrent_seen = 0
    lock = asyncio.Lock()

    tikwm_session = _FakeTikTokSession(tikwm_json)

    async def fake_get_http_session():
        return tikwm_session

    async def fake_resolve(session, url):
        return url

    async def fake_download_url_bin(session, url, headers=None, cap_bytes=None):
        return video_bytes

    async def fake_probe_and_thumbnail(item_bytes):
        nonlocal current_concurrent, max_concurrent_seen
        async with lock:
            current_concurrent += 1
            max_concurrent_seen = max(max_concurrent_seen, current_concurrent)
        # Without the 'already two' barrier: it limited observation to two and the cap
        # remained unchecked.
        await asyncio.sleep(0.05)
        async with lock:
            current_concurrent -= 1
        return 0, 0, 0, None

    original_get_session = lumen_transport._get_http_session
    original_resolve = lumen_tiktok._resolve_tiktok_short
    original_download = lumen_tiktok._download_url_bin
    original_probe_and_thumb = lumen_tiktok._probe_and_thumbnail_from_bytes
    original_bot = APP.bot

    lumen_transport._get_http_session = fake_get_http_session
    lumen_tiktok._resolve_tiktok_short = fake_resolve
    lumen_tiktok._download_url_bin = fake_download_url_bin
    lumen_tiktok._probe_and_thumbnail_from_bytes = fake_probe_and_thumbnail
    APP.bot = fake_bot
    try:
        with caplog.at_level(logging.DEBUG, logger="bot"):
            asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://www.tiktok.com/@test/video/456"))
        assert max_concurrent_seen == bot.TIKTOK_VIDEO_SLIDE_PROBE_CONCURRENCY
        assert private_field not in caplog.text
        assert "slideshow post field_count=" in caplog.text
        # The second TikWM download mirrors the old behavior; the real client limits the
        # network timeout.
        assert len(tikwm_session.requests) == 1
        assert tikwm_session.requests[0].startswith("https://www.tikwm.com/api/?url=")
    finally:
        lumen_transport._get_http_session = original_get_session
        lumen_tiktok._resolve_tiktok_short = original_resolve
        lumen_tiktok._download_url_bin = original_download
        lumen_tiktok._probe_and_thumbnail_from_bytes = original_probe_and_thumb
        APP.bot = original_bot


def test_handle_tiktok_slideshow_download_respects_concurrency_cap():
    # REGRESSION: slide downloading
    # slideshow went through asyncio.gather without any concurrency limit —
    # the same problem class already found and fixed for CPU-heavy
    # video-slide probing (see test_handle_tiktok_slideshow_video_probing_
    # respects_concurrency_cap above); only here the risk is not CPU but exhaustion
    # the shared _get_http_session connection pool (connector limit=40, shared with
    # ALL other bot traffic — Gemini/OpenRouter/Pollinations, etc.).
    n_slides = bot.TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY + 3
    tikwm_json = {
        "code": 0,
        "data": {
            "images": [f"https://tikwm.com/slide{i}.jpg" for i in range(n_slides)],
            "author": {"nickname": "TestAuthor"},
        },
    }

    incoming = _FakeIncomingMessage(999434)
    incoming.message_id = 1
    fake_bot = _FakeTikTokBot()

    current_concurrent = 0
    max_concurrent_seen = 0
    lock = asyncio.Lock()

    tikwm_session = _FakeTikTokSession(tikwm_json)

    async def fake_get_http_session():
        return tikwm_session

    async def fake_resolve(session, url):
        return url

    async def fake_download_url_bin(session, url, headers=None, cap_bytes=None):
        nonlocal current_concurrent, max_concurrent_seen
        async with lock:
            current_concurrent += 1
            max_concurrent_seen = max(max_concurrent_seen, current_concurrent)
        # Without the "already two" barrier: it limited observation to a pair itself, and the cap
        # remained unverified.
        await asyncio.sleep(0.05)
        async with lock:
            current_concurrent -= 1
        return b"\xff\xd8\xff\xe0fake jpeg bytes"  # not ftyp -> ordinary photo, not a video slide

    original_get_session = lumen_transport._get_http_session
    original_resolve = lumen_tiktok._resolve_tiktok_short
    original_download = lumen_tiktok._download_url_bin
    original_bot = APP.bot
    original_slot = bot._media_download_slot

    class _NoSlot:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    lumen_transport._get_http_session = fake_get_http_session
    lumen_tiktok._resolve_tiktok_short = fake_resolve
    lumen_tiktok._download_url_bin = fake_download_url_bin
    APP.bot = fake_bot
    # The shared media slot (MEDIA_GLOBAL_CONCURRENCY, 2 at defaults) is the real download
    # ceiling, so removing it is what exposes the TikTok slide cap itself; production
    # parallelism stays min(8, 2) = 2.
    bot._media_download_slot = lambda: _NoSlot()
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://www.tiktok.com/@test/video/789"))
        # The cap is not exceeded and concurrency is real: without a semaphore, 11 would be observed.
        assert max_concurrent_seen <= bot.TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY
        assert max_concurrent_seen > 2
        # Exactly one TikWM request on the first mirror: extra requests are now visible.
        assert len(tikwm_session.requests) == 1
        assert tikwm_session.requests[0].startswith("https://www.tikwm.com/api/?url=")
    finally:
        lumen_transport._get_http_session = original_get_session
        lumen_tiktok._resolve_tiktok_short = original_resolve
        lumen_tiktok._download_url_bin = original_download
        APP.bot = original_bot
        bot._media_download_slot = original_slot


def test_handle_tiktok_no_media_found_gives_user_facing_error():
    tikwm_json = {"code": 0, "data": {"author": {"nickname": "TestAuthor"}}}  # there is neither play nor images

    incoming = _FakeIncomingMessage(999421)
    incoming.message_id = 2

    tikwm_session = _FakeTikTokSession(tikwm_json)

    async def fake_get_http_session():
        return tikwm_session

    async def fake_resolve(session, url):
        return url

    original_get_session = lumen_transport._get_http_session
    original_resolve = lumen_tiktok._resolve_tiktok_short
    lumen_transport._get_http_session = fake_get_http_session
    lumen_tiktok._resolve_tiktok_short = fake_resolve
    try:
        # handle_tiktok catches the exception itself and edits the status message —
        # does not propagate outward; check that it does not fail with an unhandled
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://www.tiktok.com/@test/video/456"))
        # A9-1: the name promises a user-facing error — check that the text really
        # is shown to the user, rather than merely "not crashing".
        expected = lumen_chat_state._t(999421, "tiktok_no_media")
        shown = [text for msg in incoming.sent for text, _ in msg.edits]
        assert shown and expected[:50] in shown[0]
        # Exactly one request to TikWM on the first mirror: extra calls are now visible.
        assert len(tikwm_session.requests) == 1
        assert tikwm_session.requests[0].startswith("https://www.tikwm.com/api/?url=")
    finally:
        lumen_transport._get_http_session = original_get_session
        lumen_tiktok._resolve_tiktok_short = original_resolve
        lumen_chat_state.chat_state.pop(999421, None)


def test_handle_tiktok_known_user_facing_error_logs_as_warning_not_exception(caplog):
    # REGRESSION: TikTokUserFacingError is known and already
    # a processed outcome (video unavailable, etc.) for which the user
    # gets readable text. Previously there was an unconditional log.exception (ERROR)
    # for EACH exception — created a Sentry issue even for routine cases (see
    # LUMEN-1: 24 events in a month turned out to be this class). Now — log.warning
    # without a traceback; log.exception remains only for genuinely unexpected
    # errors.
    import logging
    tikwm_json = {"code": 0, "data": {"author": {"nickname": "TestAuthor"}}}  # there is neither play nor images

    incoming = _FakeIncomingMessage(999422)
    incoming.message_id = 3

    tikwm_session = _FakeTikTokSession(tikwm_json)

    async def fake_get_http_session():
        return tikwm_session

    async def fake_resolve(session, url):
        return url

    original_get_session = lumen_transport._get_http_session
    original_resolve = lumen_tiktok._resolve_tiktok_short
    lumen_transport._get_http_session = fake_get_http_session
    lumen_tiktok._resolve_tiktok_short = fake_resolve
    try:
        with caplog.at_level(logging.WARNING, logger="bot"):
            asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://www.tiktok.com/@test/video/789"))
        levels = [r.levelname for r in caplog.records if "TikTok download" in r.getMessage()]
        assert levels == ["WARNING"]
        # Exactly one TikWM request on the first mirror: extra calls are now visible.
        assert len(tikwm_session.requests) == 1
        assert tikwm_session.requests[0].startswith("https://www.tikwm.com/api/?url=")
    finally:
        lumen_transport._get_http_session = original_get_session
        lumen_tiktok._resolve_tiktok_short = original_resolve


def test_fetch_tikwm_media_data_returns_data_on_first_mirror_success():
    resp = _FakeTikwmApiResponse(status=200, json_body={"code": 0, "data": {"play": "x"}})
    session = _FakeTikwmApiSession([resp])
    result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(session, "https://www.tiktok.com/@u/video/1", {}))
    assert result == {"play": "x"}
    assert len(session.requested_urls) == 1


def test_fetch_tikwm_media_data_falls_back_to_second_mirror_on_403():
    responses = [
        _FakeTikwmApiResponse(status=403, body_bytes=b"Forbidden"),
        _FakeTikwmApiResponse(status=200, json_body={"code": 0, "data": {"play": "y"}}),
    ]
    session = _FakeTikwmApiSession(responses)
    result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(session, "https://www.tiktok.com/@u/video/2", {}))
    assert result == {"play": "y"}
    assert len(session.requested_urls) == 2


def test_fetch_tikwm_media_data_retries_once_after_both_mirrors_403():
    # First round (both mirrors): 403; second round, the very first mirror: success.
    responses = [
        _FakeTikwmApiResponse(status=403, body_bytes=b"Forbidden"),
        _FakeTikwmApiResponse(status=403, body_bytes=b"Forbidden"),
        _FakeTikwmApiResponse(status=200, json_body={"code": 0, "data": {"play": "z"}}),
        _FakeTikwmApiResponse(status=200, json_body={"code": 0, "data": {"play": "unused"}}),
    ]
    session = _FakeTikwmApiSession(responses)
    result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(session, "https://www.tiktok.com/@u/video/3", {}))
    assert result == {"play": "z"}
    assert len(session.requested_urls) == 3  # the third request already succeeds — the fourth is unnecessary


def test_fetch_tikwm_media_data_returns_none_when_still_403_after_retry():
    # No round (2 mirrors x 2 rounds = 4 attempts) succeeded — give up,
    # without endless retries (exactly one retry, no more).
    responses = [_FakeTikwmApiResponse(status=403, body_bytes=b"Forbidden") for _ in range(4)]
    session = _FakeTikwmApiSession(responses)
    result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(session, "https://www.tiktok.com/@u/video/4", {}))
    assert result is None
    assert len(session.requested_urls) == 4


def test_fetch_tikwm_media_data_no_retry_round_on_permanent_tikwm_error_code():
    # code != 0 with HTTP 200 (for example, "private video") really
    # an unavailable video, not a sign of throttling (403); there is no second round here
    # should not happen, even if both mirrors returned such an error.
    responses = [
        _FakeTikwmApiResponse(status=200, json_body={"code": -1, "msg": "private video"}),
        _FakeTikwmApiResponse(status=200, json_body={"code": -1, "msg": "private video"}),
    ]
    session = _FakeTikwmApiSession(responses)
    result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(session, "https://www.tiktok.com/@u/video/5", {}))
    assert result is None
    assert len(session.requested_urls) == 2


def test_fetch_tikwm_media_data_throttles_between_requests():
    # Regression for the purpose of the fix itself: if the "previous TikWM request" was just made,
    # the next one must wait (rather than fire immediately, as before).
    from lumen import tiktok as lumen_tiktok
    responses = [
        _FakeTikwmApiResponse(status=403, body_bytes=b"Forbidden"),
        _FakeTikwmApiResponse(status=200, json_body={"code": 0, "data": {"play": "w"}}),
    ]
    session = _FakeTikwmApiSession(responses)
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    original_sleep = lumen_tiktok._sleep
    lumen_tiktok._sleep = fake_sleep
    lumen_tiktok._tikwm_last_request_ts = time.monotonic()  # "the request was just made"
    try:
        asyncio.run(lumen_tiktok._fetch_tikwm_media_data(session, "https://www.tiktok.com/@u/video/6", {}))
        assert sleep_calls  # at least one pause before the next request
        assert all(s > 0 for s in sleep_calls)
    finally:
        lumen_tiktok._sleep = original_sleep
        lumen_tiktok._tikwm_last_request_ts = None


def test_fetch_tikwm_media_data_sends_referer_and_origin_headers():
    # 12.08.2026: TikWM returns 403 without the proper Referer/Origin for tikwm.com (best-effort);
    # duplicate headers do not help.
    resp = _FakeTikwmApiResponse(status=200, json_body={"code": 0, "data": {"play": "x"}})
    session = _FakeTikwmApiSession([resp])
    asyncio.run(lumen_tiktok._fetch_tikwm_media_data(session, "https://www.tiktok.com/@u/video/7", {"User-Agent": "test-ua"}))
    sent_headers = session.requested_headers[0]
    assert sent_headers["Referer"] == "https://www.tikwm.com/"
    assert sent_headers["Origin"] == "https://www.tikwm.com"
    assert sent_headers["User-Agent"] == "test-ua"


def test_fetch_tikwm_media_data_uses_single_proxy_endpoint_when_configured():
    resp = _FakeTikwmApiResponse(status=200, json_body={"code": 0, "data": {"play": "via-proxy"}})
    session = _FakeTikwmApiSession([resp])
    result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(
        session, "https://www.tiktok.com/@u/video/1", {},
        proxy_base_url="https://proxy.example.com/fetch/www.tikwm.com",
    ))
    assert result == {"play": "via-proxy"}
    # Exactly ONE request (not two mirrors) — the proxy itself decides which actual
    # to the TikWM host; duplicating mirrors through it is no longer necessary.
    assert session.requested_urls == [
        "https://proxy.example.com/fetch/www.tikwm.com/api/?url=https%3A//www.tiktok.com/%40u/video/1&hd=1"
    ]


def test_fetch_tikwm_media_data_proxy_endpoint_respects_hd_flag():
    resp = _FakeTikwmApiResponse(status=200, json_body={"code": 0, "data": {"play": "x"}})
    session = _FakeTikwmApiSession([resp])
    asyncio.run(lumen_tiktok._fetch_tikwm_media_data(
        session, "https://www.tiktok.com/@u/video/1", {}, hd=False,
        proxy_base_url="https://proxy.example.com/fetch/www.tikwm.com",
    ))
    assert "&hd=1" not in session.requested_urls[0]


def test_fetch_tikwm_media_data_proxy_still_retries_once_on_403():
    # The retry round on 403 (see _TIKWM_RETRY_BACKOFF_SEC) is not tied to the presence of
    # two mirrors — with a single proxy endpoint, a retry must also
    # work (who knows, perhaps it is a transient error on the proxy side).
    responses = [
        _FakeTikwmApiResponse(status=403, body_bytes=b""),
        _FakeTikwmApiResponse(status=200, json_body={"code": 0, "data": {"play": "retried"}}),
    ]
    session = _FakeTikwmApiSession(responses)
    result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(
        session, "https://www.tiktok.com/@u/video/1", {},
        proxy_base_url="https://proxy.example.com/fetch/www.tikwm.com",
    ))
    assert result == {"play": "retried"}
    assert len(session.requested_urls) == 2


def test_fetch_tikwm_media_data_without_proxy_still_uses_both_direct_mirrors():
    # Backward-compatibility regression: proxy_base_url="" (the default, as before
    # when TIKWM_API_BASE_URL was unset in env) should
    # preserve the old behavior: both direct mirrors, without a single change.
    resp = _FakeTikwmApiResponse(status=200, json_body={"code": 0, "data": {"play": "direct"}})
    session = _FakeTikwmApiSession([resp])
    result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(session, "https://www.tiktok.com/@u/video/1", {}))
    assert result == {"play": "direct"}
    assert session.requested_urls[0].startswith("https://www.tikwm.com/api/?url=")


def test_fetch_tikwm_media_data_logs_ip_block_hint_when_all_attempts_403_with_empty_body(caplog):
    # Regression for a real incident (August 12, 2026): a valid URL plus a valid
    # throttling + ALL attempts (both mirrors, both rounds) returned 403 with an empty body —
    # this is a specific pattern deserving a separate, easily recognizable
    # in the diagnostic log (instead of another hour of Sentry archaeology next time).
    import logging
    responses = [_FakeTikwmApiResponse(status=403, body_bytes=b"") for _ in range(4)]
    session = _FakeTikwmApiSession(responses)
    with caplog.at_level(logging.WARNING, logger="bot"):
        result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(session, "https://www.tiktok.com/@u/video/8", {}))
    assert result is None
    messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "[tikwm][diag]" in messages


def test_fetch_tikwm_media_data_no_ip_block_hint_when_body_not_empty(caplog):
    # The error has real text (for example, an actual rate-limit message), so
    # this is a DIFFERENT, more informative case; do not confuse it with the hypothesis
    # about IP blocking (an empty body is a specific sign of exactly that).
    import logging
    responses = [_FakeTikwmApiResponse(status=403, body_bytes=b"Rate limited") for _ in range(4)]
    session = _FakeTikwmApiSession(responses)
    with caplog.at_level(logging.WARNING, logger="bot"):
        result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(session, "https://www.tiktok.com/@u/video/9", {}))
    assert result is None
    messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "[tikwm][diag]" not in messages


def test_fetch_tikwm_media_data_no_ip_block_hint_on_success(caplog):
    # A successful response (even after earlier failed attempts) must not
    # be counted incorrectly as "everything was 403"; the counter must reset.
    import logging
    responses = [
        _FakeTikwmApiResponse(status=403, body_bytes=b""),
        _FakeTikwmApiResponse(status=200, json_body={"code": 0, "data": {"play": "ok"}}),
    ]
    session = _FakeTikwmApiSession(responses)
    with caplog.at_level(logging.WARNING, logger="bot"):
        result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(session, "https://www.tiktok.com/@u/video/10", {}))
    assert result == {"play": "ok"}
    messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "[tikwm][diag]" not in messages


def test_fetch_tikwm_media_data_with_proxy_fallback_uses_backup_when_primary_fails():
    original_primary = bot.TIKWM_API_BASE_URL
    original_fallbacks = bot._TIKWM_API_BASE_URL_FALLBACKS
    bot.TIKWM_API_BASE_URL = "https://primary.example.com/fetch/www.tikwm.com"
    bot._TIKWM_API_BASE_URL_FALLBACKS = ["https://backup.example.com/fetch/www.tikwm.com"]

    calls = []

    async def fake_fetch(session, resolved_url, headers, *, proxy_base_url=""):
        calls.append(proxy_base_url)
        if proxy_base_url == bot.TIKWM_API_BASE_URL:
            return None  # primary proxy “unavailable”
        return {"play": "via-backup"}

    original_fetch = lumen_tiktok._fetch_tikwm_media_data
    lumen_tiktok._fetch_tikwm_media_data = fake_fetch
    try:
        result = asyncio.run(lumen_tiktok_flow._fetch_tikwm_media_data_with_proxy_fallback(None, "https://www.tiktok.com/@u/video/1", {}))
        assert result == {"play": "via-backup"}
        assert calls == [
            "https://primary.example.com/fetch/www.tikwm.com",
            "https://backup.example.com/fetch/www.tikwm.com",
        ]
    finally:
        lumen_tiktok._fetch_tikwm_media_data = original_fetch
        bot.TIKWM_API_BASE_URL = original_primary
        bot._TIKWM_API_BASE_URL_FALLBACKS = original_fallbacks


def test_fetch_tikwm_media_data_with_proxy_fallback_none_when_all_fail():
    original_primary = bot.TIKWM_API_BASE_URL
    original_fallbacks = bot._TIKWM_API_BASE_URL_FALLBACKS
    bot.TIKWM_API_BASE_URL = "https://primary.example.com/fetch/www.tikwm.com"
    bot._TIKWM_API_BASE_URL_FALLBACKS = ["https://backup.example.com/fetch/www.tikwm.com"]

    async def fake_fetch(session, resolved_url, headers, *, proxy_base_url=""):
        return None

    original_fetch = lumen_tiktok._fetch_tikwm_media_data
    lumen_tiktok._fetch_tikwm_media_data = fake_fetch
    try:
        result = asyncio.run(lumen_tiktok_flow._fetch_tikwm_media_data_with_proxy_fallback(None, "https://www.tiktok.com/@u/video/1", {}))
        assert result is None
    finally:
        lumen_tiktok._fetch_tikwm_media_data = original_fetch
        bot.TIKWM_API_BASE_URL = original_primary
        bot._TIKWM_API_BASE_URL_FALLBACKS = original_fallbacks


def test_fetch_tikwm_media_data_with_proxy_fallback_unchanged_when_unconfigured():
    # Backward compatibility: TIKWM_API_BASE_URL is unset — the only call
    # with proxy_base_url="" (direct mode, as before).
    original_primary = bot.TIKWM_API_BASE_URL
    original_fallbacks = bot._TIKWM_API_BASE_URL_FALLBACKS
    bot.TIKWM_API_BASE_URL = ""
    bot._TIKWM_API_BASE_URL_FALLBACKS = []

    calls = []

    async def fake_fetch(session, resolved_url, headers, *, proxy_base_url=""):
        calls.append(proxy_base_url)
        return {"play": "direct"}

    original_fetch = lumen_tiktok._fetch_tikwm_media_data
    lumen_tiktok._fetch_tikwm_media_data = fake_fetch
    try:
        result = asyncio.run(lumen_tiktok_flow._fetch_tikwm_media_data_with_proxy_fallback(None, "https://www.tiktok.com/@u/video/1", {}))
        assert result == {"play": "direct"}
        assert calls == [""]
    finally:
        lumen_tiktok._fetch_tikwm_media_data = original_fetch
        bot.TIKWM_API_BASE_URL = original_primary
        bot._TIKWM_API_BASE_URL_FALLBACKS = original_fallbacks


def test_download_url_bin_returns_bytes_under_the_cap():
    resp = _FakeDownloadResponse([b"abc", b"def"])
    session = _FakeDownloadSession(resp)
    result = asyncio.run(lumen_tiktok._download_url_bin(session, "https://tikwm.com/x.jpg"))
    assert result == b"abcdef"


def test_download_url_bin_rejects_upfront_via_content_length_header():
    # Content-Length exceeds the limit—reject BEFORE reading the body at all (fast
    # path, saving traffic and time; see the _download_url_bin docstring.
    resp = _FakeDownloadResponse([b"should not be read"], content_length=str(lumen_tiktok.TIKTOK_DOWNLOAD_MAX_BYTES + 1))
    session = _FakeDownloadSession(resp)
    result = asyncio.run(lumen_tiktok._download_url_bin(session, "https://tikwm.com/huge.mp4"))
    assert result == b"" and result.reason == "too_big"


def test_download_url_bin_aborts_mid_stream_when_no_content_length_but_body_too_big():
    # The server did NOT send Content-Length (normal for chunked responses) — the body
    # must still not be downloaded entirely into memory if the total exceeds
    # limit; the check is streaming, based on bytes actually received.
    original_cap = lumen_tiktok.TIKTOK_DOWNLOAD_MAX_BYTES
    lumen_tiktok.TIKTOK_DOWNLOAD_MAX_BYTES = 10
    try:
        resp = _FakeDownloadResponse([b"12345", b"67890", b"11111"])  # 15 bytes total > limit of 10
        session = _FakeDownloadSession(resp)
        result = asyncio.run(lumen_tiktok._download_url_bin(session, "https://tikwm.com/huge.mp4"))
        assert result == b"" and result.reason == "too_big"
    finally:
        lumen_tiktok.TIKTOK_DOWNLOAD_MAX_BYTES = original_cap


def test_download_url_bin_exactly_at_cap_still_succeeds():
    original_cap = lumen_tiktok.TIKTOK_DOWNLOAD_MAX_BYTES
    lumen_tiktok.TIKTOK_DOWNLOAD_MAX_BYTES = 10
    try:
        resp = _FakeDownloadResponse([b"1234567890"])  # exactly 10 bytes == the limit, not more
        session = _FakeDownloadSession(resp)
        result = asyncio.run(lumen_tiktok._download_url_bin(session, "https://tikwm.com/exact.jpg"))
        assert result == b"1234567890"
    finally:
        lumen_tiktok.TIKTOK_DOWNLOAD_MAX_BYTES = original_cap


def test_download_url_bin_ignores_malformed_content_length_header():
    # A non-numeric Content-Length must not crash the function with an exception: simply
    # skip the fast path and rely on the streaming check below.
    resp = _FakeDownloadResponse([b"ok"], content_length="not-a-number")
    session = _FakeDownloadSession(resp)
    result = asyncio.run(lumen_tiktok._download_url_bin(session, "https://tikwm.com/x.jpg"))
    assert result == b"ok"


def test_download_url_bin_refuses_non_http_scheme_without_fetching():
    # Regression URLs come from a third party's JSON — non-HTTP
    # The checker preserves the old behavior (if it took the wrong branch, None
    #     becomes zero).
    session = _FakeDownloadSession(_FakeDownloadResponse([b"should never be fetched"]))
    for url in ("file:///etc/passwd", "ftp://evil.example/x.mp4"):
        result = asyncio.run(lumen_tiktok._download_url_bin(session, url))
        assert result == b"" and result.reason == "transient"


def test_host_resolves_to_public_blocks_internal_addresses():
    # SSRF guard: literals are checked without DNS, and everything non-public is blocked.
    assert lumen_tiktok._host_resolves_to_public("8.8.8.8") is True
    assert lumen_tiktok._host_resolves_to_public("127.0.0.1") is False
    assert lumen_tiktok._host_resolves_to_public("10.0.0.5") is False
    assert lumen_tiktok._host_resolves_to_public("192.168.1.20") is False
    assert lumen_tiktok._host_resolves_to_public("169.254.169.254") is False
    assert lumen_tiktok._host_resolves_to_public("::1") is False
    assert lumen_tiktok._host_resolves_to_public("localhost") is False
    assert lumen_tiktok._host_resolves_to_public("") is False
    assert lumen_tiktok._host_resolves_to_public(None) is False


def test_download_url_bin_refuses_internal_ips_without_fetching():
    # The same guard throughout: execution never reaches session.get.
    class _ExplodingSession:
        def get(self, *args, **kwargs):
            raise AssertionError("no fetch must happen for internal IPs")

    session = _ExplodingSession()
    for url in (
        "http://127.0.0.1/evil.mp4",
        "http://10.1.2.3/evil.mp4",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/evil.mp4",
    ):
        result = asyncio.run(lumen_tiktok._download_url_bin(session, url))
        assert result == b"" and result.reason == "transient"


def test_download_url_bin_non_200_status_is_transient():
    resp = _FakeDownloadResponse([b"error page"], status=404)
    session = _FakeDownloadSession(resp)
    result = asyncio.run(lumen_tiktok._download_url_bin(session, "https://tikwm.com/missing.jpg"))
    assert result == b"" and result.reason == "transient"


def test_download_url_bin_follows_only_public_redirect_hops():
    # The redirect is checked before the request: download a public next hop, but a chain
    # is recorded in requests. Previously the client followed redirects itself, and the check
    # of the final host happened only after contacting it.
    mapping = {
        "http://8.8.8.8/start.jpg": _RedirectDownloadResponse(302, {"Location": "http://8.8.4.4/final.jpg"}),
        "http://8.8.4.4/final.jpg": _FakeDownloadResponse([b"ok"]),
    }
    session = _RedirectDownloadSession(mapping)
    result = asyncio.run(lumen_tiktok._download_url_bin(session, "http://8.8.8.8/start.jpg"))
    assert result == b"ok"
    assert session.requested == ["http://8.8.8.8/start.jpg", "http://8.8.4.4/final.jpg"]


def test_download_url_bin_refuses_internal_redirect_before_fetching_it():
    # An internal address in Location must stop the chain before a request is made to it.
    mapping = {
        "http://8.8.8.8/start.jpg": _RedirectDownloadResponse(302, {"Location": "http://127.0.0.1/evil.mp4"}),
    }
    session = _RedirectDownloadSession(mapping)
    result = asyncio.run(lumen_tiktok._download_url_bin(session, "http://8.8.8.8/start.jpg"))
    assert result == b"" and result.reason == "transient"
    assert session.requested == ["http://8.8.8.8/start.jpg"]


def test_checked_redirect_url_does_not_log_signed_target(caplog, monkeypatch):
    import logging

    secret = "SIGNED-REDIRECT-TOKEN"
    monkeypatch.setattr(lumen_tiktok, "_host_resolves_to_public", lambda host: False)
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert lumen_tiktok._checked_redirect_url(
            "https://media.example/start", f"https://127.0.0.1/private?token={secret}",
        ) is None
    assert secret not in caplog.text


def test_download_url_bin_refuses_non_http_redirect_target():
    # A Location with a scheme other than http(s) — reject before the request, rather than trying to download.
    mapping = {
        "http://8.8.8.8/start.jpg": _RedirectDownloadResponse(302, {"Location": "file:///etc/passwd"}),
    }
    session = _RedirectDownloadSession(mapping)
    result = asyncio.run(lumen_tiktok._download_url_bin(session, "http://8.8.8.8/start.jpg"))
    assert result == b"" and result.reason == "transient"
    assert session.requested == ["http://8.8.8.8/start.jpg"]


def test_download_url_bin_stops_on_redirect_without_location():
    # A redirect without Location is a dead end, not an infinite loop or an arbitrary download.
    mapping = {
        "http://8.8.8.8/start.jpg": _RedirectDownloadResponse(302, {}),
    }
    session = _RedirectDownloadSession(mapping)
    result = asyncio.run(lumen_tiktok._download_url_bin(session, "http://8.8.8.8/start.jpg"))
    assert result == b"" and result.reason == "transient"
    assert session.requested == ["http://8.8.8.8/start.jpg"]


def test_download_url_bin_stops_after_too_many_redirects():
    # Protection against redirect loops: more than the hop limit means refusal.
    mapping = {
        f"http://8.8.8.8/hop{i}.jpg": _RedirectDownloadResponse(302, {"Location": f"http://8.8.8.8/hop{i + 1}.jpg"})
        for i in range(7)
    }
    session = _RedirectDownloadSession(mapping)
    result = asyncio.run(lumen_tiktok._download_url_bin(session, "http://8.8.8.8/hop0.jpg"))
    assert result == b"" and result.reason == "transient"
    assert len(session.requested) == lumen_tiktok._DOWNLOAD_MAX_REDIRECTS + 1


def test_communicate_process_returns_output_on_success():
    proc = _FakeProc()
    out, err = asyncio.run(lumen_tiktok._communicate_process(proc, timeout=5))
    assert (out, err) == (b"out", b"err")
    assert not proc.killed


def test_communicate_process_kills_hung_process_on_timeout():
    async def run():
        proc = _FakeProc(hang=True)
        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await lumen_tiktok._communicate_process(proc, timeout=0.05)
        elapsed = time.monotonic() - started
        assert proc.killed
        assert proc.wait_count >= 1
        return elapsed

    elapsed = asyncio.run(run())
    assert elapsed < 30


def test_communicate_process_cleans_up_when_outer_task_cancelled():
    async def run():
        proc = _FakeProc(hang=True)
        task = asyncio.create_task(lumen_tiktok._communicate_process(proc, timeout=5))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(5):
            if proc.killed and task.done():
                break
            await asyncio.sleep(0.01)
        assert proc.killed
        assert task.cancelled()

    asyncio.run(run())


def test_communicate_process_propagates_communicate_failure():
    async def run():
        proc = _FakeProc(fail_communicate=True)
        with pytest.raises(RuntimeError):
            await lumen_tiktok._communicate_process(proc, timeout=5)
        assert proc.wait_count >= 1

    asyncio.run(run())


def test_communicate_process_bounds_drain_and_reraises_cancel(monkeypatch):
    # communicate survives kill: draining is bounded, the task is removed, the external
    # cancellation propagates rather than being swallowed by continued waiting.
    import threading

    class _UnkillableProc:
        def __init__(self):
            self.killed = False
            self.returncode = None

        def kill(self):
            self.killed = True

        async def communicate(self):
            await asyncio.sleep(3600)

        async def wait(self):
            return self.returncode

    drain_sec = getattr(lumen_tiktok, "_COMMUNICATE_DRAIN_SEC", 5.0)
    monkeypatch.setattr(lumen_tiktok, "_COMMUNICATE_DRAIN_SEC", 0.05, raising=False)

    def _timeout_path():
        # The old code hung forever while draining; catch it with a join timeout so the suite does not hang.
        outcome = {}

        def _target():
            async def _run():
                started = time.monotonic()
                try:
                    await lumen_tiktok._communicate_process(_UnkillableProc(), timeout=0.05)
                    outcome["result"] = ("returned", time.monotonic() - started)
                except asyncio.TimeoutError:
                    outcome["result"] = ("timeout", time.monotonic() - started)
                except asyncio.CancelledError:
                    outcome["result"] = ("cancelled", time.monotonic() - started)

            asyncio.run(_run())

        thread = threading.Thread(target=_target, daemon=True)
        thread.start()
        thread.join(timeout=5)
        return outcome.get("result", ("hung", 5.0))

    async def _cancel_path():
        proc = _UnkillableProc()
        task = asyncio.create_task(lumen_tiktok._communicate_process(proc, timeout=30))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=2)
            return "returned"
        except asyncio.CancelledError:
            return "cancelled"
        except asyncio.TimeoutError:
            return "hung"

    kind, elapsed = _timeout_path()
    assert kind == "timeout"
    assert elapsed < drain_sec + 4
    assert asyncio.run(_cancel_path()) == "cancelled"


def test_slideshow_status_uses_localized_key():
    # The slideshow status was hardcoded in Russian — now it is the tiktok_dl_slideshow key with placeholders.
    # Check exact equality with the string in the chat language, not "the word appears somewhere"
    # slideshow": the previous check with an or-chain passed on any of the three
    # variants and actually tested only the English default.
    from lumen.lang import t as lang_t
    chat_id = 999451
    try:
        text = lumen_chat_state._t(chat_id, "tiktok_dl_slideshow", shown=35, total=40)
        assert "35/40" in text
        assert text == lang_t(lumen_chat_state._chat_lang(chat_id), "tiktok_dl_slideshow", shown=35, total=40)
        for code in ("ru", "en", "be", "kk"):
            localized = lang_t(code, "tiktok_dl_slideshow", shown=7, total=9)
            assert "7/9" in localized, code
            # Same numbers as text: otherwise the strings differ only by 35/40
            # against 7/9 and "broken localization" passed.
            same_args = lang_t(code, "tiktok_dl_slideshow", shown=35, total=40)
            if code != lumen_chat_state._chat_lang(chat_id):
                assert same_args != text, f"{code} повторяет язык чата"
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)


def test_send_tiktok_music_passes_audio_duration():
    # Without an explicit duration, Telegram shows 0:00 — probing must reach send_audio.
    from lumen import tiktok_flow as lumen_tiktok_flow

    incoming = _FakeIncomingMessage(999452)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    sent = {}

    class _AudioBot:
        async def send_audio(self, **kwargs):
            sent.update(kwargs)
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"fake-bytes"

    async def fake_probe(path):
        return 42

    def fake_write_tags(path, title, artist, cover):
        pass

    media_data = {
        "music": "https://tikwm.com/song.mp3",
        "music_info": {"title": "Song", "author": "Auth"},
        "author": {"nickname": "Nick", "unique_id": "@nick"},
    }
    original_download = lumen_tiktok._download_url_bin
    original_write_tags = lumen_tiktok._write_mp3_tags
    original_probe = lumen_tiktok._probe_audio_duration
    original_bot = APP.bot
    lumen_tiktok._download_url_bin = fake_download
    lumen_tiktok._write_mp3_tags = fake_write_tags
    lumen_tiktok._probe_audio_duration = fake_probe
    APP.bot = _AudioBot()
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media_data, incoming, "Nick", {}))
        assert sent.get("duration") == 42
        assert sent.get("title") == "Song"
    finally:
        lumen_tiktok._download_url_bin = original_download
        lumen_tiktok._write_mp3_tags = original_write_tags
        lumen_tiktok._probe_audio_duration = original_probe
        APP.bot = original_bot
        lumen_chat_state.chat_state.pop(999452, None)


def _run_music_capturing_audio(media_data, chat_id=999454, author="Nick"):
    from lumen import tiktok_flow as lumen_tiktok_flow
    incoming = _FakeIncomingMessage(chat_id)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    sent = {}

    class _AudioBot:
        async def send_audio(self, **kwargs):
            sent.update(kwargs)
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"fake-bytes"

    def fake_write_tags(path, title, artist, cover):
        pass

    original_download = lumen_tiktok._download_url_bin
    original_write_tags = lumen_tiktok._write_mp3_tags
    original_bot = APP.bot
    lumen_tiktok._download_url_bin = fake_download
    lumen_tiktok._write_mp3_tags = fake_write_tags
    APP.bot = _AudioBot()
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media_data, incoming, author, {}))
    finally:
        lumen_tiktok._download_url_bin = original_download
        lumen_tiktok._write_mp3_tags = original_write_tags
        APP.bot = original_bot
        lumen_chat_state.chat_state.pop(chat_id, None)
    return sent


@pytest.mark.parametrize(("field", "value"), [
    ("author", []), ("author", "broken"), ("author", None),
    ("music_info", []), ("music_info", "broken"), ("music_info", None),
])
def test_send_tiktok_music_normalizes_malformed_nested_objects(field, value):
    # external JSON must not turn a downloaded MP3 into loss of audio.
    media_data = {
        "music": "https://tikwm.com/song.mp3",
        "music_info": {"title": "Night Drive", "author": "Safe Artist", "cover": ""},
        "author": {"nickname": "Poster", "unique_id": "poster"},
    }
    media_data[field] = value
    sent = _run_music_capturing_audio(media_data)
    assert sent.get("audio") is not None
    if field == "music_info":
        assert sent["title"] == lumen_chat_state._t(999454, "tiktok_music")
        assert sent["performer"] == "Nick"
    else:
        assert sent["title"] == "Night Drive"
        assert sent["performer"] == "Safe Artist"


@pytest.mark.parametrize(("title", "music_author", "author"), [
    (123, ["bad artist"], "Nick"),
    (["bad title"], 456, "Nick"),
    (123, 456, ["bad fallback"]),
    (["bad title"], [], 789),
])
def test_send_tiktok_music_ignores_non_string_metadata(title, music_author, author):
    # numbers/lists in title/author/cover/avatar must not break the regex,
    # MP3 tags or send_audio; the fallback remains a string.
    sent = _run_music_capturing_audio({
        "music": "https://tikwm.com/song.mp3",
        "music_info": {"title": title, "author": music_author, "cover": 123, "avatar": ["bad"]},
        "author": {"nickname": ["Poster"], "unique_id": 42, "avatar": {"url": "bad"}},
    }, author=author)
    assert sent.get("audio") is not None
    assert sent["title"] == lumen_chat_state._t(999454, "tiktok_music")
    assert sent["performer"] == (author if isinstance(author, str) else "")
    assert sent["thumbnail"] is None


def test_send_tiktok_music_unswaps_tikwm_title_author():
    # TikWM sometimes puts the username in title and the track title in author.
    sent = _run_music_capturing_audio({
        "music": "https://tikwm.com/song.mp3",
        "music_info": {"title": "milka_kicm12", "author": "Миля, ты че творишь"},
        "author": {"nickname": "Milka", "unique_id": "milka_kicm12"},
    })
    assert sent.get("title") == "Миля, ты че творишь"
    assert sent.get("performer") == "milka_kicm12"


def test_send_tiktok_music_keeps_one_word_track_title():
    # A one-word real track title is NOT the author's handle; leave it alone.
    sent = _run_music_capturing_audio({
        "music": "https://tikwm.com/song.mp3",
        "music_info": {"title": "Believer", "author": "Imagine Dragons"},
        "author": {"nickname": "Other", "unique_id": "other_user"},
    })
    assert sent.get("title") == "Believer"
    assert sent.get("performer") == "Imagine Dragons"


def test_send_tiktok_music_truly_unnamed_sound_gets_localized_label():
    # ([tiktok-music][diag]): raw 'original sound - account2525101295' when
    # author 'account2525101295' is the sound author's handle in the title of an UNNAMED sound, not
    # name. Previously, the remainder was treated as the name, and Telegram received
    #     title=performer=handle.
    sent = _run_music_capturing_audio({
        "music": "https://tikwm.com/song.mp3",
        "music_info": {"title": "original sound - account2525101295", "author": "account2525101295"},
        "author": {"nickname": "VideoPoster", "unique_id": "videoposter"},
    })
    assert sent.get("title") == "Оригинальный звук"
    assert sent.get("performer") == "account2525101295"


def test_send_tiktok_music_named_track_keeping_artist_in_title():
    # Named track whose author is mentioned in the title — remains the title, the author's handle
    # is removed only as an add-on, not entirely.
    sent = _run_music_capturing_audio({
        "music": "https://tikwm.com/song.mp3",
        "music_info": {"title": "Night Call - Kavinsky", "author": "Kavinsky"},
        "author": {"nickname": "VideoPoster", "unique_id": "videoposter"},
    })
    assert sent.get("title") == "Night Call"
    assert sent.get("performer") == "Kavinsky"


def test_send_tiktok_music_retries_without_thumbnail_on_failure():
    # Bold cover art makes send_audio fail entirely — retry without it; the track matters more than the image.
    from lumen import tiktok_flow as lumen_tiktok_flow
    incoming = _FakeIncomingMessage(999455)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    attempts = []

    class _FlakyAudioBot:
        async def send_audio(self, **kwargs):
            attempts.append(kwargs)
            if kwargs.get("thumbnail") is not None:
                raise RuntimeError("thumbnail too big")
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"fake-bytes"

    def fake_write_tags(path, title, artist, cover):
        pass

    media_data = {
        "music": "https://tikwm.com/song.mp3",
        "music_info": {"title": "Song", "author": "Auth", "cover": "https://tikwm.com/cover.jpg"},
        "author": {"nickname": "Nick", "unique_id": "@nick"},
    }
    original_download = lumen_tiktok._download_url_bin
    original_write_tags = lumen_tiktok._write_mp3_tags
    original_bot = APP.bot
    lumen_tiktok._download_url_bin = fake_download
    lumen_tiktok._write_mp3_tags = fake_write_tags
    APP.bot = _FlakyAudioBot()
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media_data, incoming, "Nick", {}))
        assert len(attempts) == 2
        assert attempts[0].get("thumbnail") is not None
        assert attempts[1].get("thumbnail") is None
        assert attempts[1].get("title") == "Song"
    finally:
        lumen_tiktok._download_url_bin = original_download
        lumen_tiktok._write_mp3_tags = original_write_tags
        APP.bot = original_bot
        lumen_chat_state.chat_state.pop(999455, None)


def test_send_tiktok_music_unknown_delivery_does_not_retry_without_thumbnail(monkeypatch):
    # The track may have been accepted before the JSON decode failed: retrying without
    # a thumbnail would create a second audio file. A definite None still allows that fallback.
    import json
    from lumen import tiktok_flow as lumen_tiktok_flow
    incoming = _FakeIncomingMessage(999458)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    attempts = []

    class _DecodeFailingAudioBot:
        async def send_audio(self, **kwargs):
            attempts.append(kwargs)
            raise json.JSONDecodeError("Expecting value", "<html>", 0)

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"fake-bytes"

    def fake_write_tags(path, title, artist, cover):
        pass

    media_data = {
        "music": "https://tikwm.com/song.mp3",
        "music_info": {"title": "Song", "author": "Auth", "cover": "https://tikwm.com/cover.jpg"},
        "author": {"nickname": "Nick", "unique_id": "@nick"},
    }
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_write_mp3_tags", fake_write_tags)
    monkeypatch.setattr(APP, "bot", _DecodeFailingAudioBot())
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", lumen_telegram_transport._TelegramProxyCircuitBreaker(
        cooldown_sec=20.0, trip_threshold=5,
    ))
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media_data, incoming, "Nick", {}))
        assert len(attempts) == 1
        assert attempts[0].get("thumbnail") is not None
    finally:
        lumen_chat_state.chat_state.pop(999458, None)


def test_single_video_status_deleted_after_music():
    # The status also stays visible while music downloads; it is removed only afterward, not before.
    from lumen import tiktok_flow as lumen_tiktok_flow

    tikwm_json = {
        "code": 0,
        "data": {
            "play": "https://tikwm.com/sd.mp4", "size": 1000,
            "author": {"nickname": "TestAuthor"},
        },
    }
    incoming = _FakeIncomingMessage(999453)
    incoming.message_id = 1
    fake_bot = _FakeTikTokBot()
    events = []

    tikwm_session = _FakeTikTokSession(tikwm_json)

    async def fake_get_http_session():
        return tikwm_session

    async def fake_resolve(session, url):
        return url

    async def fake_download_url_bin(session, url, headers=None, cap_bytes=None):
        return b"\x00" * 100

    async def fake_probe_dims(path):
        return 0, 0, 0

    async def fake_thumb(path, duration):
        return None

    async def rec_music(*args, **kwargs):
        events.append("music")
        return None

    async def rec_delete(message):
        events.append("delete")
        return True

    original_get_session = lumen_transport._get_http_session
    original_resolve = lumen_tiktok._resolve_tiktok_short
    original_download = lumen_tiktok._download_url_bin
    original_probe = lumen_tiktok._probe_video_dimensions
    original_thumb = lumen_tiktok._generate_video_thumbnail
    original_bot = APP.bot
    original_delete = lumen_rich._delete_message_quietly
    original_music = lumen_tiktok_flow._send_tiktok_music
    lumen_transport._get_http_session = fake_get_http_session
    lumen_tiktok._resolve_tiktok_short = fake_resolve
    lumen_tiktok._download_url_bin = fake_download_url_bin
    lumen_tiktok._probe_video_dimensions = fake_probe_dims
    lumen_tiktok._generate_video_thumbnail = fake_thumb
    APP.bot = fake_bot
    lumen_rich._delete_message_quietly = rec_delete
    lumen_tiktok_flow._send_tiktok_music = rec_music
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://www.tiktok.com/@test/video/123"))
        assert events == ["music", "delete"]
        assert len(fake_bot.sent_videos) == 1
        # Exactly one TikWM request on the first mirror: extra requests are now visible.
        assert len(tikwm_session.requests) == 1
        assert tikwm_session.requests[0].startswith("https://www.tikwm.com/api/?url=")
    finally:
        lumen_transport._get_http_session = original_get_session
        lumen_tiktok._resolve_tiktok_short = original_resolve
        lumen_tiktok._download_url_bin = original_download
        lumen_tiktok._probe_video_dimensions = original_probe
        lumen_tiktok._generate_video_thumbnail = original_thumb
        APP.bot = original_bot
        lumen_rich._delete_message_quietly = original_delete
        lumen_tiktok_flow._send_tiktok_music = original_music


def test_single_video_send_goes_through_tg_call(monkeypatch):
    # Sends go through _tg_call (breaker/timeout/RetryAfter), not directly:
    # when Telegram is unavailable, direct send_video is not called at all.
    from lumen import tiktok_flow as lumen_tiktok_flow
    direct_calls = []

    class _DirectBot:
        async def send_video(self, **kwargs):
            direct_calls.append(kwargs)
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"\x00" * 100

    async def fake_probe_dims(path):
        return 0, 0, 0

    async def fake_thumb(path, duration):
        return None

    async def fake_tg_call(method, *args, **kwargs):
        return None

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_probe_video_dimensions", fake_probe_dims)
    monkeypatch.setattr(lumen_tiktok, "_generate_video_thumbnail", fake_thumb)
    monkeypatch.setattr(lumen_transport, "_tg_call", fake_tg_call)
    monkeypatch.setattr(APP, "bot", _DirectBot())
    incoming = _FakeIncomingMessage(999456)
    incoming.message_id = 1
    media_data = {"play": "https://tikwm.com/v.mp4", "size": 100, "author": {"nickname": "Nick"}}
    try:
        with pytest.raises(RuntimeError):
            asyncio.run(lumen_tiktok_flow._send_tiktok_single_video(
                None, media_data, incoming, None, "Nick", {}))
        assert direct_calls == []
    finally:
        lumen_chat_state.chat_state.pop(999456, None)


def test_single_video_send_does_not_retry_transient_failure(monkeypatch):
    # Retrying after a failure would create a duplicate: one attempt, error propagated.
    from lumen import tiktok_flow as lumen_tiktok_flow
    attempts = []

    class _FlakyBot:
        async def send_video(self, **kwargs):
            attempts.append(kwargs)
            if len(attempts) == 1:
                raise RuntimeError("connection reset by peer")
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"\x00" * 100

    async def fake_probe_dims(path):
        return 0, 0, 0

    async def fake_thumb(path, duration):
        return None

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_probe_video_dimensions", fake_probe_dims)
    monkeypatch.setattr(lumen_tiktok, "_generate_video_thumbnail", fake_thumb)
    monkeypatch.setattr(APP, "bot", _FlakyBot())
    incoming = _FakeIncomingMessage(999457)
    incoming.message_id = 1
    media_data = {"play": "https://tikwm.com/v.mp4", "size": 100, "author": {"nickname": "Nick"}}
    try:
        with pytest.raises(RuntimeError):
            asyncio.run(lumen_tiktok_flow._send_tiktok_single_video(
                None, media_data, incoming, None, "Nick", {}))
        assert len(attempts) == 1
    finally:
        lumen_chat_state.chat_state.pop(999457, None)


def test_handle_tiktok_unknown_video_delivery_surfaces_the_unconfirmed_outcome(monkeypatch):
    # R6/N2 end to end: an unknown video send must not try the next quality, must not send
    # the audio, and the person sees the dedicated "delivery not confirmed" text.
    import json

    attempts = []
    music_calls = []

    class _DecodeFailingVideoBot:
        async def send_video(self, **kwargs):
            attempts.append(kwargs)
            raise json.JSONDecodeError("Expecting value", "<html>", 0)

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"\x00" * 100

    async def fake_probe_dims(path):
        return 0, 0, 0

    async def fake_thumb(path, duration):
        return None

    async def fake_music(*args, **kwargs):
        music_calls.append(1)

    tikwm_json = {
        "code": 0,
        "data": {
            "hdplay": "https://tikwm.com/hd.mp4", "hd_size": 5000,
            "play": "https://tikwm.com/sd.mp4", "size": 1000,
            "author": {"nickname": "Nick"},
        },
    }
    session = _FakeTikTokSession(tikwm_json)

    async def fake_get_http_session():
        return session

    monkeypatch.setattr(lumen_transport, "_get_http_session", fake_get_http_session)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_probe_video_dimensions", fake_probe_dims)
    monkeypatch.setattr(lumen_tiktok, "_generate_video_thumbnail", fake_thumb)
    monkeypatch.setattr(APP, "bot", _DecodeFailingVideoBot())
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", lumen_telegram_transport._TelegramProxyCircuitBreaker(
        cooldown_sec=20.0, trip_threshold=5,
    ))
    monkeypatch.setattr(lumen_tiktok_flow, "_send_tiktok_music", fake_music)
    incoming = _FakeIncomingMessage(999459)
    incoming.message_id = 1
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://www.tiktok.com/@test/video/123"))
        shown = [text for msg in incoming.sent for text, _ in msg.edits]
        assert len(attempts) == 1
        # N2: the video send carries the per-request HTTP budget, not only the outer call timeout.
        assert attempts[0].get("request_timeout"), attempts[0].keys()
        assert music_calls == []
        assert shown[-1] == lumen_chat_state._t(999459, "tiktok_delivery_unconfirmed")
    finally:
        lumen_chat_state.chat_state.pop(999459, None)


# S9: DNS in streaming, manual redirects, caps, N/A, WebM

def _fake_public_dns(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]


def test_download_url_bin_resolves_dns_off_loop(monkeypatch):
    # A7-2: blocking getaddrinfo previously stalled the loop for the duration of resolution.
    seen = {}

    def _recording_dns(host, port, *args, **kwargs):
        seen["thread"] = threading.current_thread()
        return _fake_public_dns(host, port)

    monkeypatch.setattr(socket, "getaddrinfo", _recording_dns)
    result = asyncio.run(lumen_tiktok._download_url_bin(
        _FakeDownloadSession(_FakeDownloadResponse([b"ok"])), "https://example.com/f.mp4"))
    assert result == b"ok"
    assert seen["thread"] is not threading.main_thread()


def test_resolve_tiktok_short_logs_exception_type_without_url(caplog, monkeypatch):
    import logging

    marker = "PRIVATE-RESOLVER-URL"
    monkeypatch.setattr(lumen_tiktok, "_host_resolves_to_public", lambda host: True)

    class FailingSession:
        def head(self, *args, **kwargs):
            raise RuntimeError(f"HEAD failed for https://example.com/{marker}")

        def get(self, *args, **kwargs):
            raise RuntimeError(f"GET failed for https://example.com/{marker}")

    with caplog.at_level(logging.WARNING, logger="bot"):
        result = asyncio.run(lumen_tiktok._resolve_tiktok_short(FailingSession(), "https://example.com/short"))
    assert result == "https://example.com/short"
    assert marker not in caplog.text
    assert "RuntimeError" in caplog.text


def test_resolve_tiktok_short_disables_auto_redirect(monkeypatch):
    # A7-3: allow_redirects=True went to the next hop before checking the host.
    monkeypatch.setattr(socket, "getaddrinfo", _fake_public_dns)
    canonical = "https://www.tiktok.com/@u/video/123"
    session = _FakeChainResolveSession({
        "https://vt.tiktok.com/x/": (
            _FakeChainResolveResponse(301, headers={"Location": canonical}),
            _FakeChainResolveResponse(200, url="https://vt.tiktok.com/x/"),
        ),
        canonical: (
            _FakeChainResolveResponse(200, url=canonical),
            _FakeChainResolveResponse(200, url=canonical),
        ),
    })
    result = asyncio.run(lumen_tiktok._resolve_tiktok_short(session, "https://vt.tiktok.com/x/"))
    assert result == canonical
    assert session.calls
    assert all(call[2].get("allow_redirects") is False for call in session.calls)


def test_resolve_tiktok_short_refuses_non_public_hop(monkeypatch):
    # Offline determinism: real DNS is unacceptable in the suite.
    monkeypatch.setattr(socket, "getaddrinfo", _fake_public_dns)
    # A7-3: an internal address in Location stops the chain before any request to it.
    session = _FakeChainResolveSession({
        "https://vt.tiktok.com/x/": (
            _FakeChainResolveResponse(301, headers={"Location": "http://169.254.169.254/evil"}),
            _FakeChainResolveResponse(404, url="https://vt.tiktok.com/x/"),
        ),
    })
    result = asyncio.run(lumen_tiktok._resolve_tiktok_short(session, "https://vt.tiktok.com/x/"))
    assert "169.254" not in result
    assert all("169.254" not in url for _, url, _ in session.calls)


def _resolve_entry(ip):
    return {"hostname": "x.example", "host": ip, "port": 443,
            "family": socket.AF_INET, "proto": 0, "flags": 0}


class _ScriptedInnerResolver:
    """Replace DefaultResolver with a prepared set of results per call."""
    def __init__(self, script):
        self._script = list(script)
        self.calls = 0

    async def resolve(self, host, port=0, family=socket.AF_INET):
        self.calls += 1
        return self._script[min(self.calls - 1, len(self._script) - 1)]

    async def close(self):
        pass


def test_public_only_resolver_refilters_every_resolve():
    # DNS rebinding: the first resolution is public, the second is private — the second must
    # crash rather than hand the connection to the internal network.
    inner = _ScriptedInnerResolver([
        [_resolve_entry("93.184.216.34")],
        [_resolve_entry("169.254.169.254")],
    ])
    resolver = lumen_tiktok._PublicOnlyResolver()
    resolver._inner = inner
    try:
        first = asyncio.run(resolver.resolve("x.example", 443))
        assert [entry["host"] for entry in first] == ["93.184.216.34"]
        with pytest.raises(socket.gaierror):
            asyncio.run(resolver.resolve("x.example", 443))
    finally:
        asyncio.run(resolver.close())


def test_public_only_resolver_drops_private_but_keeps_public():
    # Mixed results mean public only; an entirely private result means refusal.
    inner = _ScriptedInnerResolver([
        [_resolve_entry("93.184.216.34"), _resolve_entry("10.0.0.5"), _resolve_entry("127.0.0.1")],
    ])
    resolver = lumen_tiktok._PublicOnlyResolver()
    resolver._inner = inner
    try:
        assert [entry["host"] for entry in asyncio.run(resolver.resolve("x.example", 443))] == ["93.184.216.34"]
    finally:
        asyncio.run(resolver.close())
    inner_all_private = _ScriptedInnerResolver([[_resolve_entry("192.168.1.1")]])
    resolver2 = lumen_tiktok._PublicOnlyResolver()
    resolver2._inner = inner_all_private
    try:
        with pytest.raises(socket.gaierror):
            asyncio.run(resolver2.resolve("x.example", 443))
    finally:
        asyncio.run(resolver2.close())


def test_resolve_tiktok_short_refuses_non_public_start_url():
    # The user's starting URL: if it is an internal address, make no requests.
    session = _FakeChainResolveSession({
        "http://127.0.0.1/evil": (
            _FakeChainResolveResponse(404, url="http://127.0.0.1/evil"),
            _FakeChainResolveResponse(404, url="http://127.0.0.1/evil"),
        ),
    })
    assert asyncio.run(lumen_tiktok._resolve_tiktok_short(session, "http://127.0.0.1/evil")) == "http://127.0.0.1/evil"
    assert session.calls == []


def test_http_session_connector_uses_public_only_resolver():
    # The shared-session connector filters every resolution: protection covers all
    # external requests (TikTok, Pollinations, TTS, OpenRouter/Groq).
    from lumen import transport_calls as lumen_transport_calls

    async def _check():
        session = await lumen_transport_calls._get_http_session()
        try:
            return isinstance(session.connector._resolver, lumen_tiktok._PublicOnlyResolver)
        finally:
            await session.close()

    orig = APP.http_session
    APP.http_session = None
    try:
        assert asyncio.run(_check()) is True
    finally:
        APP.http_session = orig


def test_fetch_tikwm_media_data_skips_huge_content_length():
    # A7-4: the JSON body used to be read without a cap — claimed gigabytes
    # skip until downloading.
    from tests.bot_test_helpers import _FakeTikwmApiResponse, _FakeTikwmApiSession
    resp = _FakeTikwmApiResponse(status=200, json_body={"code": 0, "data": {}})
    resp.headers = {"Content-Length": str(10 ** 12)}
    result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(
        _FakeTikwmApiSession([resp]), "https://www.tiktok.com/@u/video/1", {}))
    assert result is None


def test_fetch_tikwm_media_data_json_capped_below_video_limit():
    # JSON is capped at its own megabyte, not the general 75 MB video limit.
    from lumen import tiktok as lumen_tiktok
    from tests.bot_test_helpers import _FakeTikwmApiResponse, _FakeTikwmApiSession
    assert lumen_tiktok.TIKWM_JSON_MAX_BYTES <= 2 * 1024 * 1024
    big = b'{"code": 0, "data": {}, "pad": "' + b"x" * (lumen_tiktok.TIKWM_JSON_MAX_BYTES + 100) + b'"}'
    resp = _FakeTikwmApiResponse(status=200, body_bytes=big)
    result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(
        _FakeTikwmApiSession([resp]), "https://www.tiktok.com/@u/video/1", {}))
    assert result is None


def test_fetch_tikwm_media_data_error_branch_reads_capped():
    # The error branch also reads with a cap, not a bare read().
    from tests.bot_test_helpers import _FakeDownloadContent, _FakeTikwmApiSession
    calls = []

    class _NoUncappedReadResponse:
        status = 500
        headers = {"Content-Length": str(10 ** 12)}

        def __init__(self):
            self.content = _FakeDownloadContent([b"e" * 100])

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def read(self):
            calls.append("read")
            return b"e" * 100

    result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(
        _FakeTikwmApiSession([_NoUncappedReadResponse()]), "https://www.tiktok.com/@u/video/1", {}))
    assert result is None
    assert calls == []


def test_fetch_tikwm_media_data_does_not_log_error_body(caplog):
    import logging
    from tests.bot_test_helpers import _FakeTikwmApiResponse, _FakeTikwmApiSession

    marker = "PRIVATE-ERROR-BODY"
    response = _FakeTikwmApiResponse(status=500, body_bytes=marker.encode())
    with caplog.at_level(logging.WARNING, logger="bot"):
        result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(
            _FakeTikwmApiSession([response]), "https://www.tiktok.com/@u/video/1", {}))
    assert result is None
    assert marker not in caplog.text


def test_tikwm_proxy_fallback_tries_next_candidate_on_exception(monkeypatch):
    # Excluding the first candidate does not cancel the others.
    from lumen import tiktok_flow as lumen_tiktok_flow
    calls = []

    async def flaky_fetch(session, resolved_url, headers, proxy_base_url=""):
        calls.append(proxy_base_url)
        if len(calls) == 1:
            raise RuntimeError("proxy down")
        return {"play": "https://tikwm.com/v.mp4"}

    async def always_boom(session, resolved_url, headers, proxy_base_url=""):
        raise RuntimeError("all down")

    monkeypatch.setattr(bot, "_tikwm_proxy_candidates", lambda: ["http://p1", "http://p2"])
    monkeypatch.setattr(lumen_tiktok, "_fetch_tikwm_media_data", flaky_fetch)
    result = asyncio.run(lumen_tiktok_flow._fetch_tikwm_media_data_with_proxy_fallback(
        None, "https://www.tiktok.com/@u/video/1", {}))
    assert result == {"play": "https://tikwm.com/v.mp4"}
    assert calls == ["http://p1", "http://p2"]
    monkeypatch.setattr(lumen_tiktok, "_fetch_tikwm_media_data", always_boom)
    assert asyncio.run(lumen_tiktok_flow._fetch_tikwm_media_data_with_proxy_fallback(
        None, "https://www.tiktok.com/@u/video/1", {})) is None


def test_download_rejects_non_http_scheme_without_logging_its_value(caplog):
    import logging

    marker = "PRIVATE-ACCOUNT-TOKEN"
    with caplog.at_level(logging.WARNING, logger="bot"):
        result = asyncio.run(lumen_tiktok._download_url_bin(None, f"{marker}:/media"))
    assert result == b"" and result.reason == "transient"
    assert marker.lower() not in caplog.text.lower()
    assert "scheme=<non-http-scheme>" in caplog.text


def test_tikwm_error_code_logs_only_numeric_values(caplog):
    import logging
    from tests.bot_test_helpers import _FakeTikwmApiResponse, _FakeTikwmApiSession

    marker = "https://user:password@example.com/@account?token=SECRET"
    response = _FakeTikwmApiResponse(status=200, json_body={"code": marker, "data": {}})
    with caplog.at_level(logging.WARNING, logger="bot"):
        result = asyncio.run(lumen_tiktok._fetch_tikwm_media_data(
            _FakeTikwmApiSession([response]), "https://www.tiktok.com/@u/video/1", {},
        ))
    assert result is None
    assert marker not in caplog.text
    assert "password" not in caplog.text
    assert "SECRET" not in caplog.text
    assert "returned code <str>" in caplog.text


def test_dsp_metadata_logs_only_decimal_ids(caplog, monkeypatch):
    import logging

    marker = "https://user:password@example.com/@account?token=SECRET"

    async def fake_song_id(session, video_id, unique_id):
        return "123", "ok"

    async def fake_track(session, song_id):
        return {"title": "Title", "artist": "Artist", "cover": ""}, False

    monkeypatch.setattr(lumen_tiktok, "_tiktok_dsp_song_id", fake_song_id)
    monkeypatch.setattr(lumen_tiktok, "_itunes_track", fake_track)
    media_data = {
        "id": "456",
        "author": {"unique_id": "account"},
        "music_info": {"id": marker},
    }
    with caplog.at_level(logging.INFO, logger="bot"):
        track = asyncio.run(lumen_tiktok._fetch_dsp_track_metadata(None, media_data))
    assert track == {"title": "Title", "artist": "Artist", "cover": ""}
    assert marker not in caplog.text
    assert "password" not in caplog.text
    assert "SECRET" not in caplog.text
    assert "sound_id=<invalid> song_id=123" in caplog.text


def test_tikwm_proxy_failure_logs_safe_candidate_and_exception_type(caplog, monkeypatch):
    import logging
    from lumen import tiktok_flow as lumen_tiktok_flow

    marker = "PRIVATE-PROXY-URL"
    candidate = f"https://user:{marker}@example.com/path?token=SECRET"

    async def failing_fetch(session, resolved_url, headers, proxy_base_url=""):
        raise RuntimeError(f"failed for {marker}")

    monkeypatch.setattr(bot, "_tikwm_proxy_candidates", lambda: [candidate])
    monkeypatch.setattr(lumen_tiktok, "_fetch_tikwm_media_data", failing_fetch)
    with caplog.at_level(logging.WARNING, logger="bot"):
        result = asyncio.run(lumen_tiktok_flow._fetch_tikwm_media_data_with_proxy_fallback(
            None, "https://www.tiktok.com/@u/video/1", {},
        ))
    assert result is None
    assert marker not in caplog.text
    assert "password" not in caplog.text
    assert "SECRET" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_dsp_and_itunes_failures_log_exception_type_without_url(caplog, monkeypatch):
    import logging

    marker = "PRIVATE-DSP-URL"

    class FailingSession:
        def get(self, *args, **kwargs):
            raise RuntimeError(f"failed for https://example.com/{marker}?token=SECRET")

    monkeypatch.setattr(lumen_tiktok, "_DSP_DISABLED_UNTIL", 0.0)
    with caplog.at_level(logging.INFO, logger="bot"):
        song_id = asyncio.run(lumen_tiktok._tiktok_dsp_song_id(FailingSession(), "123", "private-account"))
        track = asyncio.run(lumen_tiktok._itunes_track(FailingSession(), "123"))
    assert song_id[0] is None
    assert track == (None, True)
    assert marker not in caplog.text
    assert "private-account" not in caplog.text
    assert "SECRET" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_probe_video_dimensions_survives_na_width(monkeypatch):
    # A7-6: width=N/A previously crashed float() and, with it, a valid duration.
    class _FakeFFprobe:
        returncode = 0

        def __init__(self, out):
            self._out = out

        async def communicate(self):
            return (self._out, b"")

        async def wait(self):
            return 0

        def kill(self):
            pass

    async def _fake_exec(*args, **kwargs):
        return _FakeFFprobe(b"width=N/A\nheight=720\nduration=10.5\n")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    assert asyncio.run(lumen_tiktok._probe_video_dimensions("/tmp/x.mp4")) == (10, 0, 720)


def test_probe_thumbnail_from_bytes_writes_off_loop(monkeypatch):
    # A7-7: file writing previously ran in the loop.
    seen = {}
    real_to_thread = asyncio.to_thread

    def _wrap(func):
        @functools.wraps(func)
        def _inner(*args, **kwargs):
            seen.setdefault("threads", []).append(threading.current_thread())
            return func(*args, **kwargs)
        return _inner

    async def _recorder(func, /, *args, **kwargs):
        return await real_to_thread(_wrap(func), *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", _recorder)
    assert asyncio.run(lumen_tiktok._probe_and_thumbnail_from_bytes(b"\x00" * 16)) == (0, 0, 0, None)
    assert seen["threads"] and all(t is not threading.main_thread() for t in seen["threads"])


def test_write_and_tag_mp3_sync_roundtrip(tmp_path):
    # F-160: checking only exists/size missed ID3 loss. A minimally valid frame
    # requires MPEG-1 Layer III: without it mutagen does not synchronize and tags
    # silently disappear.
    from lumen.tiktok_flow import _write_and_tag_mp3_sync
    from mutagen.id3 import ID3
    import os
    frame = bytes([0xff, 0xfb, 0x90, 0x64]) + bytes((i % 251) + 1 for i in range(413))
    cover = bytes([0x89]) + b"PNG" + bytes([13, 10, 26, 10]) + b"cover"
    path = str(tmp_path / "m.mp3")
    _write_and_tag_mp3_sync(path, frame * 4, "Заголовок", "Артист", cover)
    tags = ID3(path)
    assert tags["TIT2"].text == ["Заголовок"]
    assert tags["TPE1"].text == ["Артист"]
    assert tags.getall("APIC")[0].mime == "image/png"
    bad = str(tmp_path / "bad.mp3")
    _write_and_tag_mp3_sync(bad, b"not a real mp3", "t", "a", None)
    assert os.path.exists(bad) and os.path.getsize(bad) > 0


def test_tiktok_video_candidates_protocol_relative_url():
    # A7-8: "//host/path" previously merged into a malformed tikwm URL.
    candidates = lumen_tiktok._tiktok_video_candidates({"play": "//cdn.tikwm.com/v.mp4", "size": 1})
    assert candidates[0]["url"] == "https://cdn.tikwm.com/v.mp4"


def test_tiktok_video_candidates_rejects_userinfo_and_non_string():
    # Concatenation caused userinfo confusion: "@evil.com/x" traveled as the host.
    import urllib.parse
    candidates = lumen_tiktok._tiktok_video_candidates({"play": "@evil.com/x", "size": 1})
    assert candidates[0]["url"] == "https://www.tikwm.com/@evil.com/x"
    assert urllib.parse.urlsplit(candidates[0]["url"]).hostname == "www.tikwm.com"
    assert lumen_tiktok._tiktok_video_candidates({"play": "javascript:alert(1)", "size": 1}) == []
    assert lumen_tiktok._tiktok_video_candidates({"play": 12345, "size": 1}) == []
    assert lumen_tiktok._tiktok_video_candidates({"play": {"u": 1}, "size": 1}) == []
    # Unparseable host — skip the quality variant rather than crash the post.
    assert lumen_tiktok._tiktok_video_candidates({"play": "//a]b.com/v.mp4", "size": 1}) == []


def test_download_url_bin_honors_caller_cap():
    # Cut video by the send limit (50 MB), not the general 75 MB.
    mapping = {"http://8.8.8.8/v.mp4": _FakeDownloadResponse([b"123456789012345"])}
    session = _RedirectDownloadSession(mapping)
    result = asyncio.run(lumen_tiktok._download_url_bin(
        session, "http://8.8.8.8/v.mp4", cap_bytes=10))
    assert result == b"" and result.reason == "too_big"


def test_download_url_bin_rejects_non_string_url():
    # TikWM returns third-party JSON: a number or object instead of a URL previously crashed urlsplit.
    for bad in (123, "https://p16]x.com/v.mp4"):
        result = asyncio.run(lumen_tiktok._download_url_bin(None, bad))
        assert result == b"" and result.reason == "transient"


def test_slideshow_skips_invalid_photos_and_keeps_detected_extensions(monkeypatch):
    # HTML/GIF/garbage from TikWM must not reach sendPhoto and crash
    # valid neighboring slides; the filename must match the signature.
    jpeg = _photo_payload()
    png = _photo_payload(b"\x89PNG\r\n\x1a\n")
    webp = _photo_payload(b"RIFF\x00\x00\x00\x00WEBP")
    payloads = {
        0: b"k" * 64,
        1: b"<html><body>download error</body></html>",
        2: b"GIF89a" + b"k" * 64,
        3: b'{"error":"image unavailable"}',
        4: jpeg,
        5: png,
        6: webp,
        7: b"RIFF\x00\x00\x00\x00ANIM" + b"k" * 64,
    }
    groups = []
    group_kwargs = []

    class _PhotoBot:
        async def send_media_group(self, **kwargs):
            group_kwargs.append(kwargs)
            groups.extend(kwargs["media"])
            return [SimpleNamespace() for _ in kwargs["media"]]

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return payloads[int(url.rsplit("/", 1)[-1].split(".")[0])]

    async def fake_reply(*args, **kwargs):
        return SimpleNamespace()

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_safe_reply", fake_reply)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _PhotoBot())
    incoming = _FakeIncomingMessage(999990)
    incoming.message_id = 12
    incoming.is_topic_message = True
    incoming.message_thread_id = 777
    incoming.business_connection_id = "bc-1"
    media_data = {"images": [f"http://x/{i}.jpg" for i in range(len(payloads))]}
    try:
        assert asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        )) is True
        assert group_kwargs and group_kwargs[0]["message_thread_id"] == 777
        assert group_kwargs[0]["business_connection_id"] == "bc-1"
        assert [item.media.filename for item in groups] == [
            "photo_4.jpg", "photo_5.png", "photo_6.webp",
        ]
        assert [item.media.data for item in groups] == [jpeg, png, webp]
        assert all(isinstance(item, InputMediaPhoto) for item in groups)
    finally:
        lumen_chat_state.chat_state.pop(999990, None)


def test_slideshow_stops_at_post_budget(monkeypatch):
    # A shared RAM cap per post — remaining slides are skipped.
    calls = {}

    async def fake_download(session, url, headers=None, cap_bytes=None):
        # An honest fake: like the real _download_url_bin, it returns nothing above the cap.
        payload = _photo_payload()
        if cap_bytes is not None and cap_bytes < len(payload):
            return None
        return payload

    class _FakeTgBot:
        async def send_photo(self, **kwargs):
            calls["photo"] = calls.get("photo", 0) + 1
            calls["photo_kwargs"] = kwargs
            return SimpleNamespace()

        async def send_video(self, **kwargs):
            calls["video"] = calls.get("video", 0) + 1
            calls["video_kwargs"] = kwargs
            return SimpleNamespace()

        async def send_media_group(self, **kwargs):
            calls["group"] = calls.get("group", 0) + 1
            calls["group_kwargs"] = kwargs
            return SimpleNamespace()

    async def fake_edit(*args, **kwargs):
        return True

    _set_slideshow_budget(monkeypatch, 1500)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _FakeTgBot())
    incoming = _FakeIncomingMessage(999985)
    incoming.message_id = 7
    incoming.is_topic_message = True
    incoming.message_thread_id = 777
    incoming.business_connection_id = "bc-1"
    media_data = {"images": ["http://x/1.jpg", "http://x/2.jpg", "http://x/3.jpg"]}
    try:
        result = asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        ))
        assert result is True
        assert calls.get("photo") == 1
        assert calls["photo_kwargs"]["message_thread_id"] == 777
        assert calls["photo_kwargs"]["business_connection_id"] == "bc-1"
        assert "group" not in calls
    finally:
        lumen_chat_state.chat_state.pop(999985, None)


class _SlideshowCapBot:
    async def send_photo(self, **kwargs):
        return SimpleNamespace()

    async def send_video(self, **kwargs):
        return SimpleNamespace()

    async def send_media_group(self, **kwargs):
        return SimpleNamespace()


def test_slideshow_slide_download_reserves_post_budget(monkeypatch):
    # The slide cap is the remainder of the total budget before downloading, not after.
    from lumen import tiktok as lumen_tiktok
    seen_caps = {}

    async def fake_download(session, url, headers=None, cap_bytes=None):
        seen_caps[url] = cap_bytes
        return _photo_payload()

    async def fake_edit(*args, **kwargs):
        return True

    _set_slideshow_budget(monkeypatch, 1500)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _SlideshowCapBot())
    incoming = _FakeIncomingMessage(999984)
    incoming.message_id = 7
    media_data = {"images": ["http://x/1.jpg", "http://x/2.jpg", "http://x/3.jpg"]}
    try:
        asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        ))
        assert seen_caps
        assert all(cap is not None and cap <= 1500 for cap in seen_caps.values())
        assert all(cap <= lumen_tiktok.TIKTOK_DOWNLOAD_MAX_BYTES for cap in seen_caps.values())
    finally:
        lumen_chat_state.chat_state.pop(999984, None)


def test_slideshow_waits_for_post_budget_instead_of_dropping_slides(monkeypatch):
    # 08-26.10.2026: a 75 MB reserve per slide with 200 MB per post could consume the whole budget
    # the first three slides; the rest were silently skipped.
    sent_media = []

    async def fake_download(session, url, headers=None, cap_bytes=None):
        # The delay is needed so slides actually proceed in parallel: without it, the first
        # the reserve returns before the second starts, so the old bug is not visible.
        await asyncio.sleep(0.01)
        # An honest fake: above the cap it returns nothing, like the real _download_url_bin.
        payload = _photo_payload()
        if cap_bytes is not None and cap_bytes < len(payload):
            return None
        return payload

    class _FakeTgBot:
        async def send_photo(self, **kwargs):
            sent_media.append(kwargs["photo"])
            return SimpleNamespace()

        async def send_video(self, **kwargs):
            sent_media.append(kwargs["video"])
            return SimpleNamespace()

        async def send_media_group(self, **kwargs):
            sent_media.extend(kwargs["media"])
            return SimpleNamespace()

    async def fake_edit(*args, **kwargs):
        return True

    _set_slideshow_budget(monkeypatch, 10 * 1024)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _FakeTgBot())
    incoming = _FakeIncomingMessage(999986)
    incoming.message_id = 7
    media_data = {"images": [f"http://x/{i}.jpg" for i in range(5)]}
    try:
        result = asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        ))
        assert result is True
        assert len(sent_media) == 5
    finally:
        lumen_chat_state.chat_state.pop(999986, None)


def test_group_tiktok_link_passive_only_when_mention_required(monkeypatch):
    # Group TikTok without addressing the bot is downloaded by default;
    # TIKTOK_GROUP_REQUIRE_MENTION=1 leaves only the background entry.
    import lumen.message_core as core
    msg = SimpleNamespace()
    text = "смотри https://www.tiktok.com/@user/video/123"
    monkeypatch.setattr(bot, "TIKTOK_GROUP_REQUIRE_MENTION", False)
    assert core._should_only_record_passively(msg, text, is_private=False, is_guest=False, mentioned=False) is False
    assert core._should_only_record_passively(msg, "просто текст", is_private=False, is_guest=False, mentioned=False) is True
    monkeypatch.setattr(bot, "TIKTOK_GROUP_REQUIRE_MENTION", True)
    assert core._should_only_record_passively(msg, text, is_private=False, is_guest=False, mentioned=False) is True
    # Private chat and mention do not affect the flag.
    assert core._should_only_record_passively(msg, text, is_private=True, is_guest=False, mentioned=False) is False
    assert core._should_only_record_passively(msg, text, is_private=False, is_guest=False, mentioned=True) is False


def test_dsp_cooldown_does_not_cache_negative_result():
    # One TikTok anti-bot cached None forever,
    # and the post’s track until restart was taken from TikWM fields.
    class _NoCallSession:
        def get(self, *args, **kwargs):
            raise AssertionError("DSP page must not be requested during cooldown")

    original_cache = dict(lumen_tiktok._DSP_TRACK_CACHE)
    original_disabled = lumen_tiktok._DSP_DISABLED_UNTIL
    lumen_tiktok._DSP_TRACK_CACHE.clear()
    lumen_tiktok._DSP_DISABLED_UNTIL = time.monotonic() + 300
    try:
        media_data = {"id": "1", "author": {"unique_id": "user"}, "music_info": {"id": "sound-1"}}
        assert asyncio.run(lumen_tiktok._fetch_dsp_track_metadata(_NoCallSession(), media_data)) is None
        assert "sound-1" not in lumen_tiktok._DSP_TRACK_CACHE
    finally:
        lumen_tiktok._DSP_TRACK_CACHE.clear()
        lumen_tiktok._DSP_TRACK_CACHE.update(original_cache)
        lumen_tiktok._DSP_DISABLED_UNTIL = original_disabled


def test_single_video_slide_keeps_duration_and_thumbnail(monkeypatch):
    # A lone video slide was sent without duration/size/
    # thumbnail, that is, a raw file at 0:00.
    sent = {}

    class _VideoBot:
        async def send_video(self, **kwargs):
            sent.update(kwargs)
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        if url.endswith("2.jpg"):
            return None
        return b"----ftyp" + b"0" * 100

    async def fake_probe(data):
        return 12, 1080, 1920, b"thumb"

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_probe_and_thumbnail_from_bytes", fake_probe)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _VideoBot())
    incoming = _FakeIncomingMessage(999986)
    incoming.message_id = 8
    media_data = {"images": ["http://x/1.jpg", "http://x/2.jpg"]}
    try:
        result = asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        ))
        assert result is True
        assert sent.get("duration") == 12
        assert sent.get("width") == 1080 and sent.get("height") == 1920
        assert sent.get("thumbnail") is not None
    finally:
        lumen_chat_state.chat_state.pop(999986, None)


def test_photo_post_without_downloaded_slides_fails_honestly(monkeypatch):
    # For a photo post, play is the audio track, and an empty
    # the slides branch downloaded it as mp4 instead of returning an honest refusal.
    async def fake_download(session, url, headers=None, cap_bytes=None):
        return None

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    incoming = _FakeIncomingMessage(999987)
    incoming.message_id = 9
    media_data = {"images": ["http://x/1.jpg"]}
    try:
        with pytest.raises(lumen_tiktok.TikTokUserFacingError):
            asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
                None, media_data, incoming, None, "author", {},
            ))
    finally:
        lumen_chat_state.chat_state.pop(999987, None)


def test_slideshow_reports_slides_dropped_by_telegram_cap(monkeypatch):
    # Check of the 16.11.2026 fixes: a slide above Telegram's limit was silently dropped,
    # and the "N of M" line did not appear.
    from lumen import tiktok_flow as lumen_tiktok_flow

    class _GroupBot:
        def __init__(self):
            self.groups = []

        async def send_media_group(self, **kwargs):
            self.groups.append(kwargs["media"])
            return SimpleNamespace()

    telegram_bot = _GroupBot()
    replies = []

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return _photo_payload(size=2000 if url.endswith("2.jpg") else 500)

    async def fake_reply(message, text, **kwargs):
        replies.append(text)
        return SimpleNamespace()

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_tiktok_flow, "_TG_PHOTO_MAX_BYTES", 1000)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_safe_reply", fake_reply)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", telegram_bot)
    incoming = _FakeIncomingMessage(999988)
    incoming.message_id = 10
    media_data = {"images": ["http://x/1.jpg", "http://x/2.jpg", "http://x/3.jpg"]}
    try:
        result = asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        ))
        assert result is True
        assert len(telegram_bot.groups) == 1 and len(telegram_bot.groups[0]) == 2
        # The exact counter, not just any digit 2 in the text.
        assert replies and replies[0] == lumen_chat_state._t(
            999988, "tiktok_dl_slideshow", shown=2, total=3)
    finally:
        lumen_chat_state.chat_state.pop(999988, None)


def test_slideshow_of_video_files_falls_back_to_single_video(monkeypatch):
    # Check of the 16.11.2026 changes: a post whose "slides" are actually mp4 files must not
    # receive a refusal — the regular video branch honestly returns it.
    async def fake_download(session, url, headers=None, cap_bytes=None):
        return None

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    incoming = _FakeIncomingMessage(999989)
    incoming.message_id = 11
    media_data = {"images": ["http://x/1.mp4", "http://x/2.mp4"], "play": "http://x/p.mp4"}
    try:
        result = asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        ))
        assert result is False
    finally:
        lumen_chat_state.chat_state.pop(999989, None)


def test_itunes_transient_failure_is_not_cached(monkeypatch):
    # Check of the 16.11.2026 changes: one iTunes timeout cached None forever.
    from lumen import tiktok as lumen_tiktok
    original_cache = dict(lumen_tiktok._DSP_TRACK_CACHE)
    lumen_tiktok._DSP_TRACK_CACHE.clear()

    async def fake_song_id(session, video_id, unique_id):
        return "555", "ok"

    async def fake_itunes(session, song_id):
        return None, True

    monkeypatch.setattr(lumen_tiktok, "_tiktok_dsp_song_id", fake_song_id)
    monkeypatch.setattr(lumen_tiktok, "_itunes_track", fake_itunes)
    try:
        media_data = {"id": "1", "author": {"unique_id": "u"}, "music_info": {"id": "s1"}}
        assert asyncio.run(lumen_tiktok._fetch_dsp_track_metadata(None, media_data)) is None
        assert "s1" not in lumen_tiktok._DSP_TRACK_CACHE
    finally:
        lumen_tiktok._DSP_TRACK_CACHE.clear()
        lumen_tiktok._DSP_TRACK_CACHE.update(original_cache)


def test_itunes_server_error_is_transient(monkeypatch):
    # Verification of fixes 16.11.2026: 500/429 responses from iTunes cached None forever.
    from lumen import tiktok as lumen_tiktok

    class _Resp:
        status = 500

        async def text(self, errors=None):
            return "oops"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _Session:
        def get(self, *args, **kwargs):
            return _Resp()

    track, transient = asyncio.run(lumen_tiktok._itunes_track(_Session(), "1"))
    assert track is None and transient is True


@pytest.fixture(autouse=True)
def _dns_public_by_default(monkeypatch):
    """TikTok fallback: resolve the media domain through system DNS
    The user-visible hostname stays
    unchanged."""
    monkeypatch.setattr(socket, "getaddrinfo", _fake_public_dns)


def test_send_tiktok_music_clamps_audio_metadata_to_telegram_limits():
    # Telegram rejects a title longer than 128, performer
    # longer than 64, and duration greater than 3600 - the request returns None, and the user does not
    # get the track at all (only a warning without a reason in the log).
    incoming = _FakeIncomingMessage(999611)
    incoming.message_id = 12345
    incoming.from_user = SimpleNamespace(language_code="ru")
    media_data = {
        "music": "https://example.com/sound.mp3",
        "music_info": {"title": "T" * 300, "author": "A" * 200, "cover": ""},
        "author": {"nickname": "N", "unique_id": "n"},
    }

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"fake-bytes"

    async def fake_probe(path):
        return 99999

    fake_bot = _FakeAudioBot()
    original = (lumen_tiktok._download_url_bin, lumen_tiktok._write_mp3_tags, APP.bot, lumen_tiktok._probe_audio_duration)
    lumen_tiktok._download_url_bin = fake_download
    lumen_tiktok._write_mp3_tags = lambda *a, **k: None
    APP.bot = fake_bot
    lumen_tiktok._probe_audio_duration = fake_probe
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media_data, incoming, "N", {}))
    finally:
        (lumen_tiktok._download_url_bin, lumen_tiktok._write_mp3_tags, APP.bot,
         lumen_tiktok._probe_audio_duration) = original
    assert fake_bot.sent_audio is not None, "track never reached send_audio"
    assert len(fake_bot.sent_audio["title"]) <= 128, len(fake_bot.sent_audio["title"])
    assert len(fake_bot.sent_audio["performer"]) <= 64, len(fake_bot.sent_audio["performer"])
    assert fake_bot.sent_audio["duration"] is None, fake_bot.sent_audio["duration"]


# F1, F3, F4, F5/N3, F7, F9, F11, F12, N1, N2, N4, N5


class _RecordingMediaBot:
    """Slideshow recorder: media groups and single slides in send order."""

    def __init__(self):
        self.groups = []
        self.singles = []

    async def send_media_group(self, **kwargs):
        self.groups.append(list(kwargs["media"]))
        return [SimpleNamespace() for _ in kwargs["media"]]

    async def send_photo(self, **kwargs):
        self.singles.append("photo")
        return SimpleNamespace()

    async def send_video(self, **kwargs):
        self.singles.append("video")
        return SimpleNamespace()


def _recording_download(payloads: dict, caps: list):
    """An honest download fake: over the cap it reports too_big, like the real helper."""
    async def fake_download(session, url, headers=None, cap_bytes=None):
        await asyncio.sleep(0.005)
        index = int(url.rsplit("/", 1)[-1].split(".")[0])
        payload = payloads[index]
        caps.append(cap_bytes)
        if cap_bytes is not None and cap_bytes < len(payload):
            return lumen_tiktok._DownloadResult(b"", "too_big")
        return payload
    return fake_download


def test_slideshow_budget_delivers_every_slide_that_fits(monkeypatch):
    # F1: 6 slides x 30 MB fit a 200 MB post, but a reservation
    # taken before the media slot under-capped a later slide and dropped it. Scaled 1 unit = 100 KB.
    caps = []

    async def fake_edit(*args, **kwargs):
        return True

    _set_slideshow_budget(monkeypatch, 2000)
    monkeypatch.setattr(lumen_tiktok, "TIKTOK_DOWNLOAD_MAX_BYTES", 750)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", _recording_download({i: _photo_payload(size=300) for i in range(6)}, caps))
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    recorder = _RecordingMediaBot()
    monkeypatch.setattr(APP, "bot", recorder)
    incoming = _FakeIncomingMessage(999700)
    incoming.message_id = 1
    media_data = {"images": [f"http://x/{i}.jpg" for i in range(6)]}
    try:
        result = asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        ))
    finally:
        lumen_chat_state.chat_state.pop(999700, None)
    delivered = [item for group in recorder.groups for item in group] + recorder.singles
    assert result is True
    # Every slide fits the 2000-unit post budget (6 x 300), so a smaller frozen cap that
    # aborted one of them is the regression under test.
    assert len(delivered) == 6, f"delivered {len(delivered)} of 6 slides; caps={caps}"


def test_slideshow_budget_still_caps_a_post_over_the_limit(monkeypatch):
    # 75 + 75 + 60 = 210 MB over a 200 MB post: the third slide must not arrive,
    # and the first two must not be under-capped. Scaled 1 unit = 100 KB.
    sizes = [750, 750, 600]
    caps = []

    async def fake_edit(*args, **kwargs):
        return True

    _set_slideshow_budget(monkeypatch, 2000)
    monkeypatch.setattr(lumen_tiktok, "TIKTOK_DOWNLOAD_MAX_BYTES", 750)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", _recording_download({i: _photo_payload(size=size) for i, size in enumerate(sizes)}, caps))
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    recorder = _RecordingMediaBot()
    monkeypatch.setattr(APP, "bot", recorder)
    incoming = _FakeIncomingMessage(999702)
    incoming.message_id = 1
    media_data = {"images": [f"http://x/{i}.jpg" for i in range(3)]}
    try:
        asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        ))
    finally:
        lumen_chat_state.chat_state.pop(999702, None)
    delivered = [item for group in recorder.groups for item in group] + recorder.singles
    assert len(delivered) == 2, f"delivered {len(delivered)} of 3; caps={caps}"
    # The two slides that do fit the post budget keep their full per-slide room; the third
    # (60) does not fit after 150 MB of real bytes, so a smaller cap there is correct.
    assert caps[0] >= 750 and caps[1] >= 750, caps


def test_download_url_bin_reports_cap_abort_as_too_big():
    # F3: the old helper collapsed every failure to None, so orchestration could not tell
    # an oversized file from a network error or an empty body.
    resp = _FakeDownloadResponse([b"123456789012345"])
    result = asyncio.run(lumen_tiktok._download_url_bin(
        _FakeDownloadSession(resp), "https://tikwm.com/x.jpg", cap_bytes=10))
    assert result == b""
    assert result.reason == "too_big"


def test_download_url_bin_network_failure_is_transient():
    class _BoomSession:
        def get(self, *args, **kwargs):
            raise RuntimeError("connection reset")

    result = asyncio.run(lumen_tiktok._download_url_bin(_BoomSession(), "https://tikwm.com/x.jpg"))
    assert result == b""
    assert result.reason == "transient"


def test_download_url_bin_empty_body_is_empty():
    result = asyncio.run(lumen_tiktok._download_url_bin(
        _FakeDownloadSession(_FakeDownloadResponse([b""])), "https://tikwm.com/x.jpg"))
    assert result == b""
    assert result.reason == "empty"


def _single_video_media_data():
    return {"play": "https://tikwm.com/sd.mp4", "size": 0, "author": {"nickname": "N"}}


def _expect_single_video_error(monkeypatch, chat_id, download_result):
    async def fake_download(session, url, headers=None, cap_bytes=None):
        return download_result

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    incoming = _FakeIncomingMessage(chat_id)
    incoming.message_id = 1
    try:
        with pytest.raises(lumen_tiktok.TikTokUserFacingError) as caught:
            asyncio.run(lumen_tiktok_flow._send_tiktok_single_video(
                None, _single_video_media_data(), incoming, None, "N", {}))
        return str(caught.value)
    finally:
        lumen_chat_state.chat_state.pop(chat_id, None)


def test_single_video_actual_oversize_maps_to_too_big(monkeypatch):
    text = _expect_single_video_error(monkeypatch, 999704, lumen_tiktok._DownloadResult(b"", "too_big"))
    assert text == lumen_chat_state._t(999704, "tiktok_too_big")


def test_single_video_network_failure_maps_to_fetch_fail(monkeypatch):
    text = _expect_single_video_error(monkeypatch, 999705, lumen_tiktok._DownloadResult(b"", "transient"))
    assert text == lumen_chat_state._t(999705, "tiktok_fetch_fail")


def test_single_video_empty_download_maps_to_no_media(monkeypatch):
    text = _expect_single_video_error(monkeypatch, 999706, lumen_tiktok._DownloadResult(b"", "empty"))
    assert text == lumen_chat_state._t(999706, "tiktok_no_media")


def test_single_video_declared_oversize_maps_to_too_big_without_download(monkeypatch):
    # F8: the dead TelegramEntityTooLarge branch is gone; the explicit size path still
    # answers with the localized "too big" text and never downloads the variant.
    downloads = []

    async def fake_download(session, url, headers=None, cap_bytes=None):
        downloads.append(url)
        return b"never"

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    incoming = _FakeIncomingMessage(999703)
    incoming.message_id = 1
    media_data = {
        "play": "https://tikwm.com/sd.mp4",
        "size": bot.TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES + 1,
        "author": {"nickname": "N"},
    }
    try:
        with pytest.raises(lumen_tiktok.TikTokUserFacingError) as caught:
            asyncio.run(lumen_tiktok_flow._send_tiktok_single_video(
                None, media_data, incoming, None, "N", {}))
        assert str(caught.value) == lumen_chat_state._t(999703, "tiktok_too_big")
    finally:
        lumen_chat_state.chat_state.pop(999703, None)
    assert downloads == []


async def _noop_async(*args, **kwargs):
    return None


def _install_video_pipeline(monkeypatch, bot_obj):
    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"\x00" * 100

    async def fake_probe_dims(path):
        return 0, 0, 0

    async def fake_thumb(path, duration):
        return None

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_probe_video_dimensions", fake_probe_dims)
    monkeypatch.setattr(lumen_tiktok, "_generate_video_thumbnail", fake_thumb)
    monkeypatch.setattr(lumen_tiktok_flow, "_send_tiktok_music", _noop_async)
    monkeypatch.setattr(APP, "bot", bot_obj)


def _install_tikwm_video(monkeypatch, chat_id):
    tikwm_json = {"code": 0, "data": {"play": "https://tikwm.com/sd.mp4", "size": 0, "author": {"nickname": "N"}}}
    session = _FakeTikTokSession(tikwm_json)

    async def fake_get_http_session():
        return session

    monkeypatch.setattr(lumen_transport, "_get_http_session", fake_get_http_session)
    incoming = _FakeIncomingMessage(chat_id)
    incoming.message_id = 1
    return incoming, session


def test_handle_tiktok_skips_resolution_for_canonical_post_url(monkeypatch):
    # F4: a canonical .../@user/video/123 link must not cost a TikTok.com HEAD/GET.
    resolved = []

    async def fake_resolve(session, url):
        resolved.append(url)
        return url

    monkeypatch.setattr(lumen_tiktok, "_resolve_tiktok_short", fake_resolve)
    incoming, _session = _install_tikwm_video(monkeypatch, 999707)
    _install_video_pipeline(monkeypatch, _FakeTikTokBot())
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://www.tiktok.com/@test/video/123"))
    finally:
        lumen_chat_state.chat_state.pop(999707, None)
    assert resolved == []


def test_handle_tiktok_resolves_short_link(monkeypatch):
    resolved = []

    async def fake_resolve(session, url):
        resolved.append(url)
        return "https://www.tiktok.com/@test/video/123"

    monkeypatch.setattr(lumen_tiktok, "_resolve_tiktok_short", fake_resolve)
    incoming, _session = _install_tikwm_video(monkeypatch, 999708)
    _install_video_pipeline(monkeypatch, _FakeTikTokBot())
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://vm.tiktok.com/ZMabc123/"))
    finally:
        lumen_chat_state.chat_state.pop(999708, None)
    assert resolved == ["https://vm.tiktok.com/ZMabc123/"]


def test_music_probe_work_respects_probe_semaphore(monkeypatch):
    # F5: concurrent music sends run ffmpeg/ffprobe outside the probe cap.
    active = 0
    peak = 0
    lock = asyncio.Lock()

    async def fake_thumb(cover_bytes):
        nonlocal active, peak
        async with lock:
            active += 1
            peak = max(peak, active)
        await asyncio.sleep(0.03)
        async with lock:
            active -= 1
        return None

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"fake-bytes"

    async def fake_probe(path):
        return 1

    class _AudioBot:
        async def send_audio(self, **kwargs):
            return SimpleNamespace()

    monkeypatch.setattr(lumen_tiktok_flow, "_fit_audio_thumbnail", fake_thumb)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_write_mp3_tags", lambda *a, **k: None)
    monkeypatch.setattr(lumen_tiktok, "_probe_audio_duration", fake_probe)
    monkeypatch.setattr(APP, "bot", _AudioBot())
    # A contended module-global semaphore binds to this asyncio.run loop and a later test
    # that contends it gets "bound to a different event loop". Use a per-test object.
    monkeypatch.setattr(bot, "_tiktok_probe_semaphore", asyncio.Semaphore(bot.TIKTOK_VIDEO_SLIDE_PROBE_CONCURRENCY))
    chat_ids = [999710, 999711, 999712, 999713]

    async def scenario():
        tasks = []
        for chat_id in chat_ids:
            incoming = _FakeIncomingMessage(chat_id)
            incoming.message_id = 1
            incoming.from_user = SimpleNamespace(language_code="ru")
            media = {
                "music": "https://example.com/song.mp3",
                "music_info": {"title": "Song", "author": "Auth", "cover": "https://example.com/cover.jpg"},
                "author": {"nickname": "Nick", "unique_id": "nick"},
            }
            tasks.append(asyncio.create_task(
                lumen_tiktok_flow._send_tiktok_music(None, media, incoming, "Auth", {})))
        await asyncio.gather(*tasks)

    try:
        asyncio.run(scenario())
    finally:
        for chat_id in chat_ids:
            lumen_chat_state.chat_state.pop(chat_id, None)
    assert peak == bot.TIKTOK_VIDEO_SLIDE_PROBE_CONCURRENCY, peak


def test_dsp_page_fetched_once_for_original_sound(monkeypatch):
    # F7: a valid hydration page without tt2dsp was refetched with a second UA.
    import lumen.tiktok as lt

    requests = []

    class _Resp:
        status = 200
        headers = {}

        def __init__(self, body):
            self._body = body
            body_bytes = body.encode("utf-8")

            class _Content:
                async def iter_chunked(self, n):
                    yield body_bytes

            self.content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _Session:
        def get(self, url, **kwargs):
            requests.append(url)
            return _Resp('<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{"music":{}}</script>')

    original_cache = dict(lt._DSP_TRACK_CACHE)
    original_disabled = lt._DSP_DISABLED_UNTIL
    lt._DSP_TRACK_CACHE.clear()
    lt._DSP_DISABLED_UNTIL = 0.0
    try:
        assert asyncio.run(lt._tiktok_dsp_song_id(_Session(), "1", "user"))[0] is None
        assert len(requests) == 1, requests
        assert lt._DSP_DISABLED_UNTIL == 0.0
    finally:
        lt._DSP_TRACK_CACHE.clear()
        lt._DSP_TRACK_CACHE.update(original_cache)
        lt._DSP_DISABLED_UNTIL = original_disabled


def test_dsp_and_itunes_lookups_are_throttled(monkeypatch):
    # F7: DSP and iTunes calls had no spacing; a burst invited anti-bot blocking.
    import lumen.tiktok as lt

    slept = []

    async def fake_sleep(sec):
        slept.append(sec)

    class _Resp:
        def __init__(self, body):
            self.status = 200
            self.headers = {}
            body_bytes = body.encode("utf-8")

            class _Content:
                async def iter_chunked(self, n):
                    yield body_bytes

            self.content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    page = (
        '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
        '{"music":{"tt2dsp":{"tt_to_dsp_song_infos":[{"SongId":"1651938613"}]}}}'
        '</script>'
    )
    lookup = '{"resultCount":1,"results":[{"trackName":"T","artistName":"A","artworkUrl100":""}]}'

    class _Session:
        def get(self, url, **kwargs):
            return _Resp(lookup if "itunes.apple.com" in url else page)

    original_cache = dict(lt._DSP_TRACK_CACHE)
    original_disabled = lt._DSP_DISABLED_UNTIL
    original_ts = lt._dsp_last_request_ts
    monkeypatch.setattr(lt, "_sleep", fake_sleep)
    lt._DSP_TRACK_CACHE.clear()
    lt._DSP_DISABLED_UNTIL = 0.0
    lt._dsp_last_request_ts = time.monotonic()
    try:
        media_data = {"id": "1", "author": {"unique_id": "user"}, "music_info": {"id": "s1"}}
        track = asyncio.run(lt._fetch_dsp_track_metadata(_Session(), media_data))
        assert track and track["title"] == "T"
        assert len(slept) == 2, slept
        assert all(0 < sec <= lt._DSP_MIN_INTERVAL_SEC + 0.2 for sec in slept), slept
    finally:
        lt._DSP_TRACK_CACHE.clear()
        lt._DSP_TRACK_CACHE.update(original_cache)
        lt._DSP_DISABLED_UNTIL = original_disabled
        lt._dsp_last_request_ts = original_ts


def test_dsp_404_is_per_content_not_a_global_cooldown(monkeypatch):
    # N4: a removed/private post's 404 disabled DSP for every chat for five minutes.
    import lumen.tiktok as lt

    calls = []

    class _Resp:
        status = 404
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _Session:
        def get(self, url, **kwargs):
            calls.append(url)
            return _Resp()

    original_disabled = lt._DSP_DISABLED_UNTIL
    lt._DSP_DISABLED_UNTIL = 0.0
    try:
        assert asyncio.run(lt._tiktok_dsp_song_id(_Session(), "1", "user"))[0] is None
        assert lt._DSP_DISABLED_UNTIL == 0.0
        assert asyncio.run(lt._tiktok_dsp_song_id(_Session(), "2", "user"))[0] is None
        assert lt._DSP_DISABLED_UNTIL == 0.0
        assert len(calls) == 2, calls
    finally:
        lt._DSP_DISABLED_UNTIL = original_disabled


def test_dsp_403_still_arms_the_global_cooldown(monkeypatch):
    import lumen.tiktok as lt

    class _Resp:
        status = 403
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _Session:
        def get(self, url, **kwargs):
            return _Resp()

    original_disabled = lt._DSP_DISABLED_UNTIL
    lt._DSP_DISABLED_UNTIL = 0.0
    try:
        assert asyncio.run(lt._tiktok_dsp_song_id(_Session(), "1", "user"))[0] is None
        assert lt._DSP_DISABLED_UNTIL > 0.0
    finally:
        lt._DSP_DISABLED_UNTIL = original_disabled


def test_slideshow_reads_download_cap_through_tiktok_module(monkeypatch):
    # F9: the value was imported by value, so patching the owning module had no effect.
    caps = []

    async def fake_download(session, url, headers=None, cap_bytes=None):
        caps.append(cap_bytes)
        return _photo_payload()

    async def fake_edit(*args, **kwargs):
        return True

    _set_slideshow_budget(monkeypatch, 10 ** 6)
    monkeypatch.setattr(lumen_tiktok, "TIKTOK_DOWNLOAD_MAX_BYTES", 321)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _RecordingMediaBot())
    incoming = _FakeIncomingMessage(999714)
    incoming.message_id = 1
    media_data = {"images": ["http://x/0.jpg"]}
    try:
        asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        ))
    finally:
        lumen_chat_state.chat_state.pop(999714, None)
    assert caps == [321], caps


def test_slideshow_oversized_video_slide_is_not_probed(monkeypatch):
    # F12: a slide over Telegram's video cap was downloaded (up to 75 MB) and probed
    # before being discarded. Scaled with a patched video cap.
    caps = []
    probes = []

    video = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"0" * 447
    big_video = video + b"0" * 100
    payloads = {0: big_video, 1: video}

    async def fake_download(session, url, headers=None, cap_bytes=None):
        index = int(url.rsplit("/", 1)[-1].split(".")[0])
        payload = payloads[index]
        caps.append(cap_bytes)
        if cap_bytes is not None and cap_bytes < len(payload):
            return lumen_tiktok._DownloadResult(b"", "too_big")
        return payload

    async def fake_probe(item_bytes):
        probes.append(len(item_bytes))
        return 0, 0, 0, None

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_tiktok_flow, "_TG_VIDEO_MAX_BYTES", 500)
    _set_slideshow_budget(monkeypatch, 10 ** 6)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_probe_and_thumbnail_from_bytes", fake_probe)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _RecordingMediaBot())
    incoming = _FakeIncomingMessage(999715)
    incoming.message_id = 1
    media_data = {"images": ["http://x/0.jpg", "http://x/1.jpg"]}
    try:
        result = asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        ))
    finally:
        lumen_chat_state.chat_state.pop(999715, None)
    assert result is True
    assert caps and all(cap is not None and cap <= 500 for cap in caps), caps
    assert probes == [len(video)], probes


def test_tikwm_base_url_is_normalized_and_invalid_entries_dropped():
    # F11: a scheme-less or plain-http base broke the shared HTTP session for every feature.
    assert bot._normalize_tikwm_base_url("proxy.example.com") == "https://proxy.example.com"
    assert bot._normalize_tikwm_base_url("http://proxy.example.com") == "https://proxy.example.com"
    assert bot._normalize_tikwm_base_url("https://proxy.example.com/") == "https://proxy.example.com"
    assert bot._normalize_tikwm_base_url("ftp://proxy.example.com") == ""
    assert bot._normalize_tikwm_base_url("https://user:pw@proxy.example.com") == ""
    assert bot._normalize_tikwm_base_url("https://proxy.example.com?token=1") == ""
    assert bot._normalize_tikwm_base_url("") == ""


def test_shared_http_session_survives_schemeless_and_bad_tikwm_bases(monkeypatch):
    from lumen import config as lumen_config

    old_session = APP.http_session
    _set_tikwm_bases(monkeypatch, "proxy.example.com", ["https://ok.example/api", "ftp://broken"])
    monkeypatch.setattr(lumen_config, "LUMEN_PROXY_SECRET", "s" * 32)
    APP.http_session = None
    try:
        session = asyncio.run(lumen_transport._get_http_session())
        assert session is not None and not session.closed
        asyncio.run(session.close())
    finally:
        APP.http_session = old_session


def test_slideshow_slow_send_is_not_reported_as_delivered(monkeypatch):
    # N2: an upload slower than the send timeout became _TG_UNKNOWN and was treated
    # as delivered (True, no error). The payload-aware budget must not mask a slow send.
    from lumen import limits as lumen_limits

    class _SlowBot:
        async def send_photo(self, **kwargs):
            await asyncio.sleep(0.25)
            return SimpleNamespace()

        async def send_media_group(self, **kwargs):
            await asyncio.sleep(0.25)
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return _photo_payload()

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_limits, "TELEGRAM_MEDIA_TIMEOUT", 0.02)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _SlowBot())
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", lumen_telegram_transport._TelegramProxyCircuitBreaker(
        cooldown_sec=20.0, trip_threshold=5,
    ))
    incoming = _FakeIncomingMessage(999716)
    incoming.message_id = 1
    media_data = {"images": ["http://x/0.jpg"]}
    try:
        with pytest.raises(lumen_tiktok.TikTokUserFacingError) as caught:
            asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
                None, media_data, incoming, None, "author", {},
            ))
        assert str(caught.value) == lumen_chat_state._t(999716, "tiktok_delivery_unconfirmed")
    finally:
        lumen_chat_state.chat_state.pop(999716, None)


def test_slideshow_normal_payload_still_succeeds(monkeypatch):
    from lumen import limits as lumen_limits

    class _FastBot:
        def __init__(self):
            self.sent = 0

        async def send_photo(self, **kwargs):
            self.sent += 1
            return SimpleNamespace()

        async def send_media_group(self, **kwargs):
            self.sent += 1
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return _photo_payload()

    async def fake_edit(*args, **kwargs):
        return True

    bot_obj = _FastBot()
    monkeypatch.setattr(lumen_limits, "TELEGRAM_MEDIA_TIMEOUT", 0.02)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", bot_obj)
    incoming = _FakeIncomingMessage(999717)
    incoming.message_id = 1
    media_data = {"images": ["http://x/0.jpg"]}
    try:
        assert asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        )) is True
        assert bot_obj.sent == 1
    finally:
        lumen_chat_state.chat_state.pop(999717, None)


def test_handle_tiktok_expired_deadline_stops_before_network(monkeypatch):
    # N1: the TikTok path ignored the message deadline and ran network work anyway.
    from lumen import streaming as lumen_streaming

    calls = []

    async def fake_get_http_session():
        calls.append("session")
        raise AssertionError("no network after the deadline")

    monkeypatch.setattr(lumen_transport, "_get_http_session", fake_get_http_session)
    incoming = _FakeIncomingMessage(999718)
    incoming.message_id = 1
    token = lumen_streaming._MSG_DEADLINE.set(time.monotonic() - 10)
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://www.tiktok.com/@test/video/123"))
        shown = [text for msg in incoming.sent for text, _ in msg.edits]
        assert calls == []
        assert shown and shown[0] == lumen_chat_state._t(999718, "tiktok_generic_fail")
    finally:
        lumen_streaming._MSG_DEADLINE.reset(token)
        lumen_chat_state.chat_state.pop(999718, None)


def test_handle_tiktok_stop_between_stages_aborts(monkeypatch):
    # N1: /stop and the Stop control never reached the TikTok stages.
    from lumen import streaming as lumen_streaming

    async def fake_resolve(session, url):
        lumen_streaming._request_stream_stop(999719)
        return "https://www.tiktok.com/@test/video/123"

    session = _FakeTikTokSession({"code": 0, "data": {"play": "https://tikwm.com/sd.mp4", "author": {"nickname": "N"}}})

    async def fake_get_http_session():
        return session

    monkeypatch.setattr(lumen_transport, "_get_http_session", fake_get_http_session)
    monkeypatch.setattr(lumen_tiktok, "_resolve_tiktok_short", fake_resolve)
    incoming = _FakeIncomingMessage(999719)
    incoming.message_id = 1
    lumen_streaming._begin_stream_stop_scope(999719, None)
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://vm.tiktok.com/ZMstop/"))
        assert session.requests == []
    finally:
        lumen_streaming._end_stream_stop_scope(999719)
        lumen_streaming._STREAM_STOPS.pop(999719, None)
        lumen_chat_state.chat_state.pop(999719, None)


def test_system_prompt_watermark_claim_matches_readme():
    # N5: the persona must not promise clean files unconditionally; wmplay is a fallback.
    # Main's restructured prompt already carries the qualified wording, so pin that form.
    from lumen import system_prompt

    assert "without watermarks where the source allows" in system_prompt.SYSTEM_PROMPT
    assert "a watermarked fallback is possible" in system_prompt.SYSTEM_PROMPT
    assert "photos without watermarks by link" not in system_prompt.SYSTEM_PROMPT


# TikTok fix review 2026-12-12 round 2: R1, R4, R5, R6, R7, F6, F12


def test_single_video_unknown_delivery_reports_unconfirmed_without_second_variant(monkeypatch):
    # R6/N2: a video upload whose outcome is unknown was treated as delivered: no error,
    # no second quality. It must surface "delivery not confirmed" and never re-send.
    import json
    from lumen import tiktok_flow as lumen_tiktok_flow

    attempts = []
    music_calls = []

    class _DecodeFailingVideoBot:
        async def send_video(self, **kwargs):
            attempts.append(kwargs)
            raise json.JSONDecodeError("Expecting value", "<html>", 0)

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"\x00" * 100

    async def fake_probe_dims(path):
        return 0, 0, 0

    async def fake_thumb(path, duration):
        return None

    async def fake_music(*args, **kwargs):
        music_calls.append(1)

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_probe_video_dimensions", fake_probe_dims)
    monkeypatch.setattr(lumen_tiktok, "_generate_video_thumbnail", fake_thumb)
    monkeypatch.setattr(APP, "bot", _DecodeFailingVideoBot())
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", lumen_telegram_transport._TelegramProxyCircuitBreaker(
        cooldown_sec=20.0, trip_threshold=5,
    ))
    monkeypatch.setattr(lumen_tiktok_flow, "_send_tiktok_music", fake_music)
    incoming = _FakeIncomingMessage(999801)
    incoming.message_id = 1
    incoming.is_topic_message = True
    incoming.message_thread_id = 777
    incoming.business_connection_id = "bc-1"
    media_data = {
        "hdplay": "https://tikwm.com/hd.mp4", "hd_size": 5000,
        "play": "https://tikwm.com/sd.mp4", "size": 1000,
        "author": {"nickname": "Nick"},
    }
    try:
        with pytest.raises(lumen_tiktok.TikTokUserFacingError) as caught:
            asyncio.run(lumen_tiktok_flow._send_tiktok_single_video(
                None, media_data, incoming, None, "Nick", {},
            ))
        assert str(caught.value) == lumen_chat_state._t(999801, "tiktok_delivery_unconfirmed")
    finally:
        lumen_chat_state.chat_state.pop(999801, None)
    assert len(attempts) == 1
    assert attempts[0]["message_thread_id"] == 777
    assert attempts[0]["business_connection_id"] == "bc-1"
    assert music_calls == []


def test_music_unknown_delivery_reports_unconfirmed_without_resend(monkeypatch):
    # R6/N2: audio unknown was silently accepted; the track is never re-sent, but the
    # person must hear that delivery is unconfirmed.
    import json
    from lumen import tiktok_flow as lumen_tiktok_flow

    attempts = []

    class _DecodeFailingAudioBot:
        async def send_audio(self, **kwargs):
            attempts.append(kwargs)
            raise json.JSONDecodeError("Expecting value", "<html>", 0)

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"fake-bytes"

    def fake_write_tags(path, title, artist, cover):
        pass

    replies = []

    async def fake_reply(message, text, **kwargs):
        replies.append(text)
        return SimpleNamespace()

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_write_mp3_tags", fake_write_tags)
    monkeypatch.setattr(APP, "bot", _DecodeFailingAudioBot())
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", lumen_telegram_transport._TelegramProxyCircuitBreaker(
        cooldown_sec=20.0, trip_threshold=5,
    ))
    monkeypatch.setattr(lumen_rich, "_safe_reply", fake_reply)
    incoming = _FakeIncomingMessage(999802)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    incoming.is_topic_message = True
    incoming.message_thread_id = 777
    incoming.business_connection_id = "bc-1"
    media_data = {
        "music": "https://example.com/song.mp3",
        "music_info": {"title": "Song", "author": "Auth", "cover": "https://example.com/cover.jpg"},
        "author": {"nickname": "Nick", "unique_id": "nick"},
    }
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media_data, incoming, "Auth", {}))
    finally:
        lumen_chat_state.chat_state.pop(999802, None)
    assert len(attempts) == 1
    assert attempts[0]["message_thread_id"] == 777
    assert attempts[0]["business_connection_id"] == "bc-1"
    assert replies == [lumen_chat_state._t(999802, "tiktok_delivery_unconfirmed")]


def test_music_drops_download_buffer_before_tagged_send(monkeypatch):
    # N3: the tagged track used to be read into a second full-size bytes object while the
    # download buffer was still alive. Behavioral check with a finalizer: the download buffer
    # must be released before send_audio.
    from lumen import tiktok_flow as lumen_tiktok_flow

    state = {"freed": False}

    class _Probe(bytes):
        def __del__(self):
            state["freed"] = True

    send_state = []

    async def fake_download(session, url, headers=None, cap_bytes=None):
        # No test-local alias: the download result must be the only reference.
        return _Probe(b"music-bytes" * 128)

    def fake_write(path, data, title, artist, cover):
        with open(path, "wb") as f:
            f.write(bytes(data))

    class _AudioBot:
        async def send_audio(self, **kwargs):
            send_state.append(state["freed"])
            return SimpleNamespace()

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok_flow, "_write_and_tag_mp3_sync", fake_write)
    monkeypatch.setattr(APP, "bot", _AudioBot())
    incoming = _FakeIncomingMessage(999803)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    media_data = {
        "music": "https://example.com/song.mp3",
        "music_info": {"title": "Song", "author": "Auth", "cover": ""},
        "author": {"nickname": "Nick", "unique_id": "nick"},
    }
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media_data, incoming, "Auth", {}))
    finally:
        lumen_chat_state.chat_state.pop(999803, None)
    # The send must see the download buffer released (the temp file owns the track now).
    assert send_state == [True], send_state


def test_handle_tiktok_stop_cleans_the_status_bubble(monkeypatch):
    # R5/N1: /stop left the status bubble frozen with the last download phrase.
    from lumen import streaming as lumen_streaming

    async def fake_resolve(session, url):
        lumen_streaming._request_stream_stop(999804)
        return "https://www.tiktok.com/@test/video/123"

    session = _FakeTikTokSession({"code": 0, "data": {"play": "https://tikwm.com/sd.mp4", "author": {"nickname": "N"}}})

    async def fake_get_http_session():
        return session

    monkeypatch.setattr(lumen_transport, "_get_http_session", fake_get_http_session)
    monkeypatch.setattr(lumen_tiktok, "_resolve_tiktok_short", fake_resolve)
    incoming = _FakeIncomingMessage(999804)
    incoming.message_id = 1
    lumen_streaming._begin_stream_stop_scope(999804, None)
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://vm.tiktok.com/ZMstop/"))
        assert session.requests == []
        assert incoming.sent and incoming.sent[0].deleted is True
    finally:
        lumen_streaming._end_stream_stop_scope(999804)
        lumen_streaming._STREAM_STOPS.pop(999804, None)
        lumen_chat_state.chat_state.pop(999804, None)


def test_slideshow_stop_before_any_slide_raises_silently(monkeypatch):
    # R5: a stop during the download phase of a photo post must remove the bubble, not become
    # the generic "could not download" error from the empty-media branch.
    from lumen import streaming as lumen_streaming

    async def no_download(session, url, headers=None, cap_bytes=None):
        return None

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", no_download)
    monkeypatch.setattr(lumen_streaming, "_stream_stop_requested", lambda chat_id: True)
    incoming = _FakeIncomingMessage(999931)
    incoming.message_id = 1
    try:
        with pytest.raises(lumen_tiktok_flow._TikTokStopped):
            asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
                None, {"images": ["http://x/0.jpg"]}, incoming, None, "author", {},
            ))
    finally:
        lumen_chat_state.chat_state.pop(999931, None)


def test_slideshow_stop_does_not_start_queued_downloads(monkeypatch):
    # R5/N1: every slide coroutine is created at once; a slide that waited for the shared
    # media slot must re-check /stop before starting its download.
    from lumen import streaming as lumen_streaming

    stop = [False]
    started = []

    async def fake_download(session, url, headers=None, cap_bytes=None):
        started.append(url)
        if len(started) == 1:
            # Let the other queued tasks pass their first gate before the stop appears.
            await asyncio.sleep(0.02)
            stop[0] = True
        await asyncio.sleep(0.02)
        return _photo_payload()

    monkeypatch.setattr(lumen_streaming, "_stream_stop_requested", lambda chat_id: stop[0])
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    incoming = _FakeIncomingMessage(999933)
    incoming.message_id = 1
    media_data = {"images": [f"http://x/{i}.jpg" for i in range(4)]}
    try:
        with pytest.raises(lumen_tiktok_flow._TikTokStopped):
            asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
                None, media_data, incoming, None, "author", {},
            ))
    finally:
        lumen_chat_state.chat_state.pop(999933, None)
    # Only the slides already in flight may have started; the queued ones must stop silently.
    assert len(started) <= bot.MEDIA_GLOBAL_CONCURRENCY, started


def test_video_download_does_not_start_after_stop_while_queued(monkeypatch):
    # R5/N1: a video waiting for the shared media slot must not download after /stop.
    from lumen import streaming as lumen_streaming

    stop = [False]
    downloads = []

    async def fake_download(session, url, headers=None, cap_bytes=None):
        downloads.append(url)
        return b"\x00" * 100

    async def fake_probe_dims(path):
        return 0, 0, 0

    async def fake_thumb(path, duration):
        return None

    class _Bot:
        pass

    monkeypatch.setattr(lumen_streaming, "_stream_stop_requested", lambda chat_id: stop[0])
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_probe_video_dimensions", fake_probe_dims)
    monkeypatch.setattr(lumen_tiktok, "_generate_video_thumbnail", fake_thumb)
    monkeypatch.setattr(APP, "bot", _Bot())
    incoming = _FakeIncomingMessage(999934)
    incoming.message_id = 1
    media = {"play": "https://tikwm.com/sd.mp4", "author": {"nickname": "N"}}

    async def scenario():
        hold1 = bot._media_download_slot()
        await hold1.__aenter__()
        hold2 = bot._media_download_slot()
        await hold2.__aenter__()
        try:
            task = asyncio.create_task(lumen_tiktok_flow._send_tiktok_single_video(
                None, media, incoming, None, "author", {}))
            await asyncio.sleep(0.01)
            assert downloads == []
            stop[0] = True
            await hold1.__aexit__(None, None, None)
            with pytest.raises(lumen_tiktok_flow._TikTokStopped):
                await task
        finally:
            await hold2.__aexit__(None, None, None)

    try:
        asyncio.run(scenario())
    finally:
        lumen_chat_state.chat_state.pop(999934, None)
    assert downloads == []


def test_video_deadline_while_queued_reports_the_generic_error(monkeypatch):
    # N1: a deadline while queued must keep the user-facing error, not be mistaken for /stop
    # (which deletes the bubble silently).
    from lumen import streaming as lumen_streaming

    downloads = []

    async def fake_download(session, url, headers=None, cap_bytes=None):
        downloads.append(url)
        return b"\x00" * 100

    class _Bot:
        pass

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(APP, "bot", _Bot())
    incoming = _FakeIncomingMessage(999936)
    incoming.message_id = 1
    media = {"play": "https://tikwm.com/sd.mp4", "author": {"nickname": "N"}}

    async def scenario():
        hold1 = bot._media_download_slot()
        await hold1.__aenter__()
        hold2 = bot._media_download_slot()
        await hold2.__aenter__()
        token = lumen_streaming._MSG_DEADLINE.set(time.monotonic() + 0.1)
        try:
            task = asyncio.create_task(lumen_tiktok_flow._send_tiktok_single_video(
                None, media, incoming, None, "author", {}))
            await asyncio.sleep(0.15)
            await hold1.__aexit__(None, None, None)
            with pytest.raises(lumen_tiktok.TikTokUserFacingError) as caught:
                await task
            assert str(caught.value) == lumen_chat_state._t(999936, "tiktok_generic_fail")
        finally:
            lumen_streaming._MSG_DEADLINE.reset(token)
            await hold2.__aexit__(None, None, None)

    try:
        asyncio.run(scenario())
    finally:
        lumen_chat_state.chat_state.pop(999936, None)
    assert downloads == []


def test_music_download_does_not_start_after_stop_while_queued(monkeypatch):
    # R5/N1: the track download was the same queued-slot gap as the video and slide paths.
    from lumen import streaming as lumen_streaming

    stop = [False]
    downloads = []

    async def fake_download(session, url, headers=None, cap_bytes=None):
        downloads.append(url)
        return b"x" * 16

    class _AudioBot:
        async def send_audio(self, **kwargs):
            return SimpleNamespace()

    monkeypatch.setattr(lumen_streaming, "_stream_stop_requested", lambda chat_id: stop[0])
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(APP, "bot", _AudioBot())
    incoming = _FakeIncomingMessage(999935)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    media = {
        "music": "https://example.com/song.mp3",
        "music_info": {"title": "Song", "author": "Auth", "cover": ""},
        "author": {"nickname": "Nick", "unique_id": "nick"},
    }

    async def scenario():
        hold1 = bot._media_download_slot()
        await hold1.__aenter__()
        hold2 = bot._media_download_slot()
        await hold2.__aenter__()
        try:
            task = asyncio.create_task(lumen_tiktok_flow._send_tiktok_music(
                None, media, incoming, "Auth", {}))
            await asyncio.sleep(0.01)
            assert downloads == []
            stop[0] = True
            await hold1.__aexit__(None, None, None)
            await task
        finally:
            await hold2.__aexit__(None, None, None)

    try:
        asyncio.run(scenario())
    finally:
        lumen_chat_state.chat_state.pop(999935, None)
    assert downloads == []


def test_slideshow_deadline_before_send_does_not_upload(monkeypatch):
    # R5/N1: the deadline was checked only between top-level stages, so a download that
    # outlived the budget still triggered the upload.
    from lumen import streaming as lumen_streaming

    sent = []

    async def fake_download(session, url, headers=None, cap_bytes=None):
        await asyncio.sleep(0.3)
        return _photo_payload()

    class _Bot:
        async def send_photo(self, **kwargs):
            sent.append("photo")
            return SimpleNamespace()

        async def send_media_group(self, **kwargs):
            sent.append("group")
            return SimpleNamespace()

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _Bot())
    incoming = _FakeIncomingMessage(999805)
    incoming.message_id = 1
    token = lumen_streaming._MSG_DEADLINE.set(time.monotonic() + 0.2)
    try:
        with pytest.raises(lumen_tiktok.TikTokUserFacingError):
            asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
                None, {"images": ["http://x/0.jpg"]}, incoming, None, "author", {},
            ))
        assert sent == []
    finally:
        lumen_streaming._MSG_DEADLINE.reset(token)
        lumen_chat_state.chat_state.pop(999805, None)


def test_slideshow_send_timeout_is_clipped_to_the_message_budget(monkeypatch):
    # R5/N1: a size-derived 25-180 s upload budget must not outlive the message deadline.
    from lumen import streaming as lumen_streaming

    recorded = {}

    async def fake_tg_call(method, *args, **kwargs):
        recorded["call_timeout"] = kwargs.get("call_timeout")
        recorded["request_timeout"] = kwargs.get("request_timeout")
        return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return _photo_payload()

    async def fake_edit(*args, **kwargs):
        return True

    class _Bot:
        async def send_photo(self, **kwargs):
            return SimpleNamespace()

        async def send_media_group(self, **kwargs):
            return SimpleNamespace()

    monkeypatch.setattr(lumen_transport, "_tg_call", fake_tg_call)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _Bot())
    incoming = _FakeIncomingMessage(999806)
    incoming.message_id = 1
    token = lumen_streaming._MSG_DEADLINE.set(time.monotonic() + 5)
    try:
        asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, {"images": ["http://x/0.jpg"]}, incoming, None, "author", {},
        ))
    finally:
        lumen_streaming._MSG_DEADLINE.reset(token)
        lumen_chat_state.chat_state.pop(999806, None)
    assert recorded.get("call_timeout") is not None
    assert 0 < recorded["call_timeout"] <= 5.0, recorded
    # N2: the same budget must reach aiogram as the per-request HTTP timeout, otherwise the
    # session's fixed 30 s total cuts the upload and it is reported as unknown.
    assert isinstance(recorded.get("request_timeout"), int), recorded
    assert recorded["request_timeout"] >= recorded["call_timeout"], recorded


def test_handle_tiktok_metadata_stage_is_bounded_by_the_message_budget(monkeypatch):
    # R5/N1: in-flight resolution/metadata work ignored an almost expired budget.
    from lumen import streaming as lumen_streaming
    from lumen import tiktok_flow as lumen_tiktok_flow

    downloads = []

    async def slow_metadata(*args, **kwargs):
        await asyncio.sleep(3)

    async def fake_download(*args, **kwargs):
        downloads.append(1)

    class _Session:
        def get(self, *args, **kwargs):
            raise AssertionError("metadata is patched")

    async def fake_get_http_session():
        return _Session()

    monkeypatch.setattr(lumen_transport, "_get_http_session", fake_get_http_session)
    monkeypatch.setattr(lumen_tiktok_flow, "_fetch_tikwm_media_data_with_proxy_fallback", slow_metadata)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    incoming = _FakeIncomingMessage(999807)
    incoming.message_id = 1
    token = lumen_streaming._MSG_DEADLINE.set(time.monotonic() + 0.2)
    started = time.monotonic()
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://www.tiktok.com/@test/video/123"))
        elapsed = time.monotonic() - started
        shown = [text for msg in incoming.sent for text, _ in msg.edits]
        assert elapsed < 1.5, elapsed
        assert downloads == []
        assert shown and shown[0] == lumen_chat_state._t(999807, "tiktok_generic_fail")
    finally:
        lumen_streaming._MSG_DEADLINE.reset(token)
        lumen_chat_state.chat_state.pop(999807, None)


def test_slideshow_retries_a_slide_once_with_a_larger_effective_cap(monkeypatch):
    # R1/F1: the retry must happen when the effective cap can grow and the slide fits.
    caps_by_url = {}

    async def fake_download(session, url, headers=None, cap_bytes=None):
        caps_by_url.setdefault(url, []).append(cap_bytes)
        await asyncio.sleep(0.02 if url.endswith("0.jpg") else 0)
        payload = _photo_payload(size=300)
        if cap_bytes is not None and cap_bytes < len(payload):
            return lumen_tiktok._DownloadResult(b"", "too_big")
        return payload

    async def fake_edit(*args, **kwargs):
        return True

    _set_slideshow_budget(monkeypatch, 1000)
    monkeypatch.setattr(lumen_tiktok, "TIKTOK_DOWNLOAD_MAX_BYTES", 750)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    recorder = _RecordingMediaBot()
    monkeypatch.setattr(APP, "bot", recorder)
    incoming = _FakeIncomingMessage(999808)
    incoming.message_id = 1
    media_data = {"images": ["http://x/0.jpg", "http://x/1.jpg"]}
    try:
        result = asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        ))
    finally:
        lumen_chat_state.chat_state.pop(999808, None)
    delivered = [item for group in recorder.groups for item in group] + recorder.singles
    assert result is True
    assert len(delivered) == 2, caps_by_url
    squeezed = caps_by_url["http://x/1.jpg"]
    assert len(squeezed) == 2, squeezed
    assert squeezed[1] > squeezed[0], squeezed


def test_slideshow_does_not_retry_a_slide_at_the_video_cap(monkeypatch):
    # R1/F1: a >50 MB video slide is at the ceiling; a larger reservation cannot help,
    # so a second 50 MB download is pure waste.
    caps = []
    probes = []

    video = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"0" * 600

    async def fake_download(session, url, headers=None, cap_bytes=None):
        caps.append(cap_bytes)
        if cap_bytes is not None and cap_bytes < len(video):
            return lumen_tiktok._DownloadResult(b"", "too_big")
        return video

    async def fake_probe(item_bytes):
        probes.append(len(item_bytes))
        return 0, 0, 0, None

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_tiktok_flow, "_TG_VIDEO_MAX_BYTES", 500)
    _set_slideshow_budget(monkeypatch, 10 ** 6)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_probe_and_thumbnail_from_bytes", fake_probe)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _RecordingMediaBot())
    incoming = _FakeIncomingMessage(999809)
    incoming.message_id = 1
    try:
        with pytest.raises(lumen_tiktok.TikTokUserFacingError):
            asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
                None, {"images": ["http://x/0.jpg"]}, incoming, None, "author", {},
            ))
    finally:
        lumen_chat_state.chat_state.pop(999809, None)
    assert caps == [500], caps
    assert probes == []


def test_slideshow_skips_over_cap_video_before_probing_even_if_the_fake_lies(monkeypatch):
    # F12: the pre-probe guard must work for a body above the video cap (a fake that
    # ignores cap_bytes emulates a future cap or a stubbed download).
    probes = []

    video = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"0" * 600

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return video  # ignores the cap on purpose

    async def fake_probe(item_bytes):
        probes.append(len(item_bytes))
        return 0, 0, 0, None

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_tiktok_flow, "_TG_VIDEO_MAX_BYTES", 500)
    _set_slideshow_budget(monkeypatch, 10 ** 6)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_probe_and_thumbnail_from_bytes", fake_probe)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    recorder = _RecordingMediaBot()
    monkeypatch.setattr(APP, "bot", recorder)
    incoming = _FakeIncomingMessage(999810)
    incoming.message_id = 1
    try:
        with pytest.raises(lumen_tiktok.TikTokUserFacingError):
            asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
                None, {"images": ["http://x/0.jpg"]}, incoming, None, "author", {},
            ))
    finally:
        lumen_chat_state.chat_state.pop(999810, None)
    assert probes == []
    assert recorder.groups == [] and recorder.singles == []


def test_slideshow_real_media_slot_caps_parallel_downloads(monkeypatch):
    # F6: production parallelism is min(slide cap, MEDIA_GLOBAL_CONCURRENCY) = 2, and the
    # shared media slot must enforce it with the real slot in place.
    active = 0
    peak = 0
    lock = asyncio.Lock()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        nonlocal active, peak
        async with lock:
            active += 1
            peak = max(peak, active)
        await asyncio.sleep(0.02)
        async with lock:
            active -= 1
        return _photo_payload()

    async def fake_edit(*args, **kwargs):
        return True

    _set_slideshow_budget(monkeypatch, 200 * 1024 * 1024)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _RecordingMediaBot())
    incoming = _FakeIncomingMessage(999811)
    incoming.message_id = 1
    media_data = {"images": [f"http://x/{i}.jpg" for i in range(5)]}
    try:
        asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, media_data, incoming, None, "author", {},
        ))
    finally:
        lumen_chat_state.chat_state.pop(999811, None)
    assert peak == min(bot.TIKTOK_SLIDE_DOWNLOAD_CONCURRENCY, bot.MEDIA_GLOBAL_CONCURRENCY), peak


def test_tikwm_base_url_rejects_invalid_ports_and_keeps_paths():
    # R2/R9: the middleware reads parts.port; an accepted bad port broke the shared session.
    assert bot._normalize_tikwm_base_url("https://proxy.example.com:99999") == ""
    assert bot._normalize_tikwm_base_url("https://proxy.example.com:abc") == ""
    assert bot._normalize_tikwm_base_url("https://proxy.example.com:8443/api") == "https://proxy.example.com:8443/api"
    assert bot._normalize_tikwm_base_url("https://proxy.example.com/fetch/www.tikwm.com") == "https://proxy.example.com/fetch/www.tikwm.com"
    # A torn or scheme-only paste must not become "https://http:"; port 0 would never match
    # the middleware scope (it maps 0 to 443), so the proxy secret would silently not be sent.
    assert bot._normalize_tikwm_base_url("http://") == ""
    assert bot._normalize_tikwm_base_url("https://") == ""
    assert bot._normalize_tikwm_base_url("http:/proxy.example.com") == ""
    assert bot._normalize_tikwm_base_url("http:/proxy.example.com:8443") == ""
    assert bot._normalize_tikwm_base_url("https:/proxy.example.com:8443") == ""
    assert bot._normalize_tikwm_base_url("https//proxy.example.com") == ""
    assert bot._normalize_tikwm_base_url("https://proxy.example.com:0") == ""
    assert bot._normalize_tikwm_base_url("https://proxy.example.com/?") == ""
    assert bot._normalize_tikwm_base_url("https://proxy.example.com/#") == ""
    # A second scheme, a backslash, a percent/dot-segment path, IDN and an IPv6 zone all
    # normalize differently in yarl than in the middleware, so the secret would not be sent.
    assert bot._normalize_tikwm_base_url("http://https://proxy.example.com") == ""
    assert bot._normalize_tikwm_base_url("https://https//relay.example.com") == ""
    assert bot._normalize_tikwm_base_url("https://proxy.example.com\\api") == ""
    assert bot._normalize_tikwm_base_url("https://proxy.example.com/a%20b") == ""
    assert bot._normalize_tikwm_base_url("https://proxy.example.com/a/../b") == ""
    assert bot._normalize_tikwm_base_url("https://xn--80ak6aa92e.com") == ""
    assert bot._normalize_tikwm_base_url("https://[fe80::1%25eth0]") == ""
    # A scheme-less host with a port (and an optional base path) is still accepted.
    assert bot._normalize_tikwm_base_url("proxy.example.com:8443") == "https://proxy.example.com:8443"
    assert bot._normalize_tikwm_base_url("proxy.example.com:8443/base") == "https://proxy.example.com:8443/base"


def test_tikwm_invalid_env_value_is_not_echoed(monkeypatch, caplog):
    # The startup warning must not print the rejected value: a pasted secret is not a URL and
    # _safe_proxy_host would return it verbatim.
    import logging

    monkeypatch.setenv("TIKWM_API_BASE_URL", "hf_SECRET:TOKEN")
    with caplog.at_level(logging.WARNING, logger="bot"):
        assert bot._tikwm_base_urls_from_env("TIKWM_API_BASE_URL") == []
    assert "hf_SECRET:TOKEN" not in caplog.text
    assert "TIKWM_API_BASE_URL" in caplog.text


def test_invalid_primary_with_a_valid_fallback_is_used(monkeypatch):
    # R3: an invalid primary used to drop every fallback and silently go direct.
    _set_tikwm_bases(monkeypatch, "ftp://broken", ["https://ok.example/api"])
    assert bot._tikwm_proxy_candidates() == ["https://ok.example/api"]


def test_shared_http_session_survives_a_bad_port_primary(monkeypatch):
    from lumen import config as lumen_config

    old_session = APP.http_session
    _set_tikwm_bases(monkeypatch, "https://proxy.example.com:99999", ["https://ok.example/api"])
    monkeypatch.setattr(lumen_config, "LUMEN_PROXY_SECRET", "s" * 32)
    APP.http_session = None
    try:
        session = asyncio.run(lumen_transport._get_http_session())
        assert session is not None and not session.closed
        asyncio.run(session.close())
    finally:
        APP.http_session = old_session


def test_dsp_404_does_not_cache_the_sound_for_another_video(monkeypatch):
    # R4/N4: a 404 page cached None for the sound id, so another video with the same
    # sound never fetched DSP metadata. Only a valid hydration page may cache None.
    import lumen.tiktok as lt

    page = (
        '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
        '{"music":{"tt2dsp":{"tt_to_dsp_song_infos":[{"SongId":"1651938613"}]}}}'
        '</script>'
    )
    lookup = '{"resultCount":1,"results":[{"trackName":"T","artistName":"A","artworkUrl100":""}]}'
    page_requests = []

    class _Resp:
        def __init__(self, status, body=""):
            self.status = status
            self.headers = {}
            body_bytes = body.encode("utf-8")

            class _Content:
                async def iter_chunked(self, n):
                    yield body_bytes

            self.content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _Session:
        def get(self, url, **kwargs):
            if "itunes.apple.com" in url:
                return _Resp(200, lookup)
            page_requests.append(url)
            if "/video/1" in url:
                return _Resp(404)
            return _Resp(200, page)

    original_cache = dict(lt._DSP_TRACK_CACHE)
    original_disabled = lt._DSP_DISABLED_UNTIL
    lt._DSP_TRACK_CACHE.clear()
    lt._DSP_DISABLED_UNTIL = 0.0
    try:
        first = {"id": "1", "author": {"unique_id": "u"}, "music_info": {"id": "111"}}
        second = {"id": "2", "author": {"unique_id": "u"}, "music_info": {"id": "111"}}
        assert asyncio.run(lt._fetch_dsp_track_metadata(_Session(), first)) is None
        assert "111" not in lt._DSP_TRACK_CACHE
        track = asyncio.run(lt._fetch_dsp_track_metadata(_Session(), second))
        assert track and track["title"] == "T"
    finally:
        lt._DSP_TRACK_CACHE.clear()
        lt._DSP_TRACK_CACHE.update(original_cache)
        lt._DSP_DISABLED_UNTIL = original_disabled


# NF1, NF2, NF3, NF4


def test_slideshow_unknown_delivery_uses_the_dedicated_text_and_never_resends(monkeypatch):
    # NF1/R6: the slideshow unknown path raised a generic RuntimeError, so handle_tiktok
    # showed "couldn't download ... retry" even though the group may already be delivered.
    from lumen import limits as lumen_limits

    attempts = []

    class _SlowBot:
        async def send_photo(self, **kwargs):
            attempts.append(1)
            await asyncio.sleep(0.25)
            return SimpleNamespace()

        async def send_media_group(self, **kwargs):
            attempts.append(1)
            await asyncio.sleep(0.25)
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return _photo_payload()

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_limits, "TELEGRAM_MEDIA_TIMEOUT", 0.02)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _SlowBot())
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", lumen_telegram_transport._TelegramProxyCircuitBreaker(
        cooldown_sec=20.0, trip_threshold=5,
    ))
    incoming = _FakeIncomingMessage(999901)
    incoming.message_id = 1
    try:
        with pytest.raises(lumen_tiktok.TikTokUserFacingError) as caught:
            asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
                None, {"images": ["http://x/0.jpg"]}, incoming, None, "author", {},
            ))
        assert str(caught.value) == lumen_chat_state._t(999901, "tiktok_delivery_unconfirmed")
    finally:
        lumen_chat_state.chat_state.pop(999901, None)
    assert attempts == [1]


def test_handle_tiktok_unknown_slideshow_shows_the_dedicated_text(monkeypatch):
    # NF1 end to end: handle_tiktok must surface the dedicated text, not the generic one.
    from lumen import limits as lumen_limits

    attempts = []

    class _SlowBot:
        async def send_photo(self, **kwargs):
            attempts.append(1)
            await asyncio.sleep(0.25)
            return SimpleNamespace()

        async def send_media_group(self, **kwargs):
            attempts.append(1)
            await asyncio.sleep(0.25)
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return _photo_payload()

    session = _FakeTikTokSession({"code": 0, "data": {"images": ["https://tikwm.com/s0.jpg"], "author": {"nickname": "N"}}})

    async def fake_get_http_session():
        return session

    monkeypatch.setattr(lumen_limits, "TELEGRAM_MEDIA_TIMEOUT", 0.02)
    monkeypatch.setattr(lumen_transport, "_get_http_session", fake_get_http_session)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", lumen_telegram_transport._TelegramProxyCircuitBreaker(
        cooldown_sec=20.0, trip_threshold=5,
    ))
    monkeypatch.setattr(APP, "bot", _SlowBot())
    incoming = _FakeIncomingMessage(999902)
    incoming.message_id = 1
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://www.tiktok.com/@test/video/123"))
        shown = [text for msg in incoming.sent for text, _ in msg.edits]
        assert shown and shown[-1] == lumen_chat_state._t(999902, "tiktok_delivery_unconfirmed")
    finally:
        lumen_chat_state.chat_state.pop(999902, None)
    assert attempts == [1]


def test_slideshow_does_not_retry_when_the_declared_size_exceeds_the_video_cap(monkeypatch):
    # NF3/R1: a known 60-unit slide over the 50-unit ceiling must be attempted once, even
    # when the first reservation is only 40 (budget 115).
    caps = []

    async def fake_download(session, url, headers=None, cap_bytes=None):
        caps.append(cap_bytes)
        index = int(url.rsplit("/", 1)[-1].split(".")[0])
        await asyncio.sleep(0.02 if index == 0 else 0)
        if index == 0:
            return _photo_payload(size=5)
        return lumen_tiktok._DownloadResult(b"", "too_big", size_hint=60)

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_tiktok_flow, "_TG_VIDEO_MAX_BYTES", 50)
    monkeypatch.setattr(lumen_tiktok, "TIKTOK_DOWNLOAD_MAX_BYTES", 75)
    _set_slideshow_budget(monkeypatch, 115)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _RecordingMediaBot())
    incoming = _FakeIncomingMessage(999903)
    incoming.message_id = 1
    try:
        result = asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, {"images": ["http://x/0.jpg", "http://x/1.jpg"]}, incoming, None, "author", {},
        ))
    finally:
        lumen_chat_state.chat_state.pop(999903, None)
    assert result is True  # the small slide is still delivered; the big one is skipped
    assert caps == [50, 40], caps


def test_slideshow_budget_135_sixty_unit_slide_is_attempted_once(monkeypatch):
    # NF3/R1: the round-1 regression shape (budget 135, 5 + 60 units, cap 50): one attempt.
    caps_by_url = {}

    async def fake_download(session, url, headers=None, cap_bytes=None):
        caps_by_url.setdefault(url, []).append(cap_bytes)
        index = int(url.rsplit("/", 1)[-1].split(".")[0])
        await asyncio.sleep(0.02 if index == 0 else 0)
        if index == 0:
            return _photo_payload(size=5)
        return lumen_tiktok._DownloadResult(b"", "too_big", size_hint=60)

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_tiktok_flow, "_TG_VIDEO_MAX_BYTES", 50)
    monkeypatch.setattr(lumen_tiktok, "TIKTOK_DOWNLOAD_MAX_BYTES", 75)
    _set_slideshow_budget(monkeypatch, 135)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _RecordingMediaBot())
    incoming = _FakeIncomingMessage(999904)
    incoming.message_id = 1
    try:
        asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, {"images": ["http://x/0.jpg", "http://x/1.jpg"]}, incoming, None, "author", {},
        ))
    finally:
        lumen_chat_state.chat_state.pop(999904, None)
    assert len(caps_by_url["http://x/1.jpg"]) == 1, caps_by_url


def test_slideshow_unknown_size_keeps_one_retry(monkeypatch):
    # NF3/R1 accepted decision: with no declared size a squeezed first reservation may hide
    # a 45-unit slide under a 50-unit ceiling, so exactly one retry is kept.
    caps_by_url = {}

    async def fake_download(session, url, headers=None, cap_bytes=None):
        caps_by_url.setdefault(url, []).append(cap_bytes)
        index = int(url.rsplit("/", 1)[-1].split(".")[0])
        await asyncio.sleep(0.02 if index == 0 else 0)
        if index == 0:
            return _photo_payload(size=5)
        return lumen_tiktok._DownloadResult(b"", "too_big")

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(lumen_tiktok_flow, "_TG_VIDEO_MAX_BYTES", 50)
    monkeypatch.setattr(lumen_tiktok, "TIKTOK_DOWNLOAD_MAX_BYTES", 75)
    _set_slideshow_budget(monkeypatch, 115)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _RecordingMediaBot())
    incoming = _FakeIncomingMessage(999905)
    incoming.message_id = 1
    try:
        asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
            None, {"images": ["http://x/0.jpg", "http://x/1.jpg"]}, incoming, None, "author", {},
        ))
    finally:
        lumen_chat_state.chat_state.pop(999905, None)
    assert caps_by_url["http://x/1.jpg"] == [40, 50], caps_by_url


def test_send_timeout_clips_exactly_and_aborts_below_the_epsilon(monkeypatch):
    # NF2/N1: the old floor turned a 0.3 s remainder into a 0.5 s send budget, and a
    # near-zero remainder still attempted a 0.5 s upload.
    from lumen import streaming as lumen_streaming

    monkeypatch.setattr(lumen_streaming, "_msg_remaining_sec", lambda: 0.3)
    assert lumen_tiktok_flow._tiktok_send_timeout_for(999906, 1024) == pytest.approx(0.3)
    monkeypatch.setattr(lumen_streaming, "_msg_remaining_sec", lambda: 0.01)
    with pytest.raises(lumen_tiktok.TikTokUserFacingError) as caught:
        lumen_tiktok_flow._check_tiktok_send(999906)
    assert str(caught.value) == lumen_chat_state._t(999906, "tiktok_generic_fail")
    lumen_chat_state.chat_state.pop(999906, None)


def test_slideshow_send_aborts_below_the_timeout_epsilon(monkeypatch):
    # NF2/N1: with ~0.01 s left no upload may start.
    from lumen import streaming as lumen_streaming

    sent = []

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return _photo_payload()

    async def fake_edit(*args, **kwargs):
        return True

    class _Bot:
        async def send_photo(self, **kwargs):
            sent.append(1)
            return SimpleNamespace()

    monkeypatch.setattr(lumen_streaming, "_msg_remaining_sec", lambda: 0.01)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _Bot())
    incoming = _FakeIncomingMessage(999907)
    incoming.message_id = 1
    try:
        with pytest.raises(lumen_tiktok.TikTokUserFacingError):
            asyncio.run(lumen_tiktok_flow._try_send_tiktok_slideshow(
                None, {"images": ["http://x/0.jpg"]}, incoming, None, "author", {},
            ))
        assert sent == []
    finally:
        lumen_chat_state.chat_state.pop(999907, None)


def test_music_retry_uses_the_same_temp_file_and_cleans_it(monkeypatch):
    # NF4/N3: both sends must see the same live temp file, and it must be gone afterwards.
    import os

    from aiogram.exceptions import TelegramBadRequest

    paths = []
    exists = []
    recorded = []

    class _AudioBot:
        def __init__(self):
            self.calls = 0

        async def send_audio(self, **kwargs):
            self.calls += 1
            recorded.append(kwargs)
            audio = kwargs["audio"]
            paths.append(getattr(audio, "path", None))
            exists.append(os.path.exists(getattr(audio, "path", "")) if getattr(audio, "path", None) else None)
            if self.calls == 1:
                raise TelegramBadRequest(method=SimpleNamespace(__qualname__="send_audio"), message="bad thumbnail")
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"fake-bytes"

    def fake_write(path, data, title, artist, cover):
        with open(path, "wb") as f:
            f.write(bytes(data))

    bot_obj = _AudioBot()
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok_flow, "_write_and_tag_mp3_sync", fake_write)
    monkeypatch.setattr(lumen_tiktok, "_write_mp3_tags", lambda *a, **k: None)
    monkeypatch.setattr(APP, "bot", bot_obj)
    incoming = _FakeIncomingMessage(999909)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    media = {
        "music": "https://example.com/song.mp3",
        "music_info": {"title": "Song", "author": "Auth", "cover": "https://example.com/cover.jpg"},
        "author": {"nickname": "Nick", "unique_id": "nick"},
    }
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media, incoming, "Auth", {}))
    finally:
        lumen_chat_state.chat_state.pop(999909, None)
    assert bot_obj.calls == 2
    assert paths[0] is not None and paths[0] == paths[1]
    assert exists == [True, True]
    assert not os.path.exists(paths[0])
    # Both audio sends (with and without the cover) must carry the per-request HTTP budget.
    assert len(recorded) == 2
    assert all(isinstance(kwargs.get("request_timeout"), int) for kwargs in recorded)
    assert all(kwargs["request_timeout"] >= 1 for kwargs in recorded)


def test_music_download_is_bounded_by_the_message_budget(monkeypatch):
    # N1: the main track download was the only TikTok download without the budget gate; the
    # shared session's 60 s total could hold the chat lock past the message deadline.
    from lumen import streaming as lumen_streaming

    cancelled = []

    async def slow_download(session, url, headers=None, cap_bytes=None):
        try:
            await asyncio.sleep(1.5)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return b"x" * 16

    class _AudioBot:
        async def send_audio(self, **kwargs):
            raise AssertionError("upload must not start after the deadline")

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", slow_download)
    monkeypatch.setattr(APP, "bot", _AudioBot())
    incoming = _FakeIncomingMessage(999930)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    media = {
        "music": "https://example.com/song.mp3",
        "music_info": {"title": "Song", "author": "Auth", "cover": ""},
        "author": {"nickname": "Nick", "unique_id": "nick"},
    }
    token = lumen_streaming._MSG_DEADLINE.set(time.monotonic() + 0.5)
    started = time.monotonic()
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media, incoming, "Auth", {}))
    finally:
        lumen_streaming._MSG_DEADLINE.reset(token)
        lumen_chat_state.chat_state.pop(999930, None)
    assert cancelled == [True]
    assert time.monotonic() - started < 1.2


def test_music_dsp_stage_is_bounded_and_stops_before_the_cover(monkeypatch):
    # N1: an unbounded await on the DSP task (and the cover fetch after it) could run past the
    # deadline. A bounded await cancels the queued metadata lookup and the cover is not started.
    from lumen import streaming as lumen_streaming

    events = {"cover": 0}

    async def slow_dsp(session, media_data):
        await asyncio.sleep(1.0)
        return {"title": "T", "artist": "A", "cover": "https://example.com/cover.jpg"}

    async def fake_download(session, url, headers=None, cap_bytes=None):
        if "cover" in url:
            events["cover"] += 1
        return b"x" * 16

    class _AudioBot:
        async def send_audio(self, **kwargs):
            raise AssertionError("no upload after the deadline")

    monkeypatch.setattr(lumen_tiktok_flow, "_fetch_dsp_track_metadata", slow_dsp)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(APP, "bot", _AudioBot())
    incoming = _FakeIncomingMessage(999932)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    media = {
        "music": "https://example.com/song.mp3",
        "music_info": {"title": "Song", "author": "Auth", "cover": "https://example.com/cover.jpg"},
        "author": {"nickname": "Nick", "unique_id": "nick"},
    }
    token = lumen_streaming._MSG_DEADLINE.set(time.monotonic() + 0.3)
    started = time.monotonic()
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media, incoming, "Auth", {}))
    finally:
        lumen_streaming._MSG_DEADLINE.reset(token)
        lumen_chat_state.chat_state.pop(999932, None)
    assert events["cover"] == 0
    assert time.monotonic() - started < 0.8


def test_music_probe_semaphore_wait_is_bounded_by_the_message_budget(monkeypatch):
    # N1: waiting for the shared probe slot was unbounded; a large slideshow can hold it.
    from lumen import streaming as lumen_streaming

    sem = asyncio.Semaphore(1)
    monkeypatch.setattr(bot, "_tiktok_probe_semaphore", sem)

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"x" * 16

    class _AudioBot:
        async def send_audio(self, **kwargs):
            raise AssertionError("no upload after the deadline")

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(APP, "bot", _AudioBot())
    incoming = _FakeIncomingMessage(999937)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    media = {
        "music": "https://example.com/song.mp3",
        "music_info": {"title": "Song", "author": "Auth", "cover": "https://example.com/cover.jpg"},
        "author": {"nickname": "Nick", "unique_id": "nick"},
    }

    async def scenario():
        await sem.acquire()

        async def release_later():
            await asyncio.sleep(1.0)
            sem.release()

        token = lumen_streaming._MSG_DEADLINE.set(time.monotonic() + 0.3)
        release = asyncio.create_task(release_later())
        started = time.monotonic()
        try:
            await lumen_tiktok_flow._send_tiktok_music(None, media, incoming, "Auth", {})
        finally:
            elapsed = time.monotonic() - started
            lumen_streaming._MSG_DEADLINE.reset(token)
            release.cancel()
            try:
                await release
            except asyncio.CancelledError:
                pass
        return elapsed

    try:
        elapsed = asyncio.run(scenario())
    finally:
        lumen_chat_state.chat_state.pop(999937, None)
    # With the bound the wait is cancelled at ~0.3 s; without it the semaphore is held for 1 s.
    assert elapsed < 0.6


def test_music_tagging_failure_sends_the_original_bytes_once(monkeypatch):
    # NF4/N3: when the tagged write fails, the untagged download is sent exactly once.
    sends = []

    class _AudioBot:
        async def send_audio(self, **kwargs):
            sends.append(kwargs["audio"])
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"original-bytes"

    def broken_tag(path, data, title, artist, cover):
        raise OSError("disk full")

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok_flow, "_write_and_tag_mp3_sync", broken_tag)
    monkeypatch.setattr(APP, "bot", _AudioBot())
    incoming = _FakeIncomingMessage(999910)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    media = {
        "music": "https://example.com/song.mp3",
        "music_info": {"title": "Song", "author": "Auth", "cover": ""},
        "author": {"nickname": "Nick", "unique_id": "nick"},
    }
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media, incoming, "Auth", {}))
    finally:
        lumen_chat_state.chat_state.pop(999910, None)
    assert len(sends) == 1
    assert isinstance(sends[0], lumen_tiktok_flow.BufferedInputFile)
    assert sends[0].data == b"original-bytes"


# NF2-R, NF2-D


def test_music_slow_tagging_worker_keeps_the_temp_dir_and_is_observed(monkeypatch):
    # NF2-R: tagging ran under wait_for(to_thread(...)), which cannot cancel the thread; on
    # budget expiry the temp dir was finalized under the still-running worker.
    import os

    from lumen import streaming as lumen_streaming

    state = {}

    def slow_tag(path, data, title, artist, cover):
        time.sleep(0.2)
        state["dir_alive"] = os.path.isdir(os.path.dirname(path))
        with open(path, "wb") as f:
            f.write(bytes(data))
        state["path"] = os.path.dirname(path)

    class _AudioBot:
        async def send_audio(self, **kwargs):
            state["sent"] = True
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"fake-bytes"

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok_flow, "_write_and_tag_mp3_sync", slow_tag)
    monkeypatch.setattr(lumen_tiktok, "_write_mp3_tags", lambda *a, **k: None)
    monkeypatch.setattr(APP, "bot", _AudioBot())
    incoming = _FakeIncomingMessage(999920)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    media = {
        "music": "https://example.com/song.mp3",
        "music_info": {"title": "Song", "author": "Auth", "cover": ""},
        "author": {"nickname": "Nick", "unique_id": "nick"},
    }
    token = lumen_streaming._MSG_DEADLINE.set(time.monotonic() + 0.1)
    try:
        asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media, incoming, "Auth", {}))
    finally:
        lumen_streaming._MSG_DEADLINE.reset(token)
        lumen_chat_state.chat_state.pop(999920, None)
    # The worker must finish against a live directory, the upload must not start, and the
    # directory must be cleaned only afterwards.
    assert state.get("dir_alive") is True, state
    assert state.get("sent") is None
    assert state.get("path") and not os.path.exists(state["path"])


def test_music_slow_tagging_failure_is_observed_and_falls_back(monkeypatch, caplog):
    # NF2-R: a worker exception must be awaited/observed, not left to the finalizer.
    import logging

    state = {}

    def slow_fail(path, data, title, artist, cover):
        time.sleep(0.15)
        raise OSError("disk full")

    class _AudioBot:
        async def send_audio(self, **kwargs):
            state["audio"] = kwargs["audio"]
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return b"original-bytes"

    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok_flow, "_write_and_tag_mp3_sync", slow_fail)
    monkeypatch.setattr(APP, "bot", _AudioBot())
    incoming = _FakeIncomingMessage(999921)
    incoming.message_id = 1
    incoming.from_user = SimpleNamespace(language_code="ru")
    media = {
        "music": "https://example.com/song.mp3",
        "music_info": {"title": "Song", "author": "Auth", "cover": ""},
        "author": {"nickname": "Nick", "unique_id": "nick"},
    }
    try:
        with caplog.at_level(logging.WARNING, logger="bot"):
            asyncio.run(lumen_tiktok_flow._send_tiktok_music(None, media, incoming, "Auth", {}))
    finally:
        lumen_chat_state.chat_state.pop(999921, None)
    assert isinstance(state.get("audio"), lumen_tiktok_flow.BufferedInputFile)
    assert state["audio"].data == b"original-bytes"
    assert "failed to write embedded tags to MP3" in caplog.text


def test_handle_tiktok_unknown_media_group_shows_the_dedicated_text(monkeypatch):
    # NF2-D: the group send path (>=2 slides) had no end-to-end unknown test.
    import json
    from lumen import limits as lumen_limits

    attempts = []
    group_kwargs = []

    class _DecodeFailingBot:
        async def send_media_group(self, **kwargs):
            attempts.append(1)
            group_kwargs.append(kwargs)
            raise json.JSONDecodeError("Expecting value", "<html>", 0)

        async def send_photo(self, **kwargs):
            attempts.append(1)
            return SimpleNamespace()

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return _photo_payload()

    session = _FakeTikTokSession({"code": 0, "data": {
        "images": ["https://tikwm.com/s0.jpg", "https://tikwm.com/s1.jpg"],
        "author": {"nickname": "N"},
    }})

    async def fake_get_http_session():
        return session

    monkeypatch.setattr(lumen_limits, "TELEGRAM_MEDIA_TIMEOUT", 2.0)
    monkeypatch.setattr(lumen_transport, "_get_http_session", fake_get_http_session)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", lumen_telegram_transport._TelegramProxyCircuitBreaker(
        cooldown_sec=20.0, trip_threshold=5,
    ))
    monkeypatch.setattr(APP, "bot", _DecodeFailingBot())
    incoming = _FakeIncomingMessage(999922)
    incoming.message_id = 1
    try:
        asyncio.run(lumen_tiktok_flow.handle_tiktok(incoming, "https://www.tiktok.com/@test/video/123"))
        shown = [text for msg in incoming.sent for text, _ in msg.edits]
        assert shown and shown[-1] == lumen_chat_state._t(999922, "tiktok_delivery_unconfirmed")
    finally:
        lumen_chat_state.chat_state.pop(999922, None)
    assert attempts == [1]
    # The media-group send must carry the per-request HTTP budget (largest payload path).
    assert isinstance(group_kwargs[0].get("request_timeout"), int)
    assert group_kwargs[0]["request_timeout"] >= 1

def test_slideshow_probe_is_bounded_by_message_budget(monkeypatch):
    from lumen import streaming as lumen_streaming

    video = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"0" * 600
    probe_started = []

    async def fake_download(session, url, headers=None, cap_bytes=None):
        return video

    async def slow_probe(item_bytes):
        probe_started.append(time.monotonic())
        await asyncio.sleep(2.0)
        return 0, 0, 0, None

    async def fake_edit(*args, **kwargs):
        return True

    _set_slideshow_budget(monkeypatch, 10 ** 6)
    monkeypatch.setattr(lumen_tiktok, "_download_url_bin", fake_download)
    monkeypatch.setattr(lumen_tiktok, "_probe_and_thumbnail_from_bytes", slow_probe)
    monkeypatch.setattr(lumen_rich, "_edit_message_quietly", fake_edit)
    monkeypatch.setattr(lumen_rich, "_delete_message_quietly", fake_edit)
    monkeypatch.setattr(APP, "bot", _RecordingMediaBot())
    incoming = _FakeIncomingMessage(999812)
    incoming.message_id = 1
    elapsed = {}

    async def scenario():
        token = lumen_streaming._MSG_DEADLINE.set(time.monotonic() + 0.3)
        started = time.monotonic()
        try:
            try:
                await lumen_tiktok_flow._try_send_tiktok_slideshow(
                    None, {"images": ["http://x/0.jpg"]}, incoming, None, "author", {},
                )
            except lumen_tiktok.TikTokUserFacingError:
                pass
        finally:
            elapsed["sec"] = time.monotonic() - started
            lumen_streaming._MSG_DEADLINE.reset(token)
        return elapsed["sec"]

    try:
        asyncio.run(scenario())
    finally:
        lumen_chat_state.chat_state.pop(999812, None)
    assert probe_started
    assert elapsed["sec"] < 1.0, elapsed
