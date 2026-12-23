"""lumen/media.py contains pure media utilities: MIME types, file_id, file suffixes,
a media source from a message, and prompt text for an attachment without a caption.

The network part deliberately stays in lumen/media_flow.py
(_download_telegram_file_bytes, _fetch_media, _save_media_to_history): it depends
on the runtime, and moving it would cause a circular import or require passing
half of bot.py as parameters.
"""

from __future__ import annotations

import mimetypes
import re
from pathlib import Path
from typing import Any

# Animated Telegram stickers are Lottie: gzip data with a JSON animation, not an
# image. It cannot be analyzed by any model, and attaching it ends the turn with
# an "unsupported attachment" reply (audit 16.12.2026).
TGSTICKER_MIME = "application/x-tgsticker"

def _is_gemini_supported_mime(mime: str) -> bool:
    m = mime.lower()
    if m in ("image/png", "image/jpeg", "image/webp", "image/heic", "image/heif", "image/gif"):
        return True
    if m in ("audio/mp3", "audio/wav", "audio/ogg", "audio/aac", "audio/flac", "audio/mp4", "audio/m4a", "audio/mpeg", "audio/x-m4a"):
        return True
    if m in ("video/mp4", "video/mpeg", "video/mov", "video/avi", "video/flv", "video/mpg", "video/webm", "video/wmv", "video/quicktime"):
        return True
    if m in (
        "application/pdf",
        "text/plain",
        "text/html",
        "text/css",
        "text/javascript",
        "application/x-javascript",
        "text/csv",
        "text/markdown",
        "text/xml",
        "application/xml",
        "application/json",
        "text/x-python",
        "application/x-python-code"
    ):
        return True
    return False

def _sanitize_mime_type(file_path: str | None, mime: str | None, default_fallback: str = "application/octet-stream") -> str:
    # guess_type misreports differently on Linux/Windows; canonicalize known variants.
    canonical = {
        "video/x-msvideo": "video/avi",
        "video/x-m4v": "video/mp4",
        # Forms the OS MIME table returns for types Gemini supports: without the
        # mapping the support check rejected a WAV or a JPEG that arrived as x-wav/jpg.
        "audio/x-wav": "audio/wav",
        "audio/wave": "audio/wav",
        "image/jpg": "image/jpeg",
    }
    # Parameters ("; codecs=opus", "; charset=utf-8") are not part of the type the
    # model accepts, and the exact-string support check rejected them.
    m = (mime or "").split(";", 1)[0].strip().lower()
    if not m or m in ("application/octet-stream", "binary/oct-stream", "application/x-binary", "octet/stream"):
        if file_path:
             guessed, _ = mimetypes.guess_type(file_path)
             if guessed:
                 return canonical.get(guessed.lower(), guessed.lower())
        if file_path:
            ext = Path(file_path).suffix.lower()
            ext_map = {
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".png": "image/png",
                ".webp": "image/webp",
                ".gif": "image/gif",
                ".heic": "image/heic",
                ".heif": "image/heif",
                ".mp4": "video/mp4",
                ".mov": "video/quicktime",
                # .m4v/.avi are supported by Gemini; otherwise sanitize returned a MIME type that it then rejected itself.
                ".m4v": "video/mp4",
                ".avi": "video/avi",
                ".mp3": "audio/mpeg",
                ".ogg": "audio/ogg",
                ".oga": "audio/ogg",
                ".opus": "audio/ogg",
                ".m4a": "audio/mp4",
                ".wav": "audio/wav",
                ".pdf": "application/pdf",
                ".txt": "text/plain",
                ".csv": "text/csv",
                ".json": "application/json",
                ".html": "text/html",
                ".htm": "text/html",
                ".xml": "text/xml",
                ".md": "text/markdown",
                ".py": "text/x-python",
                ".js": "text/javascript",
                ".css": "text/css"
            }
            if ext in ext_map:
                return ext_map[ext]
        return default_fallback
    if "voice" in m or m == "audio/ogg":
        return "audio/ogg"
    if m == "video/quicktime":
        return "video/quicktime"
    return canonical.get(m, m)

