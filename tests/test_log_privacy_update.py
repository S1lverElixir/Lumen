"""tests/test_log_privacy_update.py — log is a publication (AGENTS.md): text from the update
must not get into either bot.log or public Spaces stdout."""
from __future__ import annotations

import asyncio
import logging

import bot
from lumen import message_core as lumen_message_core

MARKER = "МАРКЕР-ТЕКСТ Рабочий чат"


class _RecordingHandler(logging.Handler):
    """Formats the record the same way both production handlers do."""

    def __init__(self) -> None:
        super().__init__()
        self.public = bot._PublicLogFormatter("%(message)s")
        self.secret = bot._SecretLogFormatter("%(message)s")
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        # In production, QueueHandler.prepare() runs the record through _SecretLogFormatter.
        prepared = bot._LOG_QUEUE_HANDLER.prepare(record)
        self.lines.append(self.public.format(prepared))
        self.lines.append(self.secret.format(prepared))


def _capture(payload: dict) -> list[str]:
    handler = _RecordingHandler()
    logger = logging.getLogger("bot")
    logger.addHandler(handler)
    try:
        asyncio.run(lumen_message_core._process_raw_update(payload))
    finally:
        logger.removeHandler(handler)
    return [line for line in handler.lines if "processing failed" in line]


def _message(**overrides) -> dict:
    data = {
        "message_id": 7,
        "date": 1,
        "chat": {"id": 123456789, "type": "private"},
        "from": {"id": 987654321, "is_bot": False, "first_name": "Egor"},
        "text": MARKER,
    }
    data.update(overrides)
    return data


def test_update_validation_error_never_logs_payload_text():
    payloads = [
        # int_parsing: input_value = a short field value, i.e. the entire text.
        {"update_id": 1, "message": _message(message_id=MARKER)},
        # model_type: message instead of an object — a string.
        {"update_id": 1, "message": MARKER},
        # datetime_from_date_parsing.
        {"update_id": 1, "message": _message(date=MARKER)},
        # missing: input_value = the whole message dict.
        {"message": _message()},
    ]
    for payload in payloads:
        lines = _capture(payload)
        assert lines, "сайт лога не сработал"
        for line in lines:
            assert MARKER not in line, f"текст апдейта в логе: {line!r}"
            assert "МАРКЕР" not in line, f"фрагмент текста апдейта в логе: {line!r}"
            assert "input_value" not in line, f"pydantic сливает input_value: {line!r}"
            assert "\n" not in line, f"запись лога не одна физическая строка: {line!r}"


def test_guest_validation_error_never_logs_payload_text():
    payloads = [
        {"guest_message": {"date": 1, "chat": {"id": 1, "type": "private"},
                           "from": {"id": 2, "is_bot": False, "first_name": "G"},
                           "text": MARKER}},
        {"guest_message": {"message_id": 1, "date": MARKER,
                           "chat": {"id": 1, "type": "private"},
                           "from": {"id": 2, "is_bot": False, "first_name": "G"}}},
    ]
    for payload in payloads:
        lines = _capture(payload)
        assert lines, "гостевой сайт лога не сработал"
        for line in lines:
            assert MARKER not in line, f"текст гостя в логе: {line!r}"
            assert "input_value" not in line, f"pydantic сливает input_value: {line!r}"
            assert "\n" not in line, f"запись лога не одна физическая строка: {line!r}"


def test_validation_summary_keeps_field_path_and_error_type():
    lines = _capture({"update_id": 1, "message": _message(message_id=MARKER)})
    assert any("message.message_id:int_parsing" in line for line in lines), lines
    lines = _capture({"message": _message()})
    assert any("update_id:missing" in line for line in lines), lines


def test_non_validation_exception_text_is_preserved():
    # The fix must not strip color from network and runtime error diagnostics.
    # Round 23 (critics Y1/Y2): the summary goes through the transport _tg_log_text and adds the
    # class name — the text is preserved, the format matches "[telegram] call failed".
    assert lumen_message_core._exc_for_log(RuntimeError("proxy 502")) == "RuntimeError: proxy 502"


def test_exc_for_log_collapses_forged_newlines():
    summary = lumen_message_core._exc_for_log(RuntimeError("a\n2099-01-01 [INFO] bot: подделка"))
    assert "\n" not in summary, summary
    assert len(lumen_message_core._exc_for_log(RuntimeError("x" * 5000))) <= 400


def test_exc_for_log_strips_ansi_and_c0():
    summary = lumen_message_core._exc_for_log(RuntimeError("a\x1b[31mb\x00c\u202ed"))
    assert "\x1b" not in summary and "\x00" not in summary
    assert "\u202e" not in summary


def test_log_formatters_survive_cleared_globals(monkeypatch):
    # Round 30 (r30L1/r30L2): during interpreter finalization the module dict is cleared,
    # and the formatter failed itself - handleError prints Message: ... without masking secrets.
    import logging

    import bot as _bot
    from bot import _PublicLogFormatter, _SecretLogFormatter

    rec = logging.LogRecord("bot", logging.WARNING, __file__, 1,
                            "token=abcd1234 chat 123456789", None, ())
    # Live globals: masking and full ids work as before.
    monkeypatch.setattr(_bot, "LUMEN_PROXY_SECRET", "abcd1234", raising=False)
    line = _SecretLogFormatter().format(rec)
    assert "abcd1234" not in line and "<REDACTED>" in line
    assert "123456789" in line  # private log preserves full ids

    for name in ("contextlib", "hashlib"):
        monkeypatch.setattr(_bot, name, None, raising=False)
    monkeypatch.setattr(_bot, "_current_log_secrets", None, raising=False)
    line = _SecretLogFormatter().format(rec)
    assert line and "abcd1234" not in line  # does not raise and does not return the raw secret
    pub = _PublicLogFormatter().format(rec)
    assert "123456789" not in pub and "#" in pub


def test_logging_revives_after_stop_and_setup():
    # Round 32: _setup_logging reuses the same queue handler; if
    # the stop filter remained after _stop_logging, a second run silences the log without error.
    handler = bot._LOG_QUEUE_HANDLER
    bot._stop_logging()
    assert handler.filters
    bot._setup_logging()
    assert bot._LOG_QUEUE_HANDLER is handler
    assert not bot._LOG_QUEUE_HANDLER.filters


def test_log_formatter_keeps_the_reason_of_failure():
    # Round 32 (r32K1b/K1c): the stub without an exception name hid a broken
    # formatter; on a valid (msg, args) pair it must not be there.
    rec = logging.LogRecord("bot", logging.WARNING, __file__, 1,
                            "token=abcd1234 chat 123456789", (), None)
    fmt = bot._SecretLogFormatter("%(message)s")
    broken = fmt.format(rec, _secrets=lambda: [5])
    assert broken.startswith("<log line unavailable:") and "TypeError" in broken, broken
    assert "abcd1234" not in broken
    clean = fmt.format(rec)
    assert "unavailable" not in clean and "123456789" in clean, clean


def test_non_object_update_is_logged(caplog):
    # Telegram treats the 200 as delivered; a silent drop leaves no trace at all.
    with caplog.at_level(logging.WARNING, logger="bot"):
        asyncio.run(lumen_message_core._process_raw_update([]))
    assert any("Non-object body dropped" in record.getMessage() for record in caplog.records)
