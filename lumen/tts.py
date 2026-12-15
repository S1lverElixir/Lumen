"""lumen/tts.py — TTS: Gemini TTS (the only branch since 05.11.2026: the Fish Audio mirror on OpenRouter was removed with the provider), plus pcm_to_wav.

Extracted from bot.py (tech-debt audit). External state (session, keys, client, quota, error classification) is not duplicated — it is passed as parameters and callbacks; bot.py keeps thin wrappers with the same names, and the interface and tests are unchanged.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import inspect
import logging
from typing import Any, Callable

from google.genai import types

log = logging.getLogger("bot")


class TtsNoAudioError(RuntimeError):
    """200 without audio: an exhausted provider response, not a code bug (review 30.11.2026, round 10)."""


class TtsContainerUnusableError(RuntimeError):
    """The returned container will not be accepted by Telegram as a voice message: sending is guaranteed to fail,
    so it is cheaper to fail here than to send a refusal to chat (round 10)."""


def pcm_to_wav(pcm_data: bytes, sample_rate: int = 24000, channels: int = 1, sample_width: int = 2) -> bytes:
    import wave
    # Trust only a real WAV header: WEBP/AVI also have a RIFF prefix.
    if pcm_data.startswith(b'RIFF') and pcm_data[8:12] == b'WAVE':
        return pcm_data
    wav_buf = io.BytesIO()
    with wave.open(wav_buf, 'wb') as wav_file:
         wav_file.setnchannels(channels)
         wav_file.setsampwidth(sample_width)
         wav_file.setframerate(sample_rate)
         wav_file.writeframes(pcm_data)
    return wav_buf.getvalue()


def _wav_payload_bytes(buf: bytes) -> int:
    """Return how many audio bytes are actually in the WAV: the data chunk size clipped to the end of the file.

    wave.open counts frames only from the header and ignores the body (round 11, TTS panel).
    """
    if len(buf) < 12 or buf[:4] != b"RIFF" or buf[8:12] != b"WAVE":
        return 0
    pos = 12
    while pos + 8 <= len(buf):
        size = int.from_bytes(buf[pos + 4:pos + 8], "little")
        if buf[pos:pos + 4] == b"data":
            return max(0, min(size, len(buf) - pos - 8))
        pos += 8 + size + (size & 1)
    return 0


def _looks_like_mp3(buf: bytes) -> bool:
    """MP3 starts with an ID3v2 tag or the frame sync word 0xFF E..; magic is more reliable than mime,
    which for some providers is just the default (round 11, TTS panel)."""
    if buf[:3] == b"ID3":
        return True
    # Two bytes are not enough: raw PCM starts with 0xFF E.. in about 0.05% of cases, and such a file
    # went to chat as an unreadable speech.mp3 (ffmpeg 9.0.2 measurement, round 13, TTS panel).
    # A full frame header is required: version and layer are not reserved, bitrate index is not
    # 0000/1111, sample rate is not 11.
    if len(buf) < 4 or buf[0] != 0xFF or (buf[1] & 0xE0) != 0xE0:
        return False
    # Round 15 (TTS panel + critic): sync requires bits7-5=111, so the previous version from
    # bits6-5 was identically 3, and the layer was not read from bits4-3. As a result, MPEG 2.5 (version=00)
    # was rejected as non-MP3, and layer bits were never checked: ADTS passed as MP3.
    version = (buf[1] >> 3) & 0x03
    layer = (buf[1] >> 1) & 0x03
    bitrate = (buf[2] >> 4) & 0x0F
    freq = (buf[2] >> 2) & 0x03
    return version != 0x01 and layer != 0 and bitrate not in (0x00, 0x0F) and freq != 0x03


def _tts_container_ext(buf: bytes) -> str | None:
    """Compressed container by magic bytes, or None: this is not a container but raw PCM
    that must be wrapped in WAV (round 13, TTS panel)."""
    if buf[:4] == b"OggS":
        return ".ogg"
    if buf[:4] == b"fLaC":
        return ".flac"
    if buf[4:8] == b"ftyp":
        return ".m4a"
    # ADTS AAC, after the header bits fix, no longer passes _looks_like_mp3 (ADTS layer bits
    # are 00 = reserved). The profile is bits7-6 of byte 2, value 11 is reserved; ffmpeg
    # writes AAC-LC profile 01, so the comparison must be against 0xC0 specifically (round 15, critic T1).
    if len(buf) >= 3 and buf[:2] in (b"\xff\xf1", b"\xff\xf9") and (buf[2] & 0xC0) != 0xC0:
        return ".aac"
    return None


def _tts_audio_from_response(resp: Any) -> tuple[bytes, str] | None:
    """Audio of one provider response as (pcm_bytes, mime_type), or None when the response
    carries no usable audio. None (not an exception) lets the model loop try the next model."""
    audio_bytes = None
    mime_type = "audio/mp3"
    # Interactions API: ready output_audio with base64 data.
    _out_audio = getattr(resp, "output_audio", None)
    if _out_audio is not None:
        audio_bytes = getattr(_out_audio, "data", None)
        mime_type = getattr(_out_audio, "mime_type", mime_type) or mime_type
    for candidate in ([] if audio_bytes else (getattr(resp, "candidates", []) or [])):
        content = getattr(candidate, "content", None)
        if not content:
            continue
        for part in (getattr(content, "parts", []) or []):
            inline_data = getattr(part, "inline_data", None)
            if not inline_data:
                continue
            audio_bytes = getattr(inline_data, "data", None)
            # Blob's mime_type is optional and actually equals None: the getattr default does not help,
            # and the calling code called mime_type.startswith (review 30.11.2026, panel 3).
            mime_type = getattr(inline_data, "mime_type", mime_type) or mime_type
            break
        if audio_bytes:
            break
    if not audio_bytes:
        return None
    if isinstance(audio_bytes, (bytes, bytearray)):
        pcm_bytes = bytes(audio_bytes)
    else:
        try:
            # The SDK returns bytes, not a base64 string: decoding raw bytes as base64
            # loses a third of the data (a click instead of speech).
            pcm_bytes = base64.b64decode(audio_bytes)
        except Exception:
            return None
    if not pcm_bytes:
        # The provider returned 200 with an empty or padding-filled field: from zero bytes
        # pcm_to_wav makes a valid 44-byte RIFF, and a silent
        # voice message went to chat instead of an error (review 30.11.2026, V4).
        return None
    if pcm_bytes[:4] == b"RIFF" and pcm_bytes[8:12] == b"WAVE":
        # A RIFF with no frames passes pcm_to_wav as a valid WAV: a silent, soundless
        # voice message instead of an error (review 30.11.2026, panel 3).
        import wave
        try:
            with wave.open(io.BytesIO(pcm_bytes)) as _wf:
                # Wave counts frames from the header, not from the actual body: a 44-byte
                # file with a frame of 2147483640 passes the "not zero" check and goes to chat
                # as a click instead of speech (round 10, TTS panel).
                _payload = _wav_payload_bytes(pcm_bytes)
                _declared = _wf.getnframes() * _wf.getsampwidth() * _wf.getnchannels()
                # Round 11 (TTS panel): len(pcm_bytes) is the whole file including the RIFF header,
                # so a header that lied by exactly the header size (44 declared bytes with
                # an empty body) passed and went to chat as a silent 0:00 after paid synthesis.
                # Round 13 (TTS panel): 0xFFFFFFF0+ is not a lie, but an ffmpeg streaming write into
                # a non-seekable stream (pipe.wav writes exactly this size with a valid
                # body), so we reject only an actually empty body.
                if (
                    _wf.getnframes() == 0
                    or _payload == 0
                    or (_declared < 0xFFFFFFF0 and _declared > _payload)
                ):
                    return None
        except Exception:
            # Nothing to parse — we do not reject: a malformed header used to pass and produce
            # speech, and silently losing valid synthesis is worse.
            pass
    return pcm_bytes, mime_type


async def _gemini_tts_bytes(
    client: Any, text: str, *, tts_models: list[str],
    is_rate_limit_error: Callable[[Exception], bool],
    on_model_exhausted: Callable[[str], None],
    on_model_success: Callable[[str], None],
    is_daily_quota_error: Callable[[Exception], bool] | None = None,
    on_model_rate_limited: Callable[[str], None] | None = None,
    is_expected_error: Callable[[Exception], bool] | None = None,
    request_timeout_sec: float = 60.0,
) -> tuple[bytes, str, str]:
    """Gemini TTS; returns (pcm_bytes, mime_type, used_model). State is provided via parameters,
    usage goes to GLOBAL_QUOTA (TTS has 10 requests/day per model). Async client +
    wait_for: synchronous to_thread cannot be cancelled, and a hung call held the chat
    lock (26.09.2026 audit)."""
    if (is_daily_quota_error is None) != (on_model_rate_limited is None):
        # A 429 without the "daily quota predicate + cooldown callback" pair went to on_model_exhausted
        # and took the model down until midnight instead of a one-minute pause (review 30.11.2026, panel 3).
        raise ValueError("is_daily_quota_error and on_model_rate_limited are passed together")
    async def call_tts(model_name: str):
        # GA TTS path — Interactions API: generate_content with speech_config now
        # responds with "Unknown name speechConfig" (prod 17.11.2026). The old path remains
        # as a fallback for SDKs without interactions and for test doubles.
        interactions = getattr(client.aio, "interactions", None)
        create = getattr(interactions, "create", None)
        primary_error: Exception | None = None
        if create is not None:
            try:
                return await create(
                    model=model_name,
                    input=text,
                    # Lowercase: the API replies "'AUDIO' is not supported" and expects 'audio'.
                    response_modalities=["audio"],
                    # v1 responds "response_modalities is only available in v1beta"
                    # (production 17.11.2026): audio lives only on beta.
                    api_version="v1beta",
                )
            except (AttributeError, TypeError) as exc:
                # A non-async test double/old SDK is the normal fallback. A TypeError
                # from the real async API is a bug and must remain visible.
                # AttributeError is also from this same tuple (review 30.11.2026, V4): a partially
                # supporting SDK raises it inside Interactions, and without it the generate_content
                # fallback was not reached - synthesis died on the first model.
                if inspect.iscoroutinefunction(create):
                    primary_error = exc
                    log.warning("[tts] Primary Interactions API failed (%s); trying fallback.", type(exc).__name__)
        contents = [
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=text)]
            )
        ]
        try:
            return await client.aio.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    http_options=types.HttpOptions(timeout=int(request_timeout_sec * 1000)),
                    response_modalities=["AUDIO"],
                    speech_config=types.SpeechConfig(
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(
                                voice_name="Puck"
                            )
                        )
                    )
                )
            )
        except Exception as exc:
            # Expected fallback outcomes (429/402/network) must keep their own
            # classification; only a real fallback bug inherits the primary cause.
            if primary_error is not None and (is_expected_error is None or not is_expected_error(exc)):
                raise exc from primary_error
            raise

    last_failure: Exception | None = None
    used_tts_model = None
    audio: tuple[bytes, str] | None = None
    for mname in tts_models:
        try:
            resp = await asyncio.wait_for(call_tts(mname), timeout=request_timeout_sec)
            # Extraction and decoding inside the model loop: broken base64 on the first aborted failover,
            # and a valid second model was not tried (review 30.11.2026, panel 3).
            audio = _tts_audio_from_response(resp)
            if audio is None:
                # The last failure is the failover result: a 429 from the last model must not
                # be masked by "no sound" from the first, otherwise the classifier gives tts_err_generic
                # and an extra Sentry event instead of tts_err_exhausted (review 30.11.2026, round 9).
                # Failure order does not solve everything either: an empty 200 does not override a real
                # error from another model, otherwise the last one's harmless response masked its 429
                # (round 10, TTS panel).
                if last_failure is None:
                    last_failure = TtsNoAudioError("В ответе API отсутствуют звуковые данные.")
                log.warning("[tts] Model %s returned no usable audio", mname)
                continue
            used_tts_model = mname
            break
        except Exception as e:
            last_failure = e
            log.warning("[tts] Failed with model %s (%s)", mname, type(e).__name__)
            if is_expected_error is not None and not is_expected_error(e):
                import bot
                # The stamp goes FIRST, and the log itself is wrapped: an exception from the sanitizer aborted
                # this block before flag/is_rate_limit_error/continue — other models were not
                # tried, cooldown was not set, and the calling code wrote a second event
                # (review 30.11.2026).
                with contextlib.suppress(Exception):
                    e._lumen_unexpected_logged = True
                # A separate ERROR per model: these are distinct Sentry events, and a test
                # pins them (review 30.11.2026).
                try:
                    sanitized = bot._safe_exception(e, "TTS provider error")
                    log.error(
                        "[tts] Unexpected provider error: %s", type(e).__name__,
                        exc_info=(RuntimeError, sanitized, sanitized.__traceback__),
                    )
                except Exception:
                    # Only the class name: provider text must not be here, and the logging
                    # path must not raise.
                    log.error("[tts] Unexpected provider error: %s", type(e).__name__)
            if is_rate_limit_error(e):
                # A one-minute cooldown, not a daily timestamp: otherwise one 429 would remove
                # the TTS model until midnight (hostile review 27.09.2026).
                if (
                    is_daily_quota_error is not None
                    and on_model_rate_limited is not None
                    and not is_daily_quota_error(e)
                ):
                    on_model_rate_limited(mname)
                else:
                    on_model_exhausted(mname)
            continue

    if used_tts_model is None or audio is None:
        # Failover result = the last failure: previously the first model's response ("no sound")
        # survived the next model and masked its 429 (review 30.11.2026, round 9, TTS panel).
        raise last_failure or RuntimeError("Не удалось выполнить синтез с доступными моделями TTS.")
    pcm_bytes, mime_type = audio
    # Success is recorded only when sound is actually received: otherwise a malformed 200
    # cleared the model's previously set 429 cooldown (review 30.11.2026, V4).
    on_model_success(used_tts_model)
    return pcm_bytes, mime_type, used_tts_model
