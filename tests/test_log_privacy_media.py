"""Media download logs carry the exception class and numeric status, never the node text or file token."""
import asyncio
import logging
import pathlib
import warnings
from types import SimpleNamespace

import aiohttp
from lumen import media_flow as lumen_media_flow
import lumen.transport_calls as ltc
import pytest
import yarl
from multidict import CIMultiDict
from lumen import limits as lumen_limits
from lumen import errors as lumen_errors
from lumen import route_execution as lumen_routes
from lumen.app_context import APP

REPO = pathlib.Path(__file__).resolve().parents[1]


def _lines(caplog, needle):
    return [r.getMessage() for r in caplog.records if needle in r.getMessage()]


def _cdn_error():
    # Ровно тот объект, который aiohttp кидает на 403 от CDN Telegram: str() печатает
    # message узла и url, а url содержит file_path (bearer-токен файла).
    info = aiohttp.RequestInfo(
        yarl.URL("https://api.telegram.org/file/botTOK/documents/file_1.SECRET-FILE-TOKEN"),
        "GET",
        CIMultiDict(),
        CIMultiDict(),
    )
    return aiohttp.ClientResponseError(
        info,
        (),
        status=403,
        message="Forbidden: тело ответа CDN",
        headers=CIMultiDict(),
    )


# ── B-1: attribute-only лейбл ────────────────────────────────────────────────────────────
def test_exc_struct_label_ignores_text_and_uses_numbers():
    class TextOnly(RuntimeError):
        pass

    assert lumen_errors._exc_struct_label(TextOnly("proxy 403 down")) == "TextOnly"

    class Tagged(RuntimeError):
        _lumen_http_status = 429

    assert lumen_errors._exc_struct_label(Tagged()) == "Tagged HTTP 429"

    assert lumen_errors._exc_struct_label(_cdn_error()) == "ClientResponseError HTTP 403"


def test_exc_struct_label_does_not_touch_deprecated_code():
    # Чтение ClientResponseError.code в aiohttp 3.14 даёт DeprecationWarning: статус надо
    # брать из .status, иначе каждый сбой загрузки шумит в лог предупреждением.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        lumen_errors._exc_struct_label(_cdn_error())
    assert [w for w in caught if issubclass(w.category, DeprecationWarning)] == []


# ── B-2/B-3: сайты логов загрузки ────────────────────────────────────────────────────────
def test_download_failure_log_and_error_are_quiet(monkeypatch, caplog):
    async def boom(file_id):
        raise _cdn_error()

    monkeypatch.setattr(APP, "bot", SimpleNamespace(get_file=boom))
    caplog.set_level(logging.WARNING, logger="bot")
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(lumen_media_flow._download_telegram_file_bytes("fid", retries=1))

    text = str(caught.value)
    assert "ClientResponseError" in text and "403" in text
    assert "SECRET-FILE-TOKEN" not in text and "тела ответа CDN" not in text

    retry_lines = _lines(caplog, "retrying in 0.5s")
    assert len(retry_lines) == 1
    assert "SECRET-FILE-TOKEN" not in retry_lines[0]
    assert "тела ответа CDN" not in retry_lines[0]
    assert "ClientResponseError" in retry_lines[0]


def test_fetch_media_log_drops_node_text(monkeypatch, caplog):
    from aiogram.exceptions import TelegramBadRequest

    async def boom(file_id):
        raise TelegramBadRequest(method="getFile", message="Bad Request: ЧУЖОЙ-ТЕКСТ-77")

    monkeypatch.setattr(lumen_media_flow, "_download_telegram_file_bytes", boom)
    caplog.set_level(logging.WARNING, logger="bot")
    assert asyncio.run(lumen_media_flow._fetch_media("fid", "image/png")) is None

    lines = _lines(caplog, "Download media failed")
    assert lines and "ЧУЖОЙ-ТЕКСТ-77" not in lines[0]
    assert "TelegramBadRequest" in lines[0]


def test_media_too_large_is_not_relabelled_as_network_error(monkeypatch, caplog):
    # Guard, а не лок фикса: cap-исключение и до пакета B поднималось раньше сети,
    # тест держит это поведение (fail-before здесь невозможен осмысленно).

    async def big(file_id):
        return SimpleNamespace(
            file_path="documents/file_1.X",
            file_size=lumen_limits.TELEGRAM_DOWNLOAD_MAX_BYTES + 1,
        )

    monkeypatch.setattr(APP, "bot", SimpleNamespace(get_file=big))
    caplog.set_level(logging.WARNING, logger="bot")
    with pytest.raises(lumen_media_flow._MediaTooLargeError):
        asyncio.run(lumen_media_flow._download_telegram_file_bytes("fid", retries=1))
    assert _lines(caplog, "retrying in 0.5s") == []


# ── B-4: структурный invariant для обоих файлов ──────────────────────────────────────────
def test_media_log_sites_do_not_pass_bare_exception():
    media = (REPO / "lumen/media_flow.py").read_text(encoding="utf-8")
    commands = (REPO / "lumen/commands.py").read_text(encoding="utf-8")
    assert 'file_id, exc)' not in media
    assert "(cmd_draw): %s\", exc)" not in commands
    assert 'retry_msg = str(exc)' not in media
    assert 'exc_str = str(last_exc)' not in media


# ── Круг 25, пакет C: структурный статус => имя класса + число, без текста узла ──────────
def test_tg_log_text_clamps_provider_wrapper():

    exc = lumen_routes.MunitoAPIError("provider says: ЧУЖОЙ-ТЕКСТ-31", status_code=400, payload={})
    assert ltc._tg_log_text(exc) == "MunitoAPIError HTTP 400"


def test_tg_log_text_clamps_client_response_error_without_file_token():
    out = ltc._tg_log_text(_cdn_error())
    assert out == "ClientResponseError HTTP 403"
    assert "SECRET-FILE-TOKEN" not in out


def test_tg_log_text_keeps_text_for_our_own_errors():
    # Без структурного статуса текст нужен оператору (сбой линка, таймаут, битый прокси).
    assert ltc._tg_log_text(ValueError("нужный оператору текст")) == "ValueError: нужный оператору текст"


def test_tg_log_text_has_no_dangling_colon():
    out = ltc._tg_log_text(TimeoutError())
    assert out == "TimeoutError"
    assert not out.endswith(":")


def test_routes_provider_status_is_structured_only():
    # Поведение покрыто test_exc_struct_status_*; здесь держим сам выбор seams на живом
    # сайте фолбэка, где число из текста провайдера раньше печаталось как HTTP-статус.
    with open(REPO / "lumen/route_execution.py", encoding="utf-8") as fh:
        src = fh.read()
    assert "_exc_status = lumen_errors._exc_struct_status(exc)" in src
    assert "_exc_status = bot._exception_http_status(exc)" not in src


# ── Круг 26, пакет E: метка сохраняет паузу 429 и не берёт текст из атрибута ────────────
def test_exc_struct_label_keeps_retry_after_number():
    from aiogram.exceptions import TelegramRetryAfter

    # retry_after - обязательный аргумент конструктора aiogram 3.34, а не производное поле.
    exc = TelegramRetryAfter("sendMessage", "Too Much Traffic", 37)
    out = lumen_errors._exc_struct_label(exc)
    assert "TelegramRetryAfter" in out
    assert "retry_after=37" in out


def test_exc_struct_label_ignores_non_integer_retry_after():
    exc = RuntimeError("Telegram API call failed: описание узла скрыто")
    exc.retry_after = "ЧУЖОЙ-ТЕКСТ-13"
    assert lumen_errors._exc_struct_label(exc) == "RuntimeError"
