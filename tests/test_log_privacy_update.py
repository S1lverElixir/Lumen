"""tests/test_log_privacy_update.py — лог есть публикация (AGENTS.md): текст из апдейта
не должен попадать ни в bot.log, ни в публичный stdout Spaces."""
from __future__ import annotations

import asyncio
import logging

import bot
from lumen import message_core as lumen_message_core

MARKER = "МАРКЕР-ТЕКСТ Рабочий чат"


class _RecordingHandler(logging.Handler):
    """Форматирует запись так же, как это делают оба боевых обработчика."""

    def __init__(self) -> None:
        super().__init__()
        self.public = bot._PublicLogFormatter("%(message)s")
        self.secret = bot._SecretLogFormatter("%(message)s")
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        # QueueHandler.prepare() в бою прогоняет запись через _SecretLogFormatter.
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
        # int_parsing: input_value = короткое значение поля, то есть весь текст.
        {"update_id": 1, "message": _message(message_id=MARKER)},
        # model_type: message вместо объекта — строка.
        {"update_id": 1, "message": MARKER},
        # datetime_from_date_parsing.
        {"update_id": 1, "message": _message(date=MARKER)},
        # missing: input_value = весь словарь сообщения.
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
    # Диагностику сетевых и рантаймных ошибок фикс не должен обесцвечивать.
    # Круг 23 (критики Y1/Y2): сводка идёт через транспортный _tg_log_text и добавляет имя
    # класса — текст сохранён, формат согласован с "[telegram] call failed".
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
    # Круг 30 (r30L1/r30L2): на финализации интерпретатора словарь модуля обнулён,
    # и форматтер падал сам - handleError печатает Message: ... без маски секретов.
    import logging

    import bot as _bot
    from bot import _PublicLogFormatter, _SecretLogFormatter

    rec = logging.LogRecord("bot", logging.WARNING, __file__, 1,
                            "token=abcd1234 chat 123456789", None, ())
    # Живые глобалы: маска и полные id работают как раньше.
    monkeypatch.setattr(_bot, "LUMEN_PROXY_SECRET", "abcd1234", raising=False)
    line = _SecretLogFormatter().format(rec)
    assert "abcd1234" not in line and "<REDACTED>" in line
    assert "123456789" in line  # приватный лог сохраняет полные id

    for name in ("contextlib", "hashlib"):
        monkeypatch.setattr(_bot, name, None, raising=False)
    monkeypatch.setattr(_bot, "_current_log_secrets", None, raising=False)
    line = _SecretLogFormatter().format(rec)
    assert line and "abcd1234" not in line  # не бросает и не отдаёт голый секрет
    pub = _PublicLogFormatter().format(rec)
    assert "123456789" not in pub and "#" in pub


def test_logging_revives_after_stop_and_setup():
    # Круг 32: _setup_logging переиспользует тот же обработчик очереди; если
    # стоп-фильтр остался после _stop_logging, второй запуск глушит лог без ошибки.
    handler = bot._LOG_QUEUE_HANDLER
    bot._stop_logging()
    assert handler.filters
    bot._setup_logging()
    assert bot._LOG_QUEUE_HANDLER is handler
    assert not bot._LOG_QUEUE_HANDLER.filters


def test_log_formatter_keeps_the_reason_of_failure():
    # Круг 32 (r32K1b/K1c): заглушка без имени исключения прятала сломанный
    # форматтер; на корректной паре (msg, args) её быть не должно.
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
