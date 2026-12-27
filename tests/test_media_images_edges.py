"""Image parsing/provider branches plus media helpers and download fallbacks."""

import asyncio
import base64
import contextlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from lumen import images as img_mod
from lumen import limits as limits_mod
from lumen import media as media_mod
from lumen import media_flow as flow_mod


def test_image_dimensions_edge_formats_and_unsupported_headers():
    assert img_mod.image_dimensions(b"\xff\xd8\xff\xda" + b"\x00" * 20) is None
    assert img_mod.image_dimensions(b"\xff\xd8\xff\xd0\xff\xda" + b"\x00" * 20) is None
    assert img_mod.image_dimensions(b"\xff\xd8\xff\xe0\x00\x01" + b"\x00" * 20) is None

    vp8x = bytearray(30)
    vp8x[0:4] = b"RIFF"
    vp8x[8:12] = b"WEBP"
    vp8x[12:16] = b"VP8X"
    vp8x[24:27] = (9).to_bytes(3, "little")
    vp8x[27:30] = (19).to_bytes(3, "little")
    assert img_mod.image_dimensions(bytes(vp8x)) == (10, 20)

    vp8 = bytearray(30)
    vp8[0:4] = b"RIFF"
    vp8[8:12] = b"WEBP"
    vp8[12:16] = b"VP8 "
    vp8[26:28] = (10).to_bytes(2, "little")
    vp8[28:30] = (20).to_bytes(2, "little")
    assert img_mod.image_dimensions(bytes(vp8)) == (10, 20)

    vp8l = bytearray(30)
    vp8l[0:4] = b"RIFF"
    vp8l[8:12] = b"WEBP"
    vp8l[12:16] = b"VP8L"
    bits = (10 - 1) | ((20 - 1) << 14)
    vp8l[21:25] = bits.to_bytes(4, "little")
    assert img_mod.image_dimensions(bytes(vp8l)) == (10, 20)
    assert img_mod.image_dimensions(b"not-an-image") is None


def test_image_error_strings_and_retry_after_branches():
    joined = img_mod._error_strings({
        "errors": ["e1", {"code": 3, "message": "m1"}],
        "error": "e2",
        "message": "top",
        "messages": ["m2", {"message": "m3"}],
        "result": {"other": "short", "long": "x" * 200, "image": "ignored"},
    })
    assert "e1" in joined and "m1" in joined and "e2" in joined and "short" in joined
    assert "ignored" not in joined and "x" * 200 not in joined
    assert img_mod._error_strings({"result": "result-short"}) == "result-short"
    assert img_mod._error_strings(123) == ""

    assert img_mod._retry_after_sec(SimpleNamespace(headers={})) is None
    assert img_mod._retry_after_sec(SimpleNamespace(headers={"Retry-After": "nan"})) == 0.0
    assert img_mod._retry_after_sec(SimpleNamespace(headers={"Retry-After": "1e309"})) == 86400.0
    assert img_mod._retry_after_sec(SimpleNamespace(headers={"Retry-After": "not a date"})) is None
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime
    future = format_datetime(datetime.now(timezone.utc) + timedelta(days=1), usegmt=True)
    assert img_mod._retry_after_sec(SimpleNamespace(headers={"Retry-After": future})) > 0


def test_read_capped_image_invalid_length_and_encoded_prompt_cap(monkeypatch):
    class Content:
        def iter_chunked(self, n):
            async def gen():
                yield b"image"
            return gen()

    async def scenario():
        resp = SimpleNamespace(headers={"Content-Length": "bad"}, content=Content())
        assert await img_mod._read_capped_image(resp) == b"image"
    asyncio.run(scenario())

    monkeypatch.setattr(img_mod, "IMAGE_URL_ENCODED_MAX_CHARS", 2)
    assert img_mod._encoded_prompt("abc") == "ab"


