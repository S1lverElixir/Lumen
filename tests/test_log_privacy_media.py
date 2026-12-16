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
    # Exactly the object aiohttp throws on a 403 from the Telegram CDN: str() prints
    # the node message and url, and url contains file_path (the file's bearer token).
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


# B-1: label only from attributes
def test_exc_struct_label_ignores_text_and_uses_numbers():
    class TextOnly(RuntimeError):
        pass

    assert lumen_errors._exc_struct_label(TextOnly("proxy 403 down")) == "TextOnly"

    class Tagged(RuntimeError):
        _lumen_http_status = 429

    assert lumen_errors._exc_struct_label(Tagged()) == "Tagged HTTP 429"

    assert lumen_errors._exc_struct_label(_cdn_error()) == "ClientResponseError HTTP 403"


def test_exc_struct_label_does_not_touch_deprecated_code():
    # Reading ClientResponseError.code in aiohttp 3.14 emits DeprecationWarning: status must
    # be taken from .status, otherwise every upload failure adds warning noise to the log.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        lumen_errors._exc_struct_label(_cdn_error())
    assert [w for w in caught if issubclass(w.category, DeprecationWarning)] == []


# B-2/B-3: upload log sites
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
    # Guard, not a fix lock: even before package B, the cap exception was raised before the network,
    # the test pins this behavior (fail-before is not meaningfully possible here).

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


# B-4: structural invariant for both files
def test_media_log_sites_do_not_pass_bare_exception():
    media = (REPO / "lumen/media_flow.py").read_text(encoding="utf-8")
    commands = (REPO / "lumen/commands.py").read_text(encoding="utf-8")
    assert 'file_id, exc)' not in media
    assert "(cmd_draw): %s\", exc)" not in commands
    assert 'retry_msg = str(exc)' not in media
    assert 'exc_str = str(last_exc)' not in media


# Round 25, package C: structured status => class name + number, without node text
def test_tg_log_text_hides_network_error_response_bytes():
    import aiohttp
    from aiogram.exceptions import TelegramNetworkError

    exc = TelegramNetworkError(
        method="sendMessage",
        message="HTTP Client says - ClientResponseError: 400, message=\"Invalid chunk size b'MARKER-USER-TEXT'\"",
    )
    exc.original = aiohttp.ClientPayloadError("Invalid chunk length b'MARKER-USER-TEXT'")
    assert ltc._tg_log_text(exc) == "TelegramNetworkError"
    direct = ltc._tg_log_text(aiohttp.ClientPayloadError("Invalid chunk length b'MARKER-USER-TEXT'"))
    assert direct == "ClientPayloadError"


def test_tg_log_text_clamps_provider_wrapper():

    exc = lumen_routes.MunitoAPIError("provider says: ЧУЖОЙ-ТЕКСТ-31", status_code=400, payload={})
    assert ltc._tg_log_text(exc) == "MunitoAPIError HTTP 400"


def test_tg_log_text_clamps_client_response_error_without_file_token():
    out = ltc._tg_log_text(_cdn_error())
    assert out == "ClientResponseError HTTP 403"
    assert "SECRET-FILE-TOKEN" not in out


def test_tg_log_text_keeps_text_for_our_own_errors():
    # Without structured status, the text is needed by the operator (link failure, timeout, broken proxy).
    assert ltc._tg_log_text(ValueError("нужный оператору текст")) == "ValueError: нужный оператору текст"


def test_tg_log_text_has_no_dangling_colon():
    out = ltc._tg_log_text(TimeoutError())
    assert out == "TimeoutError"
    assert not out.endswith(":")


def test_routes_provider_status_is_structured_only():
    # Behavior is covered by test_exc_struct_status_*; here we pin the seam choice itself on the live
    # fallback site, where a number from the provider text used to be printed as the HTTP status.
    with open(REPO / "lumen/route_execution.py", encoding="utf-8") as fh:
        src = fh.read()
    assert "_exc_status = lumen_errors._exc_struct_status(exc)" in src
    assert "_exc_status = bot._exception_http_status(exc)" not in src


# Round 26, package E: the label preserves the 429 pause and does not take text from an attribute
def test_exc_struct_label_keeps_retry_after_number():
    from aiogram.exceptions import TelegramRetryAfter

    # retry_after is a required argument of the aiogram 3.34 constructor, not a derived field.
    exc = TelegramRetryAfter("sendMessage", "Too Much Traffic", 37)
    out = lumen_errors._exc_struct_label(exc)
    assert "TelegramRetryAfter" in out
    assert "retry_after=37" in out


def test_exc_struct_label_ignores_non_integer_retry_after():
    exc = RuntimeError("Telegram API call failed: описание узла скрыто")
    exc.retry_after = "ЧУЖОЙ-ТЕКСТ-13"
    assert lumen_errors._exc_struct_label(exc) == "RuntimeError"
