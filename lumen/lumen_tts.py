"""lumen_tts.py — TTS: Gemini TTS (the only branch since 05.11.2026: the Fish Audio mirror on OpenRouter was removed with the provider), plus pcm_to_wav.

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
    """200 без звука: исчерпаемый ответ провайдера, а не баг кода (review 30.11.2026, круг 10)."""


class TtsContainerUnusableError(RuntimeError):
    """Возвращённый контейнер Telegram голосом не примет: отправка заведомо отвергнута,
    поэтому дешевле честно упасть здесь, чем гонять отказ в чат (круг 10)."""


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
    """Сколько аудио-байт реально лежит в WAV: размер чанка data, обрезанный концом файла.
    wave.open считает кадры только из заголовка и не смотрит на тело (круг 11, панель TTS)."""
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
    """MP3 начинается с ID3v2-тега или кадрового синхрослова 0xFF E..; магия надёжнее mime,
    который у части провайдеров просто default (круг 11, панель TTS)."""
    if buf[:3] == b"ID3":
        return True
    # Двух байт мало: сырой PCM стартует с 0xFF E.. примерно в 0,05% случаев, и такой файл
    # уходил в чат нечитаемым speech.mp3 (промер ffmpeg 9.0.2, круг 13, панель TTS).
    # Требуется целый заголовок кадра: версия и слой не зарезервированы, индекс битрейта не
    # 0000/1111, частота не 11.
    if len(buf) < 4 or buf[0] != 0xFF or (buf[1] & 0xE0) != 0xE0:
        return False
    # Круг 15 (панель TTS + критик): sync требует bits7-5=111, поэтому прежний version из
    # bits6-5 был тождественно 3, а из bits4-3 читался не слой. Итого MPEG 2.5 (version=00)
    # отклонялся как не-MP3, а layer-биты не проверялись никогда: ADTS проходил за MP3.
    version = (buf[1] >> 3) & 0x03
    layer = (buf[1] >> 1) & 0x03
    bitrate = (buf[2] >> 4) & 0x0F
    freq = (buf[2] >> 2) & 0x03
    return version != 0x01 and layer != 0 and bitrate not in (0x00, 0x0F) and freq != 0x03


def _tts_container_ext(buf: bytes) -> str | None:
    """Сжатый контейнер по магическим байтам, иначе None: значит перед нами не контейнер, а
    сырой PCM, который и нужно заворачивать в WAV (круг 13, панель TTS)."""
    if buf[:4] == b"OggS":
        return ".ogg"
    if buf[:4] == b"fLaC":
        return ".flac"
    if buf[4:8] == b"ftyp":
        return ".m4a"
    # ADTS AAC после правки заголовочных битов больше не проходит _looks_like_mp3 (layer-биты
    # у ADTS = 00 = reserved). Профиль — bits7-6 байта 2, значение 11 зарезервировано; ffmpeg
    # пишет AAC-LC профиль 01, поэтому сравнивать нужно именно с 0xC0 (круг 15, критик T1).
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
            # У Blob mime_type опционален и реально равен None: default у getattr не спасает,
            # а вызывающий код звал mime_type.startswith (review 30.11.2026, панель 3).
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
        # Провадер вернул 200 с пустым или заполненным паддингом полем: из нуля байт
        # pcm_to_wav делает корректный 44-байтовый RIFF, и в чат уходило беззвучное
        # голосовое вместо ошибки (review 30.11.2026, V4).
        return None
    if pcm_bytes[:4] == b"RIFF" and pcm_bytes[8:12] == b"WAVE":
        # RIFF без кадров проходит pcm_to_wav как валидный WAV: молчаливое беззвучное
        # голосовое вместо ошибки (review 30.11.2026, панель 3).
        import wave
        try:
            with wave.open(io.BytesIO(pcm_bytes)) as _wf:
                # Волна считает кадры из заголовка, а не из фактического тела: 44-байтовый
                # файл с кадром 2147483640 проходит проверку «не ноль» и уходит в чат
                # щелчком вместо речи (круг 10, панель TTS).
                _payload = _wav_payload_bytes(pcm_bytes)
                _declared = _wf.getnframes() * _wf.getsampwidth() * _wf.getnchannels()
                # Круг 11 (панель TTS): len(pcm_bytes) — это весь файл вместе с RIFF-головой,
                # поэтому заголовок, привравший ровно размер шапки (44 объявленных байта при
                # пустом теле), проходил и уходил в чат беззвучным 0:00 после платного синтеза.
                # Круг 13 (панель TTS): 0xFFFFFFF0+ — не ложь, а потоковая запись ffmpeg в
                # непозиционируемый поток (pipe.wav пишет именно такой размер при валидном
                # теле), поэтому отвергаем только фактически пустое тело.
                if (
                    _wf.getnframes() == 0
                    or _payload == 0
                    or (_declared < 0xFFFFFFF0 and _declared > _payload)
                ):
                    return None
        except Exception:
            # Разобрать нечего — не отвергаем: кривой заголовок раньше проходил и давал
            # озвучку, а молча потерять валидный синтез хуже.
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
        # 429 без пары «предикат дневной квоты + колбэк кулдауна» уходил в on_model_exhausted
        # и снимал модель до полуночи вместо минутной паузы (review 30.11.2026, панель 3).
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
                # AttributeError тоже из этого же tuple (review 30.11.2026, V4): частично
                # поддерживающий SDK бросает его внутри Interactions, и без него фолбэк
                # generate_content не достигался - синтез умирал на первой модели.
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
            # Извлечение и декод внутри цикла моделей: битый base64 у первой обрывал failover,
            # и валидная вторая модель не пробовалась (review 30.11.2026, панель 3).
            audio = _tts_audio_from_response(resp)
            if audio is None:
                # Последняя неудача и есть итог failover: 429 от последней модели не должен
                # заглушаться «нет звука» от первой, иначе классификатор даёт tts_err_generic
                # и лишнее Sentry-событие вместо tts_err_exhausted (review 30.11.2026, круг 9).
                # Порядок неудач тоже не решает всё: пустой 200 не перекрывает настоящую
                # ошибку другой модели, иначе безобидный ответ последней глушил её 429
                # (круг 10, панель TTS).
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
                # Штамп идёт ПЕРВЫМ, а сам лог обёрнут: исключение из санитайзера обрывало
                # этот блок до flag/is_rate_limit_error/continue — остальные модели не
                # пробовались, кулдаун не ставился, а вызывающий код писал второе событие
                # (review 30.11.2026).
                with contextlib.suppress(Exception):
                    e._lumen_unexpected_logged = True
                # Свой ERROR на каждую модель: это разные Sentry-события, и их пинит
                # тест (review 30.11.2026).
                try:
                    sanitized = bot._safe_exception(e, "TTS provider error")
                    log.error(
                        "[tts] Unexpected provider error: %s", type(e).__name__,
                        exc_info=(RuntimeError, sanitized, sanitized.__traceback__),
                    )
                except Exception:
                    # Только имя класса: текста провайдера здесь быть не должно, и путь
                    # логирования не имеет права бросать.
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
        # Итог failover = последняя неудача: раньше ответ первой модели («нет звука»)
        # переживал следующую модель и глушил её 429 (review 30.11.2026, круг 9, панель TTS).
        raise last_failure or RuntimeError("Не удалось выполнить синтез с доступными моделями TTS.")
    pcm_bytes, mime_type = audio
    # Успех фиксируется только когда звук действительно получен: иначе кривой 200
    # сбрасывал выставленный ранее 429-кулдаун модели (review 30.11.2026, V4).
    on_model_success(used_tts_model)
    return pcm_bytes, mime_type, used_tts_model