def test_take_image_bytes_content_type_tag_and_size_for_reference():
    with pytest.raises(img_mod.ImageProviderError):
        img_mod._take_image_bytes(b"", "image/jpeg", "P")
    with pytest.raises(img_mod.ImageProviderError):
        img_mod._take_image_bytes(b"plain", "text/plain", "P")
    with pytest.raises(img_mod.ImageProviderError):
        img_mod._take_image_bytes(b"plain", "image/jpeg", "P")
    assert img_mod._take_image_bytes(b"\x89PNG", "text/plain", "P") == b"\x89PNG"

    assert img_mod._image_content_type(b"\x89PNG") == "image/png"
    assert img_mod._image_content_type(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"
    assert img_mod._image_content_type(b"\xff\xd8") == "image/jpeg"
    assert img_mod.size_for_reference(None) == (1024, 1024)
    assert img_mod.size_for_reference((0, 10)) == (1024, 1024)

    obj = object()
    assert img_mod._tag(obj, 500) is obj
    exc = RuntimeError("x")
    assert img_mod._tag(exc, True) is exc
    assert exc._lumen_http_status is None


def test_cloudflare_result_and_missing_configuration_branches(monkeypatch):
    with pytest.raises(img_mod.ImageProviderError):
        img_mod._cloudflare_image_result(200, None, ["not", "dict"])
    with pytest.raises(img_mod.ImageProviderError):
        img_mod._cloudflare_image_result(200, None, {"success": True, "result": {"image": "a"}})
    encoded = base64.b64encode(b"\x89PNGdata").decode()
    assert img_mod._cloudflare_image_result(200, None, {"success": True, "result": {"image": encoded}}) == b"\x89PNGdata"

    monkeypatch.setattr(img_mod, "cloudflare_configured", lambda: False)
    with pytest.raises(img_mod.ImageProviderError):
        asyncio.run(img_mod._cloudflare_edit_to_image(SimpleNamespace(), "p", b"ref"))
    monkeypatch.setattr(img_mod, "cloudflare_configured", lambda: True)
    with pytest.raises(img_mod.ImageProviderError):
        asyncio.run(img_mod._cloudflare_edit_to_image(SimpleNamespace(), "p", b""))


def test_cloudflare_request_oversized_body_raises_tagged_error(monkeypatch):
    class Resp:
        status = 200
        headers = {"Content-Length": str(img_mod.IMAGE_MAX_BYTES + 1)}
        content = SimpleNamespace()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class Session:
        def post(self, *args, **kwargs):
            return Resp()

    with pytest.raises(img_mod.ImageProviderError) as exc:
        asyncio.run(img_mod._cloudflare_request(Session(), "url", form=None, timeout_sec=1))
    assert exc.value._lumen_http_status == 200


def test_media_mime_helpers_and_prompt_text():
    for mime in ("image/png", "audio/ogg", "video/mp4", "application/pdf", "text/plain"):
        assert media_mod._is_gemini_supported_mime(mime) is True
    assert media_mod._is_gemini_supported_mime("application/x-weird") is False

    assert media_mod._mime_suffix("image/jpeg", "photo.jpg") == ".jpg"
    assert media_mod._mime_suffix("image/jpeg", "photo") == ".jpg"
    assert media_mod._mime_suffix("image/../../x") == ".bin"
    assert media_mod._mime_suffix("audio/x-wav") == ".wav"
    assert media_mod._mime_suffix("video/quicktime") == ".mov"
    assert media_mod._mime_suffix("text/plain") == ".bin"
    assert media_mod._sanitize_mime_type(None, "video/quicktime") == "video/quicktime"

    for class_name, expected in (
        ("PhotoSize", "image/jpeg"), ("Sticker", "image/webp"), ("Voice", "audio/ogg"),
        ("VideoNote", "video/mp4"), ("Animation", "video/mp4"),
    ):
        source = type(class_name, (), {})()
        assert media_mod._media_file_id_and_mime(source)[1] == expected
    assert media_mod._media_file_id_and_mime({"id": " f1 ", "mime_type": "image/png", "file_name": "a.png"}) == (
        "f1", "image/png", "a.png",
    )
    assert media_mod._media_file_id_and_mime(None) == ("", "", "")

    assert "Answer in" in media_mod._media_prompt_language_suffix("ru")
    assert media_mod._media_prompt_language_suffix(None) == ""
    monkeypatch_lang = __import__("lumen.lang", fromlist=["LANG_NAMES"])
    with patch.object(monkeypatch_lang, "LANG_NAMES", None):
        assert media_mod._media_prompt_language_suffix("ru") == ""
    assert media_mod._ensure_prompt_text("  hi  ", "image/png") == "hi"
    assert "attachment" in media_mod._ensure_prompt_text(None, "application/pdf")
    assert "audio" in media_mod._ensure_prompt_text(None, "audio/mpeg")
    assert "Answer in" in media_mod._ensure_prompt_text(None, "image/png", "ru")
    assert "YouTube" in media_mod._youtube_summary_prompt("en")


def test_media_flow_download_fallbacks_and_history(monkeypatch, caplog):
    class Content:
        def iter_chunked(self, n):
            async def gen():
                yield b"ab"
                yield b"cd"
            return gen()

    class Resp:
        status = 200
        headers = {"Content-Type": "image/jpeg; charset=x", "Content-Length": "bad"}
        content = Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def raise_for_status(self):
            return None

    class Session:
        def get(self, *args, **kwargs):
            return Resp()

    class Bot:
        calls = 0

        async def get_file(self, file_id):
            self.calls += 1
            if self.calls == 1:
                return SimpleNamespace(file_path="", file_size=None)
            return SimpleNamespace(file_path="files/a.jpg", file_size=None)

    async def get_session():
        return Session()

    @contextlib.asynccontextmanager
    async def slot(*args, **kwargs):
        yield

    async def no_sleep(sec):
        return None

    old_bot = __import__("lumen.app_context", fromlist=["APP"]).APP.bot
    import bot as bot_mod
    from lumen.app_context import APP
    from lumen import config as config_mod
    from lumen import transport_calls as tc

    APP.bot = Bot()
    original_slot = bot_mod._media_download_slot
    bot_mod._media_download_slot = slot
    monkeypatch.setattr(tc, "_get_telegram_session", get_session)
    monkeypatch.setattr(config_mod, "BOT_TOKEN", "secret-token")
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    try:
        data, mime = asyncio.run(flow_mod._download_telegram_file_bytes("f1", retries=1))
    finally:
        APP.bot = old_bot
        bot_mod._media_download_slot = original_slot
    assert data == b"abcd"
    assert mime == "image/jpeg"

    class TooBigFile:
        file_path = "files/a.jpg"
        file_size = limits_mod.TELEGRAM_DOWNLOAD_MAX_BYTES + 1

    class BigBot:
        async def get_file(self, file_id):
            return TooBigFile()

    APP.bot = BigBot()
    try:
        with pytest.raises(flow_mod._MediaTooLargeError):
            asyncio.run(flow_mod._download_telegram_file_bytes("f2", retries=0))
    finally:
        APP.bot = old_bot

    state = {"recent_media_ids": "broken"}
    flow_mod._save_media_to_history(SimpleNamespace(file_id="f1", mime_type="image/jpeg"), state, 5)
    assert isinstance(state["recent_media_ids"], dict)
    assert list(state["recent_media_ids"]["5"]) == [("f1", "image/jpeg")]

    async def fail_fetch(file_id, mime=None):
        raise RuntimeError("bad")

    monkeypatch.setattr(flow_mod, "_download_telegram_file_bytes", fail_fetch)
    assert asyncio.run(flow_mod._fetch_media("f1", "image/jpeg")) is None

    async def ok_fetch(file_id, mime=None):
        return b"data", "application/pdf"

    monkeypatch.setattr(flow_mod, "_download_telegram_file_bytes", ok_fetch)
    assert asyncio.run(flow_mod._fetch_media("f1", "")) == (b"data", "application/pdf")
