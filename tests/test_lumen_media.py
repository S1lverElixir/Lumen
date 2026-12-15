"""Pure media utilities in lumen/media.py: MIME handling, file_id extraction, attachment prompts.

The module does not depend on the bot runtime and is tested directly, without importing bot.py.
"""
import mimetypes
from types import SimpleNamespace

import pytest

from lumen import media as lumen_media


# _media_file_id_and_mime guesses a missing MIME type from the aiogram class name,
# so stand-ins only need the same name.
class PhotoSize(SimpleNamespace):
    pass


class Sticker(SimpleNamespace):
    pass


class Voice(SimpleNamespace):
    pass


class VideoNote(SimpleNamespace):
    pass


class Animation(SimpleNamespace):
    pass


def test_mime_suffix_rejects_hostile_subtype():
    # Audit A6-5: an unknown subtype went into the tmp filename as is.
    assert lumen_media._mime_suffix("image/../../x") == ".bin"
    assert lumen_media._mime_suffix("audio/x-unknown") == ".bin"
    assert lumen_media._mime_suffix("image/png") == ".png"
    assert lumen_media._mime_suffix("audio/mpeg") == ".mp3"


@pytest.mark.parametrize(("mime", "suffix"), [
    ("audio/ogg; codecs=opus", ".ogg"),  # parameters never leak into the file name
    ("audio/x-m4a", ".m4a"), ("audio/LAME", ".lame"), ("audio/x-unknown", ".bin"),
    ("video/quicktime", ".mov"), ("video/x-msvideo", ".avi"), ("video/x-matroska", ".mkv"),
    ("image/jpeg", ".jpg"), ("image/svg+xml", ".bin"), ("application/pdf", ".bin"), ("", ".bin"),
])
def test_mime_suffix_maps_known_subtypes_and_neutralizes_the_rest(mime, suffix):
    assert lumen_media._mime_suffix(mime) == suffix


def test_mime_suffix_keeps_the_document_extension():
    # Telegram reports application/octet-stream for many documents: the name is the only hint.
    assert lumen_media._mime_suffix("application/octet-stream", "report.pdf") == ".pdf"
    assert lumen_media._mime_suffix("image/jpeg", "photo.jpg") == ".jpg"


@pytest.mark.parametrize("mime", [
    "image/png", "image/jpeg", "image/webp", "image/heic", "image/heif", "image/gif",
    "audio/mpeg", "audio/ogg", "audio/wav", "audio/mp4", "audio/x-m4a", "audio/flac",
    "video/mp4", "video/quicktime", "video/webm", "video/avi",
    "application/pdf", "text/plain", "text/html", "text/csv", "application/json", "text/x-python",
])
def test_gemini_supported_mime_accepts_every_documented_type(mime):
    assert lumen_media._is_gemini_supported_mime(mime) is True
    assert lumen_media._is_gemini_supported_mime(mime.upper()) is True


@pytest.mark.parametrize("mime", [
    "application/zip", "application/x-rar-compressed", "application/octet-stream",
    "image/svg+xml", "image/tiff", "image/bmp", "audio/x-unknown", "video/x-unknown", "",
])
def test_gemini_supported_mime_rejects_the_rest(mime):
    assert lumen_media._is_gemini_supported_mime(mime) is False


def test_sanitize_mime_uses_builtin_map_without_system_guess(monkeypatch):
    # Audit A6-10: ext_map did not know .md/.py/.js/.css — on systems without them in
    # in the system table, files were sent as octet-stream.
    monkeypatch.setattr(mimetypes, "guess_type", lambda *args, **kwargs: (None, None))
    assert lumen_media._sanitize_mime_type("notes.md", None) == "text/markdown"
    assert lumen_media._sanitize_mime_type("x.py", None) == "text/x-python"
    assert lumen_media._sanitize_mime_type("x.js", None) == "text/javascript"
    assert lumen_media._sanitize_mime_type("x.css", None) == "text/css"


@pytest.mark.parametrize(("path", "expected"), [
    ("song.opus", "audio/ogg"), ("song.oga", "audio/ogg"), ("song.m4a", "audio/mp4"),
    ("clip.m4v", "video/mp4"), ("clip.avi", "video/avi"), ("page.htm", "text/html"),
    ("data.json", "application/json"), ("archive.zip", "application/octet-stream"),
])
def test_sanitize_mime_falls_back_to_the_extension(monkeypatch, path, expected):
    monkeypatch.setattr(mimetypes, "guess_type", lambda *args, **kwargs: (None, None))
    assert lumen_media._sanitize_mime_type(path, None) == expected