def _media_file_id_and_mime(source: Any) -> tuple[str, str, str]:
    file_id, mime, filename = "", "", ""
    if source is None:
        return file_id, mime, filename
    for key in ("file_id", "id"):
        v = getattr(source, key, None) if not isinstance(source, dict) else source.get(key)
        if isinstance(v, str) and v.strip():
            file_id = v.strip()
            break
    mt = getattr(source, "mime_type", None) if not isinstance(source, dict) else source.get("mime_type")
    if isinstance(mt, str):
         mime = mt.strip()
    nm = getattr(source, "file_name", None) if not isinstance(source, dict) else source.get("file_name")
    if isinstance(nm, str):
         filename = nm.strip()

    class_name = type(source).__name__
    if not mime:
        if class_name == "PhotoSize":
            mime = "image/jpeg"
        elif class_name == "Sticker":
            is_video = getattr(source, "is_video", False) if not isinstance(source, dict) else source.get("is_video")
            is_animated = getattr(source, "is_animated", False) if not isinstance(source, dict) else source.get("is_animated")
            if is_video:
                mime = "video/webm"
            elif is_animated:
                # Lottie .tgs is gzip, not an image; do not pass it to vision as image/webp.
                mime = TGSTICKER_MIME
            else:
                mime = "image/webp"
        elif class_name == "Voice":
            mime = "audio/ogg"
        elif class_name == "VideoNote":
            mime = "video/mp4"
        elif class_name == "Animation":
            mime = "video/mp4"

    return file_id, mime, filename

def _mime_suffix(mime: str, filename: str = "") -> str:
    if filename:
        suffix = Path(filename).suffix
        if suffix:
             return suffix
    # Do not allow a foreign subtype in the tmp filename ("image/../../x" produced a strange
    # path): only [a-z0-9], everything else gets a neutral .bin.
    def _safe_sub(sub: str, known: dict[str, str]) -> str:
        if sub in known:
            return known[sub]
        if re.fullmatch(r"[a-z0-9]+", sub):
            return f".{sub}"
        return ".bin"
    m = (mime or "").lower()
    if m.startswith("image/"):
        return _safe_sub(m.split("/", 1)[1], {"jpeg": ".jpg", "jpg": ".jpg", "png": ".png", "gif": ".gif", "webp": ".webp"})
    # Extension from content (AUD-E-005): ".mp3 for everything" was a lie.
    if m.startswith("audio/"):
        sub = m.split("/", 1)[1].split(";")[0].strip()
        return _safe_sub(sub, {
            "mpeg": ".mp3", "mp3": ".mp3", "ogg": ".ogg", "wav": ".wav",
            "x-wav": ".wav", "webm": ".webm", "mp4": ".m4a", "x-m4a": ".m4a",
            "aac": ".aac", "flac": ".flac", "opus": ".opus",
        })
    if m.startswith("video/"):
        sub = m.split("/", 1)[1].split(";")[0].strip()
        return _safe_sub(sub, {
            "mp4": ".mp4", "quicktime": ".mov", "x-msvideo": ".avi",
            "x-matroska": ".mkv", "webm": ".webm", "mpeg": ".mpg",
        })
    return ".bin"

def _msg_media_source(message: Any) -> Any | None:
    for attr in ("photo", "video", "animation", "video_note", "voice", "audio", "document", "sticker"):
        val = getattr(message, attr, None)
        if not val:
            continue
        if attr == "photo" and isinstance(val, list):
            return val[-1] if val else None
        return val
    return None

def _media_prompt_language_suffix(lang: str | None) -> str:
    """Instruction to answer in the chat's language: internal prompts are English;
    otherwise, an unlabeled model answered in Russian for all 24 other languages.
    Without an explicit language, there is no suffix — the system prompt decides."""
    if not lang:
        return ""
    try:
        from lumen.lang import LANG_NAMES, normalize_lang
        name = LANG_NAMES.get(normalize_lang(lang))
    except Exception:
        name = None
    return f" Answer in {name}." if name else ""

def _ensure_prompt_text(text: str | None, mime: str, lang: str | None = None) -> str:
    s = (text or "").strip()
    if s:
        return s
    m = mime.lower()
    suffix = _media_prompt_language_suffix(lang)
    if m == "image/gif" or "animation" in m:
        prompt = "Describe in detail what happens in this animation."
    elif m.startswith("image/"):
        prompt = "Describe in detail what is shown in this image."
    elif m.startswith("video/") or m == "video/quicktime":
        prompt = "Describe in detail what happens in this video."
    elif m.startswith("audio/") or m == "audio/ogg" or m == "audio/mpeg" or m == "audio/mp3" or "voice" in m:
        prompt = "Listen to this audio and describe in detail what is on it, or briefly summarise its content."
    else:
        prompt = "Analyse and describe in detail the contents of this attachment."
    return prompt + suffix

def _youtube_summary_prompt(lang: str | None = None) -> str:
    return "Retell in detail and describe the content of this YouTube video." + _media_prompt_language_suffix(lang)