def test_sanitize_mime_canonicalizes_and_keeps_a_real_type(monkeypatch):
    monkeypatch.setattr(mimetypes, "guess_type", lambda *args, **kwargs: (None, None))
    assert lumen_media._sanitize_mime_type(None, "video/x-msvideo") == "video/avi"
    assert lumen_media._sanitize_mime_type(None, "video/x-m4v") == "video/mp4"
    assert lumen_media._sanitize_mime_type(None, "VIDEO/QUICKTIME") == "video/quicktime"
    assert lumen_media._sanitize_mime_type(None, "application/PDF") == "application/pdf"
    # Every "generic bytes" spelling, not only the official one.
    for generic in ("application/octet-stream", "binary/oct-stream", "application/x-binary", "octet/stream"):
        assert lumen_media._sanitize_mime_type("a.JPG", generic) == "image/jpeg"


def test_sanitize_mime_voice_and_last_resort(monkeypatch):
    monkeypatch.setattr(mimetypes, "guess_type", lambda *args, **kwargs: (None, None))
    # A Telegram voice note is OGG/Opus whatever the client reports.
    assert lumen_media._sanitize_mime_type(None, "audio/voice") == "audio/ogg"
    assert lumen_media._sanitize_mime_type(None, None) == "application/octet-stream"
    assert lumen_media._sanitize_mime_type("noext", None) == "application/octet-stream"
    assert lumen_media._sanitize_mime_type("noext", None, default_fallback="x/y") == "x/y"


def test_media_file_id_and_mime_reads_objects_and_dicts():
    assert lumen_media._media_file_id_and_mime(None) == ("", "", "")
    document = SimpleNamespace(file_id=" doc-1 ", mime_type=" application/pdf ", file_name=" a.pdf ")
    assert lumen_media._media_file_id_and_mime(document) == ("doc-1", "application/pdf", "a.pdf")
    # Types that carry no file_id fall back to `id`.
    assert lumen_media._media_file_id_and_mime({"id": " sticker-1 ", "file_name": "s.webp"}) == (
        "sticker-1", "", "s.webp",
    )
    assert lumen_media._media_file_id_and_mime({"file_id": "", "id": "alt"})[0] == "alt"


@pytest.mark.parametrize(("source", "mime"), [
    (PhotoSize(file_id="p"), "image/jpeg"),
    (Voice(file_id="v"), "audio/ogg"),
    (VideoNote(file_id="n"), "video/mp4"),
    (Animation(file_id="a"), "video/mp4"),
    # A sticker is a category marker: its bytes are never sent as an image.
    (Sticker(file_id="s"), "image/webp"),
    # An unknown type with no MIME type stays empty rather than guessed.
    (SimpleNamespace(file_id="u"), ""),
])
def test_media_file_id_and_mime_guesses_mime_from_the_aiogram_type(source, mime):
    assert lumen_media._media_file_id_and_mime(source)[1] == mime


def test_media_file_id_and_mime_never_overrides_a_reported_type():
    voice = Voice(file_id="v", mime_type="audio/mpeg")
    assert lumen_media._media_file_id_and_mime(voice)[1] == "audio/mpeg"


def test_msg_media_source_returns_the_first_attachment_and_the_largest_photo():
    sizes = [PhotoSize(file_id="small"), PhotoSize(file_id="large")]
    message = SimpleNamespace(photo=sizes, video=None, document=SimpleNamespace(file_id="d"))
    assert lumen_media._msg_media_source(message) is sizes[-1]
    message.photo = None
    assert lumen_media._msg_media_source(message) is message.document
    assert lumen_media._msg_media_source(SimpleNamespace(photo=None, video=None)) is None


@pytest.mark.parametrize(("mime", "fragment"), [
    ("image/gif", "this animation"), ("image/png", "this image"), ("video/mp4", "this video"),
    ("audio/ogg", "this audio"), ("application/pdf", "this attachment"),
])
def test_ensure_prompt_text_describes_captionless_media(mime, fragment):
    prompt = lumen_media._ensure_prompt_text(None, mime, "ru")
    assert fragment in prompt
    # Internal prompts are English; the answer language is a separate instruction
    # naming the language the way its speakers do.
    assert prompt.endswith(" Answer in Русский.")


def test_every_sanitized_attachment_type_is_accepted_by_gemini():
    # The two helpers must agree: AVI arrives as video/x-msvideo and is canonicalized
    # to video/avi before the support check, so the canonical form has to be supported.
    for raw in ("video/x-msvideo", "video/x-m4v", "audio/x-m4a", "audio/mp3", "video/mov"):
        canonical = lumen_media._sanitize_mime_type(None, raw)
        assert lumen_media._is_gemini_supported_mime(canonical) is True, (raw, canonical)


def test_ensure_prompt_text_keeps_the_caption_and_skips_an_unknown_language():
    assert lumen_media._ensure_prompt_text("  What is this? ", "image/png", "ru") == "What is this?"
    assert lumen_media._ensure_prompt_text("", "image/png") == "Describe in detail what is shown in this image."
    assert lumen_media._youtube_summary_prompt("de").endswith("Answer in Deutsch.")
    assert lumen_media._media_prompt_language_suffix(None) == ""
