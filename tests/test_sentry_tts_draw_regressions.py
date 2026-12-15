"""Regressions of the Sentry and error-tracking layer, plus inline TTS and draw answer paths."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import pathlib
import subprocess
import sys
import traceback
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import bot
from lumen import admin as lumen_admin
import lumen.chat_state as lcs
import lumen.quotas as lq
from sentry_sdk.utils import exceptions_from_error_tuple
from lumen import config as lumen_config
from lumen import errors as lumen_errors
from lumen import transport_calls as lumen_transport
from lumen import sending as lumen_rich
from lumen import quotas as lumen_quotas
from lumen import chat_state as lumen_chat_state
from lumen import commands as lumen_commands
from lumen import route_execution as lumen_routes
from lumen import media_flow as lumen_media_flow
from lumen import state_storage as lumen_state_storage
from lumen import transport_calls as lumen_transport_calls
from lumen import images as lumen_images
from lumen import message_core as lumen_message_core
from lumen.app_context import APP
from lumen import telegram_transport as lumen_telegram_transport


def _values_order(exc: BaseException) -> list[str]:
    return [value["type"] for value in exceptions_from_error_tuple((type(exc), exc, exc.__traceback__))]


def _raise_cause():
    try:
        try:
            raise ValueError("cause")
        except ValueError as inner:
            raise RuntimeError("outer") from inner
    except RuntimeError as exc:
        return exc


def _raise_context():
    try:
        try:
            raise ValueError("context")
        except ValueError:
            raise RuntimeError("outer-context")
    except RuntimeError as exc:
        return exc


def _raise_group_with_cause():
    try:
        try:
            raise KeyError("cause")
        except KeyError as cause:
            raise ExceptionGroup("group", [ValueError("child-a"), TypeError("child-b")]) from cause
    except BaseException as exc:
        return exc


def _raise_group_child_with_cause():
    try:
        try:
            raise ValueError("deep")
        except ValueError as deep:
            raise TypeError("child") from deep
    except TypeError as child:
        try:
            raise ExceptionGroup("group", [child, KeyError("sibling")])
        except BaseException as exc:
            return exc


def _raise_duplicate_child():
    child = ValueError("dup")
    return ExceptionGroup("group", [child, child])


@pytest.mark.parametrize("factory", [
    _raise_cause,
    _raise_context,
    _raise_group_with_cause,
    _raise_group_child_with_cause,
    _raise_duplicate_child,
])
def test_exception_chain_matches_sentry_values_order(factory):
    # before_send restores a type per value, so the flatten order must equal the SDK's.
    exc = factory()
    chain = bot._exception_chain(exc)
    assert [type(item).__name__ for item in chain] == _values_order(exc)


@pytest.mark.parametrize("factory", [
    _raise_cause,
    _raise_group_with_cause,
    _raise_group_child_with_cause,
])
def test_safe_exception_chain_length_matches_original(factory):
    exc = factory()
    safe = bot._safe_exception(exc, "Provider error")
    assert len(bot._exception_chain(safe)) == len(bot._exception_chain(exc))
    assert [
        getattr(item, "_lumen_original_type").__name__ for item in bot._exception_chain(safe)
    ] == [type(item).__name__ for item in bot._exception_chain(exc)]


def test_scrub_binds_type_and_status_to_the_matching_value():
    class _Provider503(RuntimeError):
        status_code = 503

    # A literal canary: it also sits in the frame's source context lines, which the
    # options and before_send must both remove (review 30.11.2026).
    marker = "RAWTEXT"
    try:
        try:
            raise ValueError("cause RAWTEXT")
        except ValueError as inner:
                raise _Provider503("outer RAWTEXT") from inner
    except _Provider503 as exc:
        raw = exc

    event = {
        "exception": {"values": exceptions_from_error_tuple((type(raw), raw, raw.__traceback__))},
        "logentry": {"message": "boom %s", "params": [marker], "formatted": marker},
        "message": marker,
    }
    scrubbed = bot._sentry_scrub_secrets(event, {"exc_info": (type(raw), raw, raw.__traceback__)})
    values = scrubbed["exception"]["values"]
    assert [value["type"] for value in values] == ["ValueError", "_Provider503"]
    assert values[0]["value"] == "ValueError (details redacted)"
    assert values[1]["value"] == "_Provider503 (details redacted) HTTP 503"
    # The raised exception is the last value, not the cause.
    assert scrubbed["logentry"]["formatted"].startswith("_Provider503")
    assert marker not in json.dumps(scrubbed, ensure_ascii=False)


def test_scrub_redacts_logentry_message_and_params():
    event = {
        "logentry": {
            "message": "Chat AI processing failed: %s",
            "params": ["RAW PROVIDER TEXT chat=987654321"],
            "formatted": "Chat AI processing failed: RAW PROVIDER TEXT",
        },
        "extra": {"payload": "RAW EXTRA TEXT"},
    }
    scrubbed = bot._sentry_scrub_secrets(event, {})
    assert scrubbed["logentry"]["message"] == "Log message redacted"
    assert scrubbed["logentry"]["params"] == []
    assert "extra" not in scrubbed
    assert "RAW" not in json.dumps(scrubbed, ensure_ascii=False)


def test_scrub_drops_request_headers_and_body():
    event = {
        "request": {
            "url": "http://host/webhook",
            "headers": {"x-ordinary": "HEADER CANARY", "baggage": "third_party=CANARY"},
            "cookies": {"session": "COOKIE CANARY"},
            "query_string": "q=QUERY CANARY",
            "data": "BODY CANARY",
        }
    }
    scrubbed = bot._sentry_scrub_secrets(event, {})
    assert set(scrubbed["request"]) == {"url"}


def test_scrub_strips_frame_locals_and_source_context():
    user_text = "CHAT TEXT CANARY"
    try:
        raise ValueError(user_text)
    except ValueError as exc:
        values = exceptions_from_error_tuple((type(exc), exc, exc.__traceback__))

    # The SDK really did collect the local and this source line; without that the test
    # would prove nothing (review 30.11.2026).
    assert "CHAT TEXT CANARY" in json.dumps(values, ensure_ascii=False)
    assert any("raise ValueError(user_text)" in json.dumps(value) for value in values)
    scrubbed = bot._sentry_scrub_secrets({"exception": {"values": values}}, {})
    assert "CHAT TEXT CANARY" not in json.dumps(scrubbed, ensure_ascii=False)
    frames = scrubbed["exception"]["values"][0]["stacktrace"]["frames"]
    assert all(frame["vars"] is None for frame in frames)
    assert all(frame["context_line"] is None for frame in frames)
    assert all(frame["pre_context"] is None for frame in frames)
    assert all(frame["post_context"] is None for frame in frames)


def test_scrub_removes_repr_escaped_secret():
    # logentry.params is cleared wholesale today; the scrubber still has to survive a
    # repr-escaped secret so no other field can carry it out.
    secret = "key\x0bwith\x01ctl"
    for payload in (repr({"api_key": secret}), json.dumps({"api_key": secret}), f"token={secret}"):
        scrubbed = bot._scrub_sentry_value(payload, (secret,))
        assert secret not in scrubbed
        assert "with" not in scrubbed
        assert "<REDACTED>" in scrubbed


@pytest.mark.parametrize("value", [float("inf"), float("nan"), 429.9, True, None, "abc", 999, 42, "429x"])
def test_safe_http_status_rejects_non_http_codes(value):
    assert bot._safe_http_status(value) is None


@pytest.mark.parametrize(("value", "expected"), [
    (429, 429),
    ("429", 429),
    (429.0, 429),
    (100, 100),
    (599, 599),
])
def test_safe_http_status_accepts_real_codes(value, expected):
    assert bot._safe_http_status(value) == expected


class _ExplodingResponse:
    @property
    def status_code(self):
        raise RuntimeError("status property exploded")


def test_exception_http_status_survives_hostile_attributes():
    class _Noisy(RuntimeError):
        @property
        def status_code(self):
            raise RuntimeError("attr exploded")

        @property
        def http_status(self):
            raise RuntimeError("attr exploded")

        @property
        def status(self):
            raise RuntimeError("attr exploded")

        @property
        def code(self):
            raise RuntimeError("attr exploded")

        def __str__(self):
            raise AttributeError("str exploded")

    exc = _Noisy("x")
    exc.response = _ExplodingResponse()
    assert bot._exception_http_status(exc) is None
    safe = bot._safe_exception(exc, "Provider error")
    assert str(safe) == "Provider error: _Noisy"


def test_safe_exception_duplicate_group_child_is_not_a_cycle():
    exc = _raise_duplicate_child()
    safe = bot._safe_exception(exc, "Provider error")
    assert "(cycle)" not in str(safe)
    assert len(safe.exceptions) == len(bot._exception_chain(exc)) - 1


def test_safe_exception_leaves_no_child_text_behind():
    child = TypeError("CHILD CANARY")
    cause = KeyError("CAUSE CANARY")
    group = ExceptionGroup("group", [child])
    group.__cause__ = cause
    safe = bot._safe_exception(group, "Startup error")
    rendered = "".join(traceback.format_exception(type(safe), safe, safe.__traceback__))
    assert "CHILD CANARY" not in str(safe.exceptions[0])
    assert "CAUSE CANARY" not in str(safe.__cause__)
    assert "CANARY" not in rendered


def test_provider_and_safe_status_priority_is_identical():

    cases = [
        (RuntimeError("error code 400; HTTP 429"), "error code 400; HTTP 429"),
        (Exception("x"), "x"),
    ]

    class _Structured(Exception):
        def __init__(self, **attrs):
            for name, value in attrs.items():
                setattr(self, name, value)
            super().__init__("structured")

    cases += [
        (_Structured(code=400, http_status=429), "error code 400; HTTP 429"),
        (_Structured(code=1006), "no code here"),
        (_Structured(status=999), "429 Too Many Requests"),
    ]
    # Equality of two functions checks nothing: _provider_error_status delegates to
    # bot._exception_http_status (review 30.11.2026, round 8). We pin a specific priority:
    # structured http_status/status_code beats code, text yields a code only in explicit
    # form, values outside 100..599 are ignored.
    for exc, txt, expected in [
        (cases[0][0], cases[0][1], 429),
        (cases[1][0], cases[1][1], None),
        (cases[2][0], cases[2][1], 429),
        (cases[3][0], cases[3][1], None),
        (cases[4][0], cases[4][1], None),
        (_Structured(status_code=503), "upstream unavailable", 503),
        (_Structured(status_code=400), "HTTP 429 Too Many Requests", 400),
    ]:
        assert bot._exception_http_status(exc, txt) == expected, (exc, txt)
        assert lumen_commands._provider_error_status(exc, txt) == expected, (exc, txt)


def test_global_error_handler_logs_sanitized_exception(caplog):
    marker = "GLOBAL RAW PROVIDER TEXT"

    class _Event:
        exception = ValueError(marker)

    with caplog.at_level(logging.ERROR, logger="bot"):
        asyncio.run(bot.global_error_handler(_Event()))
    records = [record for record in caplog.records if "Global error handler" in record.message]
    assert len(records) == 1
    assert "ValueError" in str(records[0].exc_info[1])
    assert marker not in caplog.text


def _run_sentry_probe(script: str, tmp_path) -> str:
    root = pathlib.Path(bot.__file__).parent
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["SENTRY_DSN"] = ""
    env["BOT_LOG_PATH"] = str(tmp_path / "probe.log")
    env["STATE_DIR"] = str(tmp_path / "state")
    # The child process does not see pytest's in-process guard: any outbound attempt must hit
    # a dead port (round 10, critic F5).
    env["HTTP_PROXY"] = env["HTTPS_PROXY"] = "http://127.0.0.1:9"
    env["NO_PROXY"] = ""
    probe = tmp_path / "sentry_probe.py"
    probe.write_text(script, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(probe)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_sentry_log_event_has_no_raw_text_or_headers(tmp_path):
    # The real LoggingIntegration path: a log record with %s arguments and an exc_info chain.
    script = """
import json
import logging
import bot
import sentry_sdk
from sentry_sdk.transport import Transport

events = []
class CaptureTransport(Transport):
    def capture_envelope(self, envelope):
        events.append(envelope)

sentry_sdk.init(
    dsn="https://public@example.invalid/1",
    transport=CaptureTransport,
    **bot._sentry_init_options(),
)
try:
    try:
        raise ValueError("CAUSE RAWTEXT")
    except ValueError as inner:
        raise RuntimeError("OUTER RAWTEXT") from inner
except RuntimeError as exc:
    safe = bot._safe_exception(exc, "Provider error")
    logging.getLogger("bot").error(
        "chat CANARYCHAT987654321 failed: PROVIDER RAWTEXT",
        exc_info=(RuntimeError, safe, exc.__traceback__),
    )
sentry_sdk.flush()
assert len(events) == 1, len(events)
payload = events[0].items[0].payload.get_bytes()
event = json.loads(payload)
values = event["exception"]["values"]
assert [value["type"] for value in values] == ["ValueError", "RuntimeError"], values
assert values[1]["value"] == "RuntimeError (details redacted)", values
assert event["logentry"]["message"] == "Log message redacted", event["logentry"]
assert event["logentry"]["params"] == [], event["logentry"]
assert event["logentry"]["formatted"].startswith("RuntimeError"), event["logentry"]
assert b"RAWTEXT" not in payload
assert b"CANARYCHAT987654321" not in payload
print("LOGEVENT=ok")
"""
    assert "LOGEVENT=ok" in _run_sentry_probe(script, tmp_path)


def test_sentry_capture_drops_locals_and_source_context(tmp_path):
    # with_locals is gone in Sentry 3: locals and 5 source lines per frame are separate
    # data_collection switches, both on by default (review 30.11.2026).
    script = """
import json
import logging
import sys
import bot
import sentry_sdk
from sentry_sdk.transport import Transport

events = []


class CaptureTransport(Transport):
    def capture_envelope(self, envelope):
        events.append(envelope)


def failing(chat_text):
    return 1 / 0


sentry_sdk.init(
    dsn="https://public@example.invalid/1",
    transport=CaptureTransport,
    **bot._sentry_init_options(),
)
try:
    failing("USERMESSAGECANARYTEXT")
except ZeroDivisionError:
    logging.getLogger("bot").error("processing failed", exc_info=True)
sentry_sdk.flush()
assert len(events) == 1, len(events)
event = json.loads(events[0].items[0].payload.get_bytes())
frames = [
    frame
    for value in event["exception"]["values"]
    for frame in value.get("stacktrace", {}).get("frames", [])
]
assert frames, event
assert all(frame.get("vars") in (None, {}, []) for frame in frames), frames
assert all(frame.get("context_line") in (None, "") for frame in frames), frames
assert all(frame.get("pre_context") in (None, []) for frame in frames), frames
assert all(frame.get("post_context") in (None, []) for frame in frames), frames
payload = events[0].items[0].payload.get_bytes()
assert b"USERMESSAGECANARYTEXT" not in payload
assert b"return 1 / 0" not in payload
print("FRAMES=clean")
"""
    assert "FRAMES=clean" in _run_sentry_probe(script, tmp_path)


def test_sdk_collects_locals_and_source_context_without_our_options(tmp_path):
    # Positive control: the same probe without the privacy options must show the leak,
    # otherwise the previous test would pass for the wrong reason.
    script = """
import json
import logging
import bot
import sentry_sdk
from sentry_sdk.transport import Transport

events = []


class CaptureTransport(Transport):
    def capture_envelope(self, envelope):
        events.append(envelope)


def failing(chat_text):
    return 1 / 0


options = bot._sentry_init_options()
options["before_send"] = None
options["data_collection"] = {
    **options["data_collection"],
    "stack_frame_variables": True,
    "frame_context_lines": 5,
}
sentry_sdk.init(dsn="https://public@example.invalid/1", transport=CaptureTransport, **options)
try:
    failing("USERMESSAGECANARYTEXT")
except ZeroDivisionError:
    logging.getLogger("bot").error("processing failed", exc_info=True)
sentry_sdk.flush()
payload = events[0].items[0].payload.get_bytes()
assert b"USERMESSAGECANARYTEXT" in payload, payload
assert b"return 1 / 0" in payload, payload
print("FRAMES=leaky")
"""
    assert "FRAMES=leaky" in _run_sentry_probe(script, tmp_path)


# Round 5: voice/image refund arithmetic, proxy state machine, quota days

_WAV_STUB = b"RIFF" + b"\x00" * 4 + b"WAVEfmt " + b"\x00" * 64


def _tts_script(monkeypatch, results, nchunks, reply_mode="record"):
    """N chunks, a scripted send_voice outcome, and a knob for _safe_reply.

    Patching stays narrow on purpose: the real _tg_call keeps working, so the "unknown
    outcome" branch is reached the way production reaches it."""
    from lumen import commands as lumen_commands
    from tests.bot_test_helpers import _FakeVoiceBot

    monkeypatch.setattr(
        lumen_commands, "_split_tts_chunks",
        lambda text, limit: [f"chunk {i}" for i in range(nchunks)],
    )

    async def fake_synth(text):
        return (_WAV_STUB, "speech.ogg", 5)

    monkeypatch.setattr(lumen_commands, "_synthesize_tts_voice", fake_synth)
    notices = []

    async def fake_reply(message, text, **kwargs):
        if reply_mode == "raise":
            raise RuntimeError("reply exploded")
        if reply_mode == "cancel":
            raise asyncio.CancelledError()
        notices.append(text)

    monkeypatch.setattr(lumen_rich, "_safe_reply", fake_reply)

    class _ScriptedVoiceBot(_FakeVoiceBot):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def send_voice(self, **kwargs):
            self.calls += 1
            outcome = results[min(self.calls, len(results)) - 1]
            if outcome == "unknown":
                raise json.JSONDecodeError("Expecting value", "<html>", 0)
            if outcome == "ok":
                return SimpleNamespace()
            return outcome

    fake_bot = _ScriptedVoiceBot()
    monkeypatch.setattr(APP, "bot", fake_bot)
    return fake_bot, notices


def _daily_case(monkeypatch, uid, chat_id, message_id):
    from tests.bot_test_helpers import _FakeIncomingMessage
    saved_day = lumen_quotas.GLOBAL_QUOTA.get("quota_day")
    lumen_quotas.GLOBAL_QUOTA["quota_day"] = lumen_state_storage._current_quota_day()
    lumen_quotas.GLOBAL_QUOTA.setdefault("user_daily", {}).pop(str(uid), None)
    monkeypatch.setattr(
        lumen_transport_calls, "_tg_proxy_breaker",
        lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=50),
    )
    incoming = _FakeIncomingMessage(chat_id)
    incoming.message_id = message_id
    incoming.from_user = SimpleNamespace(id=uid)
    return incoming, saved_day


def _daily_cleanup(uid, chat_id, saved_day):
    lumen_quotas.GLOBAL_QUOTA["quota_day"] = saved_day
    lumen_quotas.GLOBAL_QUOTA.setdefault("user_daily", {}).pop(str(uid), None)
    lumen_chat_state.chat_state.pop(chat_id, None)


def test_inline_tts_partial_send_charges_delivered_chunks_once(monkeypatch):
    # 4 chunks reserved, 2 delivered, the 3rd failed for sure, then _safe_reply raises.
    # The second refund used to hand the same chunks back, so two voices in the chat were
    # charged zero (review 30.11.2026).
    uid, chat_id = 777501, 999901
    incoming, saved_day = _daily_case(monkeypatch, uid, chat_id, 12360)
    fake_bot, notices = _tts_script(monkeypatch, ["ok", "ok", None], 4, "raise")
    try:
        with pytest.raises(RuntimeError):
            asyncio.run(lumen_commands.inline_tts(incoming, "text"))
        entry = lumen_quotas._user_daily_peek(uid) or {}
        assert (entry.get("total"), entry.get("tts")) == (2, 2)
        assert fake_bot.calls == 3
    finally:
        _daily_cleanup(uid, chat_id, saved_day)


def test_inline_tts_cancel_during_error_reply_keeps_delivered_chunks(monkeypatch):
    # Same script, but the notice task is cancelled: delivered chunks stay charged.
    uid, chat_id = 777502, 999902
    incoming, saved_day = _daily_case(monkeypatch, uid, chat_id, 12361)
    fake_bot, notices = _tts_script(monkeypatch, ["ok", "ok", None], 4, "cancel")
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(lumen_commands.inline_tts(incoming, "text"))
        entry = lumen_quotas._user_daily_peek(uid) or {}
        assert (entry.get("total"), entry.get("tts")) == (2, 2)
    finally:
        _daily_cleanup(uid, chat_id, saved_day)


def test_inline_tts_over_limit_text_is_refused_before_any_spend(monkeypatch):
    # Round 10, critic F4: the previous test repeated its neighbor and pinned nothing. Here —
    # the TTS_MAX_PARTS contract: nine chunks are rejected BEFORE generation, and the user does not pay
    # for text the bot never even started voicing.
    from lumen import commands as lumen_commands
    uid, chat_id = 777503, 999903
    incoming, saved_day = _daily_case(monkeypatch, uid, chat_id, 12362)
    fake_bot, notices = _tts_script(monkeypatch, ["ok"] * 9, 9)
    try:
        asyncio.run(lumen_commands.inline_tts(incoming, "text"))
        assert lumen_commands.TTS_MAX_PARTS == 5
        assert fake_bot.calls == 0, fake_bot.calls
        assert lumen_quotas._user_daily_peek(uid) in (None, {}), lumen_quotas._user_daily_peek(uid)
        assert len(notices) == 1, notices
    finally:
        _daily_cleanup(uid, chat_id, saved_day)


def test_inline_tts_unknown_middle_chunk_stops_chain_and_reports_cut(monkeypatch):
    # Chunk 2 may already be in the chat: it stays charged, chunk 3 is not sent, and the
    # user gets an honest "only the beginning" notice instead of more torn audio.
    uid, chat_id = 777504, 999904
    incoming, saved_day = _daily_case(monkeypatch, uid, chat_id, 12363)
    lumen_chat_state.get_state(chat_id)["lang"] = "ru"
    fake_bot, notices = _tts_script(monkeypatch, ["ok", "unknown", "ok"], 3)
    try:
        asyncio.run(lumen_commands.inline_tts(incoming, "text"))
        entry = lumen_quotas._user_daily_peek(uid) or {}
        assert (entry.get("total"), entry.get("tts")) == (2, 2)
        assert fake_bot.calls == 2
        assert notices == [lumen_chat_state._t(chat_id, "tts_shortened")]
    finally:
        _daily_cleanup(uid, chat_id, saved_day)


def test_inline_tts_unknown_last_chunk_stays_silent(monkeypatch):
    # The whole text was attempted, and whether Telegram accepted it is unknown: neither an
    # error nor a "cut" claim would be honest here (review 30.11.2026).
    uid, chat_id = 777505, 999905
    incoming, saved_day = _daily_case(monkeypatch, uid, chat_id, 12364)
    fake_bot, notices = _tts_script(monkeypatch, ["unknown"], 1)
    try:
        asyncio.run(lumen_commands.inline_tts(incoming, "text"))
        entry = lumen_quotas._user_daily_peek(uid) or {}
        assert (entry.get("total"), entry.get("tts")) == (1, 1)
        assert notices == []
    finally:
        _daily_cleanup(uid, chat_id, saved_day)


def _draw_env(monkeypatch):
    """One fake image provider; inline_draw gets prepared_prompt so the LLM step is skipped."""
    async def gen(session, prompt, timeout_sec=None, **_):
        gen.prompts.append(prompt)
        return b"\x89PNG fake bytes"

    gen.prompts = []
    monkeypatch.setattr(lumen_images, "image_provider_names", lambda: ("pollinations",))
    monkeypatch.setattr(lumen_images, "_pollinations_text_to_image", gen)
    return gen


def _draw_case(monkeypatch, uid, chat_id, message_id, photo_bot, tg_call=None):
    incoming, saved_day = _daily_case(monkeypatch, uid, chat_id, message_id)
    monkeypatch.setattr(APP, "bot", photo_bot)
    if tg_call is not None:
        monkeypatch.setattr(lumen_transport, "_tg_call", tg_call)
    return incoming, saved_day


def test_inline_draw_caption_follows_the_sent_prompt_not_the_user_text(monkeypatch):
    # A short description of a long request is sent whole, so the "prompt was truncated"
    # caption used to lie (review 30.11.2026).
    from lumen import commands as lumen_commands

    uid, chat_id = 777506, 999906
    captured = {}

    class _PhotoBot:
        async def send_photo(self, **kwargs):
            captured["caption"] = kwargs.get("caption")
            return SimpleNamespace(message_id=42, photo=[SimpleNamespace(file_id="f1")])

    gen = _draw_env(monkeypatch)
    incoming, saved_day = _draw_case(monkeypatch, uid, chat_id, 7, _PhotoBot())
    try:
        asyncio.run(lumen_commands.inline_draw(
            incoming, "describe this " * 400, prepared_prompt="a cat sitting on a mat",
        ))
        assert captured["caption"] is None
        assert gen.prompts == ["a cat sitting on a mat"]
    finally:
        _daily_cleanup(uid, chat_id, saved_day)


def test_inline_draw_long_description_is_clipped_and_announced(monkeypatch):
    from lumen import commands as lumen_commands
    from lumen import images as lumen_images

    uid, chat_id = 777507, 999907
    captured = {}

    class _PhotoBot:
        async def send_photo(self, **kwargs):
            captured["caption"] = kwargs.get("caption")
            return SimpleNamespace(message_id=43, photo=[SimpleNamespace(file_id="f2")])

    gen = _draw_env(monkeypatch)
    incoming, saved_day = _draw_case(monkeypatch, uid, chat_id, 8, _PhotoBot())
    try:
        asyncio.run(lumen_commands.inline_draw(
            incoming, "cat", prepared_prompt="word " * 400,
        ))
        assert captured["caption"] == lumen_chat_state._t(
            chat_id, "draw_truncated", limit=lumen_images.IMAGE_PROMPT_MAX_CHARS,
        )
        assert len(gen.prompts[0]) <= lumen_images.IMAGE_PROMPT_MAX_CHARS
    finally:
        _daily_cleanup(uid, chat_id, saved_day)


def test_prepare_draw_prompt_leaves_clipping_to_the_sender(monkeypatch):
    # Clipping inside _prepare_draw_prompt made the caller measure the cap against a string
    # it never sends; now the cap is applied once, in inline_draw.
    import time
    from lumen import commands as lumen_commands
    from lumen import images as lumen_images

    long_answer = "word " * 400

    async def fake_llm(system, user_text, deadline, **kwargs):
        return long_answer

    monkeypatch.setattr(lumen_commands, "_draw_llm_description", fake_llm)
    prepared = asyncio.run(lumen_commands._prepare_draw_prompt(
        "cat", time.monotonic() + 60,
    ))
    assert len(prepared) > lumen_images.IMAGE_PROMPT_MAX_CHARS


def test_inline_draw_unknown_send_keeps_slot_and_previous_anchor(monkeypatch):
    # _TG_UNKNOWN means the photo may be in the chat while we hold no message object:
    # committing the state as a success overwrote the anchor and emptied the versions.
    from lumen import commands as lumen_commands

    uid, chat_id = 777508, 999908

    class _PhotoBot:
        async def send_photo(self, **kwargs):
            return SimpleNamespace()

    fake = _PhotoBot()

    async def unknown_tg_call(method, *args, **kwargs):
        # Bound methods are rebuilt on every attribute access: compare with ==, not is.
        if method == fake.send_photo:
            return lumen_transport_calls._TG_UNKNOWN
        return None

    gen = _draw_env(monkeypatch)
    incoming, saved_day = _draw_case(monkeypatch, uid, chat_id, 9, fake, unknown_tg_call)
    state = lumen_chat_state.get_state(chat_id)
    state["last_drawn_message_id"] = 111
    state["last_draw_prompt"] = "old cat"
    try:
        assert asyncio.run(lumen_commands.inline_draw(
            incoming, "cat", prepared_prompt="a cat sitting on a mat",
        )) is True
        assert state["last_drawn_message_id"] == 111
        assert state["last_draw_prompt"] == "old cat"
        entry = lumen_quotas._user_daily_peek(uid) or {}
        assert (entry.get("total"), entry.get("draw")) == (1, 1)
        assert len(gen.prompts) == 1
    finally:
        _daily_cleanup(uid, chat_id, saved_day)


def test_inline_draw_send_exception_keeps_the_personal_slot(monkeypatch):
    # An exception escaping _tg_call means the request had already left: only None is a
    # definite non-delivery, so the slot stays charged (review 30.11.2026).
    from lumen import commands as lumen_commands

    uid, chat_id = 777509, 999909
    notices = []

    class _PhotoBot:
        async def send_photo(self, **kwargs):
            return SimpleNamespace()

    fake = _PhotoBot()

    async def raising_tg_call(method, *args, **kwargs):
        if method == fake.send_photo:
            raise TypeError("send bug")
        return None

    async def fake_reply(message, text, **kwargs):
        notices.append(text)

    gen = _draw_env(monkeypatch)
    incoming, saved_day = _draw_case(monkeypatch, uid, chat_id, 10, fake, raising_tg_call)
    monkeypatch.setattr(lumen_rich, "_safe_reply", fake_reply)
    try:
        asyncio.run(lumen_commands.inline_draw(
            incoming, "cat", prepared_prompt="a cat sitting on a mat",
        ))
        entry = lumen_quotas._user_daily_peek(uid) or {}
        assert (entry.get("total"), entry.get("draw")) == (1, 1)
        assert len(gen.prompts) == 1
    finally:
        _daily_cleanup(uid, chat_id, saved_day)


def test_tg_call_timeouts_and_disconnects_trip_the_breaker(monkeypatch):
    # note_failure() returns the trip flag, and _tg_call dropped it: a silent proxy never
    # rotated and never paused, although the comment promised exactly that (30.11.2026).
    from aiogram.exceptions import TelegramNetworkError

    notified = []

    async def fake_notify(text, **kwargs):
        notified.append(text)

    monkeypatch.setattr(lumen_transport_calls, "_TELEGRAM_PROXY_CANDIDATES", [])
    monkeypatch.setattr(lumen_chat_state, "_notify_owner", fake_notify)
    breaker = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=2)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", breaker)

    async def timeout_send(**kwargs):
        raise asyncio.TimeoutError("silent proxy")

    res = asyncio.run(lumen_transport._tg_call(timeout_send, retries=0))
    assert lumen_transport._tg_outcome_unknown(res)
    assert breaker.consecutive_failures == 1
    assert not breaker.is_down(bot.time.monotonic())
    asyncio.run(lumen_transport._tg_call(timeout_send, retries=0))
    assert breaker.is_down(bot.time.monotonic()), "автомат не открылся по таймаутам"
    assert len(notified) == 1

    breaker.consecutive_failures = 0
    breaker.down_until = 0.0

    async def reset_send(**kwargs):
        raise TelegramNetworkError(method=SimpleNamespace(), message="Connection reset by peer")

    asyncio.run(lumen_transport._tg_call(reset_send, retries=0))
    asyncio.run(lumen_transport._tg_call(reset_send, retries=0))
    assert breaker.is_down(bot.time.monotonic()), "автомат не открылся по разрывам"


def test_user_daily_record_after_rollover_charges_the_new_day():
    # A reservation of yesterday must not "consume" today's counter: it claimed the slot,
    # wrote nothing, and its refund was blocked by the day check.
    import lumen.quotas as lq

    uid = 777510
    lumen_quotas.GLOBAL_QUOTA.setdefault("user_daily", {}).pop(str(uid), None)
    saved_day = lq.GLOBAL_QUOTA.get("quota_day")
    lq.GLOBAL_QUOTA["quota_day"] = lumen_state_storage._current_quota_day()
    reservation = lq._UserDailyReservation(uid, "2020-01-01", 1, 0, 0)
    token = lq._user_daily_reservation.set(reservation)
    try:
        lq._record_user_daily(uid, gemini=True)
        entry = lumen_quotas._user_daily_peek(uid) or {}
        assert entry.get("total") == 1, "вчерашний резерв съел сегодняшнее списание"
        assert entry.get("gemini") == 1
        assert reservation.claimed is False
    finally:
        lq._user_daily_reservation.reset(token)
        lumen_quotas.GLOBAL_QUOTA["quota_day"] = saved_day
        lumen_quotas.GLOBAL_QUOTA.setdefault("user_daily", {}).pop(str(uid), None)


def test_quota_day_change_breaks_the_check_throttle(monkeypatch):
    import time as _time
    import lumen.quotas as lq

    uid = 777511
    saved_day = lq.GLOBAL_QUOTA.get("quota_day")
    saved_ts = lq._last_quota_check_monotonic
    saved_due = lq._quota_rollover_due_mono
    saved_bucket = dict(lq.GLOBAL_QUOTA.get("user_daily", {}))
    monkeypatch.setattr(lumen_state_storage, "_current_quota_day", lambda: "2026-11-30")
    monkeypatch.setattr(lumen_state_storage, "_quota_day_reset_in_sec", lambda: 43200.0)
    lq.GLOBAL_QUOTA["quota_day"] = "2026-11-29"
    lq.GLOBAL_QUOTA.setdefault("user_daily", {})[str(uid)] = {
        "total": 99, "gemini": 9, "tts": 0, "draw": 0, "bonus": 0,
    }
    lq._last_quota_check_monotonic = _time.monotonic()
    try:
        # Midnight has already come: the one-minute throttle may not keep yesterday's counters
        # and refuse a person whose limit was reset ("used 99, resets in 0h0m").
        lq._quota_rollover_due_mono = _time.monotonic() - 1.0
        lq._user_daily_peek(uid)
        assert lq.GLOBAL_QUOTA["quota_day"] == "2026-11-30"
        assert (lumen_quotas._user_daily_peek(uid) or {}).get("total", 0) == 0
        # Recharge happens at real midnight, not on the throttle interval: otherwise the first peek
        # after midnight within a minute serves yesterday's counters again.
        assert lq._quota_rollover_due_mono >= _time.monotonic() + 43200.0 - 5.0, lq._quota_rollover_due_mono
        # And while the rollover is still ahead, the throttle keeps working.
        lq.GLOBAL_QUOTA["quota_day"] = "2026-11-29"
        lq._last_quota_check_monotonic = _time.monotonic()
        lq._quota_rollover_due_mono = _time.monotonic() + 1000.0
        lq._user_daily_peek(uid)
        assert lq.GLOBAL_QUOTA["quota_day"] == "2026-11-29", "троттл сломан досрочной проверкой"
    finally:
        lq.GLOBAL_QUOTA["quota_day"] = saved_day
        lq._last_quota_check_monotonic = saved_ts
        lq._quota_rollover_due_mono = saved_due
        lq.GLOBAL_QUOTA["user_daily"] = saved_bucket


def test_draw_prompt_ascii_folds_fraction_slash():
    # NFKD turns ½ into "1 U+2044 2", and the ascii-ignore step ate the slash: one cup
    # became a dozen (review 30.11.2026).
    from lumen import commands as lumen_commands
    assert lumen_commands._draw_prompt_ascii("a \u00bd cup") == "a 1/2 cup"


def test_draw_prompt_keeps_letters_when_folding_drops_them():
    from lumen import commands as lumen_commands
    assert lumen_commands._draw_prompt_ascii("café") == "cafe"
    assert lumen_commands._draw_prompt_ascii("кот в шляпе") == "кот в шляпе"


def test_clean_draw_answer_exposes_the_none_sentinel_and_new_refusals():
    # Markdown wrappers and a stacked preamble hid "NONE" from the caller's sentinel check,
    # so a marked refusal reached the image provider as a prompt (review 30.11.2026).
    import re
    from lumen import commands as lumen_commands
    cleaned = lumen_commands._clean_draw_answer("**Here is the prompt:** NONE")
    assert cleaned == "NONE"
    assert re.match(r"^NONE\b", cleaned.upper())
    assert lumen_commands._meta_refusal("**I must decline that request.**") is True
    assert lumen_commands._meta_refusal("`As an AI, I cannot help.`") is True
    assert lumen_commands._meta_refusal("a cat wearing a hat") is False


def test_clean_draw_answer_strips_preamble_but_keeps_the_subject():
    from lumen import commands as lumen_commands
    assert lumen_commands._clean_draw_answer("**Sure:** a red cat") == "a red cat"
    # The window may not swallow a comma: the subject of the scene is behind it.
    kept = lumen_commands._clean_draw_answer(
        "Sure, a ginger cat holding a sign that reads: HELP THE BIRDS"
    )
    # The lead-in is stripped up to a strong separator; the subject after it remains intact:
    # older rule cut at the first colon and left only "HELP THE BIRDS" (review 30.11.2026,
    # V1 + round 9 panel).
    assert kept == "a ginger cat holding a sign that reads: HELP THE BIRDS", kept
    for source, expected in (
        # The label starts with a marker and contains the whole subject inside — it must not be stripped.
        ("Prompt engineer at a workstation holding a sign: 'draw me' in neon letters",
         "Prompt engineer at a workstation holding a sign: 'draw me' in neon letters"),
        ("Description of a Victorian street: gas lamps, wet cobblestones, a lone figure",
         "Description of a Victorian street: gas lamps, wet cobblestones, a lone figure"),
        ("Here is the prompt, a ginger cat holding a sign that reads: HELP THE BIRDS",
         "a ginger cat holding a sign that reads: HELP THE BIRDS"),
        ("Sure — the cat image: golden light", "the cat image: golden light"),
        ("Конечно — рыжий кот: спит", "рыжий кот: спит"),
        ("Image of a red fox: with a hat", "Image of a red fox: with a hat"),
        ("Вот картинка лисы: спящий кот", "Вот картинка лисы: спящий кот"),
    ):
        assert lumen_commands._clean_draw_answer(source) == expected, source


def _r6_breaker(monkeypatch, mode: str) -> tuple[object, list]:
    """Fresh state machine + proxy rotation stub that fails on demand (review 30.11.2026)."""
    breaker = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=1)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", breaker)
    monkeypatch.setattr(lumen_transport_calls, "_TELEGRAM_PROXY_CANDIDATES", [])
    notified: list = []

    async def rot():
        if mode == "rotation":
            raise RuntimeError("bad candidate url")
        if mode == "rotation_cancel":
            raise asyncio.CancelledError()
        return False

    async def notify(text):
        if mode == "notify":
            raise RuntimeError("owner unreachable")
        notified.append(text)

    monkeypatch.setattr(lumen_transport_calls, "_rotate_telegram_proxy", rot)
    monkeypatch.setattr(lumen_chat_state, "_notify_owner", notify)
    return breaker, notified


def test_proxy_failure_handler_stays_total(monkeypatch):
    # An exception from rotation or notification must not escape _tg_call
    # (callers lose the None/_TG_UNKNOWN tri-state) and cancel the breaker pause.
    for mode in ("none", "rotation", "notify"):
        breaker, notified = _r6_breaker(monkeypatch, mode)

        async def garbage_send(**_kwargs):
            raise ValueError("failed to decode proxy json")

        res = asyncio.run(lumen_transport._tg_call(garbage_send, retries=0))
        assert lumen_transport._tg_outcome_unknown(res), mode
        assert breaker.is_down(bot.time.monotonic()), f"пауза не выставлена при mode={mode}"
        assert len(notified) == (0 if mode == "notify" else 1), mode


def test_proxy_failure_handler_keeps_cancellation(monkeypatch):
    # We do not swallow cancellation, but the pause must be set before leaving the handler.
    breaker, _notified = _r6_breaker(monkeypatch, "rotation_cancel")

    async def garbage_send(**_kwargs):
        raise ValueError("failed to decode proxy json")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(lumen_transport._tg_call(garbage_send, retries=0))
    assert breaker.is_down(bot.time.monotonic())


def test_clean_draw_answer_protects_the_subject_and_strips_labels():
    # The lead-in is stripped only as a label: previously the window up to the colon ate the object in
    # "Sure — the cat image: golden light" and did not strip "Sure, here is the prompt: NONE"
    # (review 30.11.2026, V1).
    import lumen.commands as lc

    assert lc._clean_draw_answer("**Here is the prompt:** NONE") == "NONE"
    assert lc._clean_draw_answer("Sure, here is the prompt: NONE") == "NONE"
    assert lc._clean_draw_answer("Sure! The prompt is: NONE") == "NONE"
    assert lc._clean_draw_answer("**Sure:** a red cat") == "a red cat"
    assert lc._clean_draw_answer("Of course, here is the description: a red fox") == "a red fox"
    assert lc._clean_draw_answer("Sure \u2014 here is your prompt: a cat") == "a cat"
    assert lc._clean_draw_answer(
        "Sure, a ginger cat holding a sign that reads: HELP THE BIRDS"
    ) == "a ginger cat holding a sign that reads: HELP THE BIRDS"
    kept = lc._clean_draw_answer("Sure-footed mountain goat at dawn: golden light, 16:9")
    assert kept == "Sure-footed mountain goat at dawn: golden light, 16:9"
    # Only an interjection with a dash is stripped: «рыжий кот» remains the subject (round 9).
    assert lc._clean_draw_answer("Конечно \u2014 рыжий кот: спит") == "рыжий кот: спит"
    assert lc._draw_none_sentinel("Sure, whatever the case: NONE") is True
    assert lc._draw_none_sentinel("a cat sleeping with none of the dogs") is False


@pytest.mark.parametrize("answer", [
    "Sure, here is the prompt: NONE", "Sure.", "Ok!", "Конечно!",
])
def test_draw_description_rejects_sentinel_behind_a_preamble_and_bare_acks(monkeypatch, answer):
    # NONE after a long lead-in and a one-interjection reply: previously both went to
    # the provider as a description (review 30.11.2026, V1).
    from lumen import commands as lumen_commands
    from lumen import router_config as lumen_router_config

    monkeypatch.setattr(lumen_router_config, "_munito_active", lambda: True)
    monkeypatch.setattr(lumen_router_config, "_munito_payload_extras", lambda: {})
    monkeypatch.setattr(lumen_commands, "_description_budget_left", lambda: True)
    monkeypatch.setattr(lumen_commands, "_note_description_call", lambda: None)
    recorded = []
    monkeypatch.setattr(lumen_quotas, "_record_quota_usage", lambda *args, **kwargs: recorded.append(args))

    async def fake_request(*_args, **_kwargs):
        return {"choices": [{"message": {"content": answer}}]}

    monkeypatch.setattr(lumen_routes, "_munito_request", fake_request)
    result = asyncio.run(lumen_commands._draw_llm_description(
        "system", "нарисуй рыжего кота",
        bot.time.monotonic() + 10, timeout_sec=5, temperature=0.4, max_tokens=50,
    ))
    assert result == "", answer
    assert recorded == []


def test_strip_draw_markup_keeps_a_minus_before_a_digit():
    # A dash/period before a number is a sign, not a list marker: "-4 degrees morning light" lost
    # its minus (review 30.11.2026, V1).
    import lumen.commands as lc

    assert lc._clean_draw_answer("-4 degrees morning light") == "-4 degrees morning light"
    assert lc._clean_draw_answer("- golden light over a lake") == "golden light over a lake"


def test_rate_limit_outcome_survives_a_bare_chained_cause():
    # `raise exc from primary_error` yields an outer HTTP 429 and an inner TypeError with no
    # status: previously the last node erased the found limit, and the minute TTS cooldown was not
    # set (review 30.11.2026, V4).
    import lumen.commands as lc

    exc = RuntimeError("HTTP 429 Too Many Requests")
    assert lc._is_rate_limit_outcome(exc, "HTTP 429 Too Many Requests") is True
    exc.__cause__ = TypeError("sdk bug")
    assert lc._is_rate_limit_outcome(exc, "HTTP 429 Too Many Requests") is True


def _r6b_quota_state(lq):
    return {
        "quota_day": lq.GLOBAL_QUOTA.get("quota_day"),
        "user_daily": dict(lq.GLOBAL_QUOTA.get("user_daily") or {}),
        "check": lq._last_quota_check_monotonic,
        "due": lq._quota_rollover_due_mono,
    }


def _r6b_quota_restore(lq, saved):
    lq.GLOBAL_QUOTA["quota_day"] = saved["quota_day"]
    lq.GLOBAL_QUOTA["user_daily"] = saved["user_daily"]
    lq._last_quota_check_monotonic = saved["check"]
    lq._quota_rollover_due_mono = saved["due"]


def test_refund_user_daily_keeps_the_token_when_the_snapshot_is_gone(monkeypatch, caplog):
    # Token decrement before snapshot check: the reserve was considered repaid, the counter — written off
    # forever (review 30.11.2026, V2).
    import copy
    import lumen.quotas as lq

    uid = 777520
    saved = copy.deepcopy(_r6b_quota_state(lq))
    monkeypatch.setattr(lq, "_user_daily_peek", lambda user_id: None)
    reservation = lq._UserDailyReservation(uid, lumen_state_storage._current_quota_day(), 1, 1, 0)
    try:
        with caplog.at_level(logging.WARNING, logger="bot"):
            lq._refund_user_daily(uid, reservation=reservation, total=1, tts=1)
        assert reservation.total == 1
        assert reservation.tts == 1
        assert any("refund skipped" in record.getMessage() and "entry_missing" in record.getMessage()
                   for record in caplog.records)
    finally:
        _r6b_quota_restore(lq, saved)


def test_record_user_daily_settles_the_day_before_the_reservation_branch():
    # Window between midnight and the nearest reset (60 s throttle): yesterday's reserve
    # matched GLOBAL_QUOTA, gemini/tts were written to the new day, and total was not charged
    # at all (review 30.11.2026, V3).
    import copy
    import lumen.quotas as lq

    uid = 777521
    saved = copy.deepcopy(_r6b_quota_state(lq))
    yesterday = "2020-01-01"
    try:
        lq.GLOBAL_QUOTA["quota_day"] = yesterday
        lq.GLOBAL_QUOTA.setdefault("user_daily", {})[str(uid)] = {
            "total": 1, "gemini": 0, "tts": 0, "draw": 0,
        }
        lq._last_quota_check_monotonic = bot.time.monotonic()
        lq._quota_rollover_due_mono = bot.time.monotonic() + 3600.0
        reservation = lq._UserDailyReservation(uid, yesterday, 1, 0, 0)
        token = lq._user_daily_reservation.set(reservation)
        try:
            lq._record_user_daily(uid, gemini=True, tts=True)
        finally:
            lq._user_daily_reservation.reset(token)
        entry = lq._user_daily_peek(uid) or {}
        assert entry.get("total") == 1, "вчерашний резерв обнулил сегодняшнее списание"
        assert entry.get("gemini") == 1
        assert entry.get("tts") == 1
        assert reservation.claimed is False
    finally:
        _r6b_quota_restore(lq, saved)


class _R6BAudio:
    def __init__(self, data, mime="audio/wav"):
        self.data = data
        self.mime_type = mime


def test_gemini_tts_empty_audio_is_not_recorded_as_success():
    # on_model_success was before audio extraction: a malformed 200 reset the model's set
    # 429 cooldown and spent the daily limit (review 30.11.2026, V4).
    from lumen.tts import _gemini_tts_bytes as synth

    success = []

    class _Interactions:
        async def create(self, **kwargs):
            return SimpleNamespace(output_audio=_R6BAudio(b""), candidates=[])

    client = SimpleNamespace(aio=SimpleNamespace(interactions=_Interactions()))
    with pytest.raises(RuntimeError):
        asyncio.run(synth(
            client, "текст", tts_models=["m1"],
            is_rate_limit_error=lambda e: False,
            on_model_exhausted=lambda m: None,
            on_model_success=success.append,
        ))
    assert success == []


def test_gemini_tts_padding_only_payload_does_not_become_silent_voice():
    # base64 "==" decodes to zero bytes, and pcm_to_wav makes a valid
    # 44-byte RIFF out of them: a silent voice message went to chat (review 30.11.2026, V4).
    from lumen.tts import _gemini_tts_bytes as synth

    success = []

    class _Interactions:
        async def create(self, **kwargs):
            return SimpleNamespace(output_audio=_R6BAudio("=="), candidates=[])

    client = SimpleNamespace(aio=SimpleNamespace(interactions=_Interactions()))
    with pytest.raises(RuntimeError):
        asyncio.run(synth(
            client, "текст", tts_models=["m1"],
            is_rate_limit_error=lambda e: False,
            on_model_exhausted=lambda m: None,
            on_model_success=success.append,
        ))
    assert success == []


def test_gemini_tts_attribute_error_still_uses_the_fallback():
    # Narrowed except to TypeError: an AttributeError from inside Interactions gave the
    # generate_content fallback no chance (review 30.11.2026, V4).
    from lumen.tts import _gemini_tts_bytes as synth

    wav = b"RIFF" + b"\x00" * 4 + b"WAVEfmt " + b"\x00" * 64

    class _Interactions:
        async def create(self, **kwargs):
            raise AttributeError("no such field")

    class _Models:
        async def generate_content(self, **kwargs):
            return SimpleNamespace(output_audio=_R6BAudio(wav), candidates=[])

    client = SimpleNamespace(aio=SimpleNamespace(interactions=_Interactions(), models=_Models()))
    result = asyncio.run(synth(
        client, "текст", tts_models=["m1"],
        is_rate_limit_error=lambda e: False,
        on_model_exhausted=lambda m: None,
        on_model_success=lambda m: None,
    ))
    assert result[0] == wav
    assert result[2] == "m1"


def test_stats_event_survives_between_two_lazy_day_checks(monkeypatch):
    # A pin, not a regression: an event recorded between two lazy accesses to
    # _stats_entry within one day must survive. The throttle is not involved here (same day);
    # the day-change window is covered by a separate test below (review 30.11.2026, V2, round 8).
    from lumen import quotas as lumen_quotas
    snapshot = {k: lumen_quotas.GLOBAL_QUOTA.get(k) for k in ("quota_day", "stats", "user_daily")}
    throttle = (lumen_quotas._last_quota_check_monotonic, lumen_quotas._quota_rollover_due_mono)
    monkeypatch.setattr(lumen_chat_state, "mark_quota_dirty", lambda *a, **k: None)
    try:
        lumen_quotas.GLOBAL_QUOTA["quota_day"] = lumen_state_storage._current_quota_day()
        lumen_quotas.GLOBAL_QUOTA["stats"] = {field: 0 for field in lumen_quotas._STATS_FIELDS}
        now = __import__("time").monotonic()
        lumen_quotas._last_quota_check_monotonic = now
        lumen_quotas._quota_rollover_due_mono = now + 86400.0
        lumen_quotas._record_stats_event("fallbacks")
        # Throttle unblocking happens by itself on the next access of the same day.
        lumen_quotas._last_quota_check_monotonic = 0.0
        lumen_quotas._quota_rollover_due_mono = 0.0
        entry = lumen_chat_state._stats_entry()
        assert entry["fallbacks"] == 1, entry
        assert entry["messages_received"] == 0, entry
    finally:
        for key, value in snapshot.items():
            if value is None:
                lumen_quotas.GLOBAL_QUOTA.pop(key, None)
            else:
                lumen_quotas.GLOBAL_QUOTA[key] = value
        lumen_quotas._last_quota_check_monotonic, lumen_quotas._quota_rollover_due_mono = throttle


def test_gemini_tts_log_failure_does_not_stop_failover(monkeypatch, caplog):
    # An exception from the logging path aborted the block before flag/is_rate_limit_error/continue:
    # remaining models were not tried, cooldown was not set, and the caller wrote
    # a second event (review 30.11.2026, V4).
    import logging
    from lumen.tts import _gemini_tts_bytes as synth

    raised: list[BaseException] = []

    class _Interactions:
        async def create(self, **kwargs):
            exc = ValueError("provider exploded " + kwargs["model"])
            raised.append(exc)
            raise exc

    client = SimpleNamespace(aio=SimpleNamespace(interactions=_Interactions()))
    exhausted: list[str] = []
    monkeypatch.setattr(bot, "_safe_exception", lambda *a, **k: (_ for _ in ()).throw(ValueError("sanitizer bug")))
    with caplog.at_level(logging.WARNING, logger="bot"):
        with pytest.raises(ValueError):
            asyncio.run(synth(
                client, "текст", tts_models=["m1", "m2"],
                is_rate_limit_error=lambda e: True,
                on_model_exhausted=exhausted.append,
                on_model_success=lambda m: None,
                is_expected_error=lambda e: False,
            ))
    assert exhausted == ["m1", "m2"], exhausted
    unexpected = [r for r in caplog.records if "Unexpected provider error" in r.getMessage()]
    assert len(unexpected) == 2, [r.getMessage() for r in unexpected]
    assert [r.levelno for r in unexpected] == [logging.ERROR, logging.ERROR]
    # The stamp is set before logging; otherwise the caller duplicated the Sentry event.
    assert len(raised) == 2
    assert all(getattr(exc, "_lumen_unexpected_logged", False) for exc in raised)


def test_every_secret_env_var_is_registered_for_redaction():
    """AGENTS.md requires registering a new secret variable in lumen_config._SECRET_NAMES."""
    import re

    root = pathlib.Path(__file__).resolve().parent.parent
    reader = re.compile(r"""(?:os\.getenv|os\.environ\.get|os\.environ\[)\s*\(?\s*['\"]([A-Z][A-Z0-9_]+)['\"]""")
    secret_like = re.compile(r"(_KEY|_TOKEN|_SECRET|_DSN|_SEED|_SALT|PASSWORD)$")
    read = set()
    for path in [root / "bot.py", root / "lumen/system_prompt.py", *sorted(root.glob("lumen/*.py"))]:
        read |= set(reader.findall(path.read_text(encoding="utf-8")))
    unregistered = {name for name in read if secret_like.search(name)} - set(lumen_config._SECRET_NAMES)
    assert not unregistered, "не маскируются: " + ", ".join(sorted(unregistered))


def test_secret_masking_threshold_is_the_registered_boundary(monkeypatch):
    # The threshold cuts off very short values (a one-letter token ate letters in
    # diagnostics), but at 8 it also applied to real keys: a short secret
    # was masked neither in /logs nor in Sentry, remaining registered in
    # _SECRET_NAMES (review 30.11.2026, round 10).
    assert lumen_config._MIN_SECRET_LEN == 4
    monkeypatch.delenv("LUMEN_PROXY_SECRET", raising=False)
    short = "s" * (lumen_config._MIN_SECRET_LEN - 1)
    exact = "s" * lumen_config._MIN_SECRET_LEN
    monkeypatch.setattr(lumen_config, "LUMEN_PROXY_SECRET", short, raising=False)
    assert short not in bot._current_log_secrets()
    monkeypatch.setattr(lumen_config, "LUMEN_PROXY_SECRET", exact, raising=False)
    assert exact in bot._current_log_secrets()


def test_safe_exception_is_total_against_hostile_properties():
    # SystemExit from a provider property aborted the logging path: an hourly tick killed the
    # maintenance loop, a chat handler did not reach a reply to the user, and the webhook returned 500
    # (review 30.11.2026, round 7).
    class _ExitProp(Exception):
        @property
        def status_code(self):
            raise SystemExit("hostile property")

    safe = bot._safe_exception(_ExitProp("boom"), "Tick")
    assert isinstance(safe, RuntimeError)
    assert "ExitProp" in str(safe), safe

    class _RaiseProp(Exception):
        @property
        def response(self):
            raise KeyboardInterrupt("hostile")

    assert isinstance(bot._safe_exception(_RaiseProp(), "Tick"), RuntimeError)

    # Cancellation must not be swallowed: otherwise Stop and shutdown stop working.
    class _CancelProp(Exception):
        @property
        def response(self):
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        bot._safe_exception(_CancelProp(), "Tick")


# Round 8: panel 1 (draw), panel 2 (revert), panel 3 (TTS), panel 4 (transport), quotas


def test_draw_none_sentinel_sees_a_line_break_and_a_long_preamble():
    import lumen.commands as lc

    # A rejection due to a newline and a long lead-in previously reached the provider as
    # a prompt: the label window did not cross "\n" and was limited to 80 characters
    # (review 30.11.2026, panel 1).
    assert lc._draw_none_sentinel("Sure!\nNONE") is True
    assert lc._draw_none_sentinel(
        "Sure! I will generate that picture for you right now, no problem at all: NONE") is True
    assert lc._draw_none_sentinel("**Sure!**\nNONE") is True
    # A multiline description without an interjection in the first line remains a description.
    assert lc._draw_none_sentinel("Minimalist composition\nNONE of the elements overlap") is False
    assert lc._draw_none_sentinel("A poster with the headline:\nNONE SHALL PASS") is False


def test_draw_prompt_gate_rejects_filler_and_keeps_short_edit_instructions(monkeypatch):
    import lumen.commands as lc

    def _patch(answer):
        async def fake(system, user_text, deadline, **kwargs):
            return answer

        monkeypatch.setattr(lc, "_draw_llm_description", fake)

    # Length gate calibrated for a scene description, so a 20-character chatter string passed it
    # and the picture was drawn from the model's own words instead of the user's subject.
    _patch("Sure, I can do that!")
    assert asyncio.run(lc._prepare_draw_prompt("рыжий кот спит", 0.0)) == "рыжий кот спит"
    _patch("A")
    assert asyncio.run(lc._prepare_draw_prompt("make it night", 0.0, edit=True)) == "make it night"
    _patch("OK then")
    assert asyncio.run(lc._prepare_draw_prompt("add a star", 0.0, edit=True)) == "add a star"
    # A short ASCII edit instruction is still accepted (comment 572-574).
    _patch("Make it night")
    assert asyncio.run(lc._prepare_draw_prompt("сделай ночным", 0.0, edit=True)) == "Make it night"


def test_clean_draw_answer_keeps_the_number_sign_and_balanced_quotes():
    import lumen.commands as lc

    assert lc._clean_draw_answer("#1 bestseller cover with a cat on it").startswith("#1 bestseller")
    assert lc._clean_draw_answer("#FF0000 red circle poster").startswith("#FF0000")
    assert lc._clean_draw_answer("# cat on a mat") == "cat on a mat"
    assert lc._clean_draw_answer('A poster that reads "HELP ME"') == 'A poster that reads "HELP ME"'


class _R8CallLog(list):
    """List of kwargs plus the concurrently recorded Telegram method: the key name alone
    does not prove which method the attachment went through (round 10, critic F3)."""

    def __init__(self) -> None:
        super().__init__()
        self.methods: list = []


def _r8_revert_env(monkeypatch, cid=999520):
    calls = _R8CallLog()
    replies = []

    async def fake_tg_call(method, *args, **kwargs):
        calls.append(kwargs)
        calls.methods.append(method)
        if "photo" in kwargs or "document" in kwargs:
            return SimpleNamespace(message_id=900, photo=[SimpleNamespace(file_id="fid900")])
        return SimpleNamespace()

    async def fake_reply(message, text, **kwargs):
        replies.append(text)

    monkeypatch.setattr(lumen_transport, "_tg_call", fake_tg_call)
    monkeypatch.setattr(lumen_rich, "_safe_reply", fake_reply)
    monkeypatch.setattr(lumen_media_flow, "_save_media_to_history", lambda *a, **k: None)
    monkeypatch.setattr(lumen_chat_state, "mark_state_dirty", lambda cid_: None)
    monkeypatch.setattr(APP, "bot", SimpleNamespace(
        send_photo=MagicMock(), send_document=MagicMock(), edit_message_reply_markup=MagicMock(),
    ))
    message = SimpleNamespace(
        chat=SimpleNamespace(id=cid, type=bot.ChatType.PRIVATE),
        from_user=SimpleNamespace(id=111), message_id=5,
    )
    return message, calls, replies


def test_revert_refuses_another_users_version_in_a_mixed_thread(monkeypatch):
    message, calls, replies = _r8_revert_env(monkeypatch)
    state = {
        "draw_versions": [
            {"file_id": "fidA0", "mime": "image/jpeg", "prompt": "кот", "user": 111, "ts": 1.0},
            {"file_id": "fidB1", "mime": "image/jpeg", "prompt": "пёс", "user": 222, "ts": 2.0},
            {"file_id": "fidA2", "mime": "image/jpeg", "prompt": "кот", "user": 111, "ts": 3.0},
        ],
        "last_drawn_user": 111, "last_drawn_message_id": 99,
    }

    # The flow belongs to A (the last_drawn_user gate passed), but the previous version in it is
    # frame B: without checking the version's own author, the return showed someone else's image
    # (review 30.11.2026, panel 2).
    assert asyncio.run(lumen_commands.revert_draw_version(message, state)) is False
    assert replies == [lumen_chat_state._t(999520, "pick_not_yours")]
    assert [kw for kw in calls if "photo" in kw or "document" in kw] == []
    assert [v["file_id"] for v in state["draw_versions"]] == ["fidA0", "fidB1", "fidA2"]
    assert state["last_drawn_user"] == 111


def test_revert_uses_send_document_and_answers_a_definite_failure(monkeypatch):
    message, calls, replies = _r8_revert_env(monkeypatch)

    def fresh_state():
        # A successful return pops the version from the stack: every stage must get its own snapshot,
        # otherwise the second call goes to draw_no_versions and does not check the right branch.
        return {
            "draw_versions": [
                {"file_id": "fidDoc", "mime": "image/jpeg", "prompt": "кот", "user": 111,
                 "ts": 1.0, "as_document": True},
                {"file_id": "fidP2", "mime": "image/jpeg", "prompt": "кот", "user": 111,
                 "ts": 2.0},
            ],
            "last_drawn_user": 111, "last_drawn_message_id": 99,
        }

    state = fresh_state()

    # file_id is tied to the attachment type: Telegram rejects a document in send_photo (400), and
    # the version return was silent (review 30.11.2026, panel 2).
    assert asyncio.run(lumen_commands.revert_draw_version(message, state)) is True
    media = [kw for kw in calls if "photo" in kw or "document" in kw]
    assert media and "document" in media[0] and media[0]["document"] == "fidDoc"
    # The same outcome via send_photo would give 400: we check the method itself, not just the key.
    assert APP.bot.send_document in calls.methods
    assert APP.bot.send_photo not in calls.methods

    # A definite failure must respond: without this, the person repeated the command into silence.
    async def failing_tg_call(method, *args, **kwargs):
        calls.append(kwargs)
        return None

    monkeypatch.setattr(lumen_transport, "_tg_call", failing_tg_call)
    state = fresh_state()
    replies.clear()
    assert asyncio.run(lumen_commands.revert_draw_version(message, state)) is False
    assert replies == [lumen_chat_state._t(999520, "draw_err_generic")]

    # An unknown outcome stays silent, otherwise the return duplicates the frame.
    async def unknown_tg_call(method, *args, **kwargs):
        calls.append(kwargs)
        return lumen_transport_calls._TG_UNKNOWN

    monkeypatch.setattr(lumen_transport, "_tg_call", unknown_tg_call)
    state = fresh_state()
    replies.clear()
    assert asyncio.run(lumen_commands.revert_draw_version(message, state)) is False
    assert replies == []


class _R8Breaker:
    def __init__(self):
        self.success = 0

    def is_down(self, now):
        return False

    def log_still_down_if_due(self, now):
        pass

    def note_success(self):
        self.success += 1

    def note_failure(self):
        pass


def _r8_transport_env(monkeypatch, reasons):
    async def fake_handler(reason):
        reasons.append(reason)

    monkeypatch.setattr(lumen_transport_calls, "_handle_proxy_failure", fake_handler)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", _R8Breaker())
    return reasons


def test_tg_call_connect_timeout_is_a_definite_failure(monkeypatch):
    from aiogram.exceptions import TelegramNetworkError
    import aiohttp

    reasons = _r8_transport_env(monkeypatch, [])
    attempts = []

    async def method(**kwargs):
        attempts.append(kwargs)
        exc = TelegramNetworkError(method=MagicMock(), message="Request timeout error")
        # aiogram stores the original aiohttp error in .original (session/aiohttp.py:242).
        exc.original = aiohttp.ConnectionTimeoutError()
        raise exc

    # The socket did not open: the request did not go out, so delivery is not "возможна" but definitely absent.
    # unknown disallowed retry and quota return for the unsent file (review 30.11.2026, panel 4).
    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=1)) is None
    assert len(attempts) == 1
    assert reasons == ["вызове (таймаут соединения)"]


def test_tg_call_read_timeout_stays_unknown(monkeypatch):
    from aiogram.exceptions import TelegramNetworkError
    import aiohttp

    reasons = _r8_transport_env(monkeypatch, [])

    async def method(**kwargs):
        exc = TelegramNetworkError(method=MagicMock(), message="Request timeout error")
        exc.original = aiohttp.ServerTimeoutError()
        raise exc

    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=0)) is lumen_transport_calls._TG_UNKNOWN
    assert reasons == ["вызове (таймаут сессии aiogram)"]


def test_tg_call_torn_response_body_is_not_retried(monkeypatch):
    import aiohttp

    reasons = _r8_transport_env(monkeypatch, [])
    attempts = []

    async def method(**kwargs):
        attempts.append(kwargs)
        raise aiohttp.ClientPayloadError("Response payload is not completed: <TransferEncodingError: 400>")

    # Body break after sending: a retry would create duplicate media, and None would return the paid slot.
    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=2)) is lumen_transport_calls._TG_UNKNOWN
    assert len(attempts) == 1
    assert reasons == ["вызове (не-JSON ответ прокси)"]


def test_tg_call_status_inside_network_error_text_does_not_reset_the_breaker(monkeypatch):
    from aiogram.exceptions import TelegramNetworkError

    reasons = _r8_transport_env(monkeypatch, [])
    breaker = lumen_transport_calls._tg_proxy_breaker
    attempts = []

    async def method(**kwargs):
        attempts.append(kwargs)
        raise TelegramNetworkError(
            method=MagicMock(),
            message="Error: 400, message: Response payload is not completed",
        )

    # A status from the network layer repr was treated as a client error: the proxy counter was reset,
    # and a node corrupting bodies was never switched (review 30.11.2026, panel 4).
    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=2)) is lumen_transport_calls._TG_UNKNOWN
    assert breaker.success == 0
    assert len(attempts) == 1
    assert reasons == ["вызове (не-JSON ответ прокси)"]


def test_tg_call_counts_one_failure_per_disconnect(monkeypatch):
    from aiogram.exceptions import TelegramNetworkError

    reasons = _r8_transport_env(monkeypatch, [])

    async def method(**kwargs):
        raise TelegramNetworkError(
            method=MagicMock(),
            message="Cannot connect to host api.telegram.org: [Connection reset by peer]",
        )

    # The disconnect branch and the final fallback called the handler for one call: threshold 3 fired
    # on two failures, and /stats doubled the counter (review 30.11.2026, panel 4).
    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=0)) is lumen_transport_calls._TG_UNKNOWN
    assert reasons == ["вызове (разрыв после отправки)"]


def test_tg_call_cancelled_inside_proxy_failure_keeps_the_unknown_marks(monkeypatch):
    async def cancelling_handler(reason):
        raise asyncio.CancelledError

    monkeypatch.setattr(lumen_transport_calls, "_handle_proxy_failure", cancelling_handler)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", _R8Breaker())

    async def timing_out(**kwargs):
        raise asyncio.TimeoutError

    with pytest.raises(asyncio.CancelledError) as info:
        asyncio.run(lumen_transport._tg_call(timing_out, chat_id=1, retries=0))
    # Cancellation inside the handler came out unmarked, and voiceover returned the slot for a frame
    # that could already have gone to chat (review 30.11.2026, panel 4).
    assert getattr(info.value, "_lumen_tg_unknown", False) is True
    assert info.value._lumen_tg_method is timing_out


def test_gemini_tts_bad_padding_falls_through_to_the_next_model():
    from lumen.tts import _gemini_tts_bytes as synth

    tried = []
    success = []

    class _Interactions:
        async def create(self, **kwargs):
            tried.append(kwargs["model"])
            if kwargs["model"] == "m1":
                return SimpleNamespace(output_audio=_R6BAudio("AB"), candidates=[])
            # The real types.Blob leaves mime_type=None: the default in getattr does not help,
            # and the calling code crashed on mime_type.startswith (review 30.11.2026, panel 3).
            return SimpleNamespace(output_audio=_R6BAudio(b"\x01\x02" * 400, mime=None), candidates=[])

    client = SimpleNamespace(aio=SimpleNamespace(interactions=_Interactions()))
    pcm, mime, used = asyncio.run(synth(
        client, "текст", tts_models=["m1", "m2"],
        is_rate_limit_error=lambda e: False,
        on_model_exhausted=lambda m: None,
        on_model_success=success.append,
    ))
    assert tried == ["m1", "m2"]
    assert used == "m2"
    assert mime == "audio/mp3"
    assert len(pcm) == 800
    assert success == ["m2"]


def test_gemini_tts_header_only_wav_is_not_a_success():
    import io as _io
    import wave as _wave
    from lumen.tts import _gemini_tts_bytes as synth

    buf = _io.BytesIO()
    with _wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(b"")
    empty_wav = buf.getvalue()

    success = []

    class _Interactions:
        async def create(self, **kwargs):
            return SimpleNamespace(output_audio=_R6BAudio(empty_wav), candidates=[])

    client = SimpleNamespace(aio=SimpleNamespace(interactions=_Interactions()))
    # RIFF without frames passes pcm_to_wav as a valid WAV: a silent voice message went to chat
    # (review 30.11.2026, panel 3).
    with pytest.raises(RuntimeError):
        asyncio.run(synth(
            client, "текст", tts_models=["m1"],
            is_rate_limit_error=lambda e: False,
            on_model_exhausted=lambda m: None,
            on_model_success=success.append,
        ))
    assert success == []


def test_gemini_tts_rate_limit_callbacks_must_be_a_pair():
    from lumen.tts import _gemini_tts_bytes as synth

    client = SimpleNamespace(aio=SimpleNamespace(interactions=None))
    # 429 without the pair «предикат дневной квоты + колбэк кулдауна» went to on_model_exhausted and
    # removed the model until midnight instead of a minute pause (review 30.11.2026, panel 3).
    with pytest.raises(ValueError):
        asyncio.run(synth(
            client, "текст", tts_models=["m1"],
            is_rate_limit_error=lambda e: False,
            on_model_exhausted=lambda m: None,
            on_model_success=lambda m: None,
            on_model_rate_limited=lambda m: None,
        ))


def test_gemini_tts_sync_create_double_falls_back_to_generate_content():
    # The negative branch of inspect.iscoroutinefunction(create) was not covered by any test
    # (review 30.11.2026, round 8).
    import base64
    from lumen.tts import _gemini_tts_bytes as synth

    class _Interactions:
        def create(self, **kwargs):
            raise AttributeError("no such field")

    seen = []

    class _Models:
        async def generate_content(self, **kwargs):
            seen.append(kwargs["model"])
            return SimpleNamespace(
                output_audio=None,
                candidates=[SimpleNamespace(content=SimpleNamespace(parts=[
                    SimpleNamespace(inline_data=SimpleNamespace(
                        data=base64.b64encode(b"\x01\x02" * 400).decode(),
                        mime_type="audio/pcm")),
                ]))])

    client = SimpleNamespace(aio=SimpleNamespace(interactions=_Interactions(), models=_Models()))
    pcm, mime, used = asyncio.run(synth(
        client, "текст", tts_models=["m1"],
        is_rate_limit_error=lambda e: False,
        on_model_exhausted=lambda m: None,
        on_model_success=lambda m: None,
    ))
    assert seen == ["m1"] and used == "m1"
    assert len(pcm) == 800 and mime == "audio/pcm"


def test_negative_reservation_cannot_grant_daily_quota(monkeypatch):
    import copy
    import lumen.quotas as lq

    uid = 777521
    saved = copy.deepcopy(_r6b_quota_state(lq))
    monkeypatch.setattr(lumen_chat_state, "_is_owner", lambda u: False)
    monkeypatch.setattr(lumen_chat_state, "mark_quota_dirty", lambda *a, **k: None)
    try:
        lq.GLOBAL_QUOTA["quota_day"] = lumen_state_storage._current_quota_day()
        lq.GLOBAL_QUOTA["user_daily"] = {
            str(uid): {"total": 2, "gemini": 0, "tts": 0, "draw": 0, "bonus": 0}}
        token = lq._reserve_user_daily(uid, total=-2)
        assert token is not None
        entry = lq.GLOBAL_QUOTA["user_daily"][str(uid)]
        assert entry["total"] == 2, entry
        lq._release_user_daily_reservation(uid, token)
        assert lq.GLOBAL_QUOTA["user_daily"][str(uid)]["total"] == 2, entry
    finally:
        _r6b_quota_restore(lq, saved)


def test_refused_reservation_does_not_create_a_daily_entry(monkeypatch):
    import copy
    import lumen.quotas as lq

    uid = 777522
    saved = copy.deepcopy(_r6b_quota_state(lq))
    monkeypatch.setattr(lumen_chat_state, "_is_owner", lambda u: False)
    monkeypatch.setattr(lumen_chat_state, "mark_quota_dirty", lambda *a, **k: None)
    monkeypatch.setattr(bot, "DAILY_USER_MESSAGE_LIMIT", 1)
    try:
        lq.GLOBAL_QUOTA["quota_day"] = lumen_state_storage._current_quota_day()
        lq.GLOBAL_QUOTA["user_daily"] = {}
        assert lq._reserve_user_daily(uid, total=2) is None
        # Failure creates no record and does not inflate day_users (the _user_daily_peek invariant).
        assert str(uid) not in lq.GLOBAL_QUOTA["user_daily"]
        assert lq._user_daily_total_exhausted(uid) is False
    finally:
        _r6b_quota_restore(lq, saved)


def test_reserved_tts_unit_is_charged_once(monkeypatch):
    import copy
    import lumen.quotas as lq

    uid = 777524
    saved = copy.deepcopy(_r6b_quota_state(lq))
    monkeypatch.setattr(lumen_chat_state, "_is_owner", lambda u: False)
    monkeypatch.setattr(lumen_chat_state, "mark_quota_dirty", lambda *a, **k: None)
    try:
        lq.GLOBAL_QUOTA["quota_day"] = lumen_state_storage._current_quota_day()
        lq.GLOBAL_QUOTA["user_daily"] = {}
        token = lq._reserve_user_daily(uid, total=1, tts=1)
        assert token is not None
        lq._user_daily_reservation.set(token)
        lq._record_user_daily(uid, tts=True)
        entry = lq.GLOBAL_QUOTA["user_daily"][str(uid)]
        # The tts reservation is already in the counter: a second increment charged two units for one response
        # (review 30.11.2026, round 8).
        assert entry["total"] == 1, entry
        assert entry["tts"] == 1, entry
        lq._release_user_daily_reservation(uid, token)
        assert lq.GLOBAL_QUOTA["user_daily"][str(uid)]["tts"] == 1
    finally:
        lq._user_daily_reservation.set(None)
        _r6b_quota_restore(lq, saved)


def test_stats_event_settles_a_stale_day_while_the_check_is_throttled(monkeypatch):
    import time
    from lumen import quotas as lumen_quotas

    snapshot = {k: lumen_quotas.GLOBAL_QUOTA.get(k) for k in ("quota_day", "stats", "user_daily")}
    throttle = (lumen_quotas._last_quota_check_monotonic, lumen_quotas._quota_rollover_due_mono)
    monkeypatch.setattr(lumen_chat_state, "mark_quota_dirty", lambda *a, **k: None)
    # Round 10, critic F6: comparing two live calls is a self-check that drifts exactly
    # at midnight. We fix the day; the expected value is a literal.
    monkeypatch.setattr(lumen_state_storage, "_current_quota_day", lambda: "2026-11-30")
    try:
        lumen_quotas.GLOBAL_QUOTA["quota_day"] = "2000-01-01"
        lumen_quotas.GLOBAL_QUOTA["stats"] = {field: 7 for field in lumen_quotas._STATS_FIELDS}
        now = time.monotonic()
        lumen_quotas._last_quota_check_monotonic = now
        lumen_quotas._quota_rollover_due_mono = now + 86400.0
        lumen_quotas._record_stats_event("fallbacks")
        # The lazy settle wrote the event into yesterday's day in the throttle window, and the next reset
        # zeroed it, while the charge went to the new day (review 30.11.2026, round 8).
        assert lumen_quotas.GLOBAL_QUOTA["quota_day"] == "2026-11-30"
        entry = lumen_chat_state._stats_entry()
        assert entry["fallbacks"] == 1, entry
        assert entry["messages_received"] == 0, entry
        # Discriminator (round 9): the new day must contain exactly one event, otherwise
        # the counter lives in two days at once and /stats doubles fallbacks.
        assert sum(v for v in entry.values() if isinstance(v, int)) == 1, entry
    finally:
        for key, value in snapshot.items():
            if value is None:
                lumen_quotas.GLOBAL_QUOTA.pop(key, None)
            else:
                lumen_quotas.GLOBAL_QUOTA[key] = value
        lumen_quotas._last_quota_check_monotonic, lumen_quotas._quota_rollover_due_mono = throttle


def test_unsettled_day_still_charges_stats_and_daily_counters(monkeypatch):
    # Critic F (round 8): a record with quota_day=None must settle the day itself, otherwise
    # the event and charge went into a dateless record and the first rollover zeroed them, while
    # /stats showed zeros for responses that were actually sent.
    import time
    import lumen.quotas as lq

    uid = 777531
    snapshot = {k: lumen_quotas.GLOBAL_QUOTA.get(k) for k in ("quota_day", "stats", "user_daily")}
    throttle = (lq._last_quota_check_monotonic, lq._quota_rollover_due_mono)
    monkeypatch.setattr(lumen_chat_state, "_is_owner", lambda u: False)
    monkeypatch.setattr(lumen_chat_state, "mark_quota_dirty", lambda *a, **k: None)
    monkeypatch.setattr(lumen_chat_state, "mark_state_dirty", lambda *a, **k: None)
    monkeypatch.setattr(lumen_state_storage, "_current_quota_day", lambda: "2026-11-30")
    try:
        now = time.monotonic()
        lq._last_quota_check_monotonic = now
        lq._quota_rollover_due_mono = now + 86400.0
        lumen_quotas.GLOBAL_QUOTA["quota_day"] = None
        lumen_quotas.GLOBAL_QUOTA["stats"] = {}
        lumen_quotas.GLOBAL_QUOTA["user_daily"] = {}
        lumen_quotas._record_stats_event("fallbacks")
        lumen_chat_state._record_user_daily(uid, tts=True)
        assert lumen_quotas.GLOBAL_QUOTA["quota_day"] == "2026-11-30"
        assert lumen_chat_state._stats_entry()["fallbacks"] == 1
        assert lumen_quotas.GLOBAL_QUOTA["user_daily"][str(uid)]["tts"] == 1
        # An overdue check on the same day must not erase anything.
        lq._quota_rollover_due_mono = now - 1.0
        lumen_quotas._reset_quota_if_new_day()
        assert lumen_chat_state._stats_entry()["fallbacks"] == 1
        assert lumen_quotas.GLOBAL_QUOTA["user_daily"][str(uid)]["tts"] == 1
    finally:
        for key, value in snapshot.items():
            if value is None:
                lumen_quotas.GLOBAL_QUOTA.pop(key, None)
            else:
                lumen_quotas.GLOBAL_QUOTA[key] = value
        lq._last_quota_check_monotonic, lq._quota_rollover_due_mono = throttle



def test_draw_chatter_gate_is_linear_and_catches_modern_filler(monkeypatch):
    import time

    import lumen.commands as lc

    # Round 9 (draw critic F1): without a token boundary «nothing» was read both as no+thing and as one
    # word; enumerating all splits on 177 characters took over 12 seconds in the shared
    # webhook process, meaning one model response hung all chats.
    soup = "nothing " * 22 + "x"
    assert len(soup) >= 170
    started = time.perf_counter()
    assert not lc._DRAW_CHATTER_RE.search(soup)
    assert time.perf_counter() - started < 0.5

    def _patch(answer):
        async def fake(system, user_text, deadline, **kwargs):
            return answer

        monkeypatch.setattr(lc, "_draw_llm_description", fake)

    # Round 9 panel: the model replies with these phrases too, and the length gate let them through as a description.
    for answer in (
        "Sure, anything else?",
        "No problem, coming up!",
        "Sure, nothing else is needed for the description.",
        "No problem, here it is:",
        "Everything is ready",
    ):
        _patch(answer)
        assert asyncio.run(lc._prepare_draw_prompt("рыжий кот спит", 0.0)) == "рыжий кот спит", answer

    # In edit mode, an interjection passed through the short ASCII branch and became the instruction itself.
    for answer in ("Right away!", "All set!", u"Готово!", "There's your image!"):
        _patch(answer)
        assert asyncio.run(lc._prepare_draw_prompt(u"сделай ночь", 0.0, edit=True)) == u"сделай ночь", answer

    # The token boundary must preserve real descriptions: without it «Nina is an AI in an inn» and
    # «in a can» decomposed into function letters and were rejected.
    for answer in ("Nina is an AI in an inn", "A cat in a can of tuna", "Set of ceramic mugs, right-facing"):
        _patch(answer)
        assert asyncio.run(lc._prepare_draw_prompt(u"кот", 0.0)) == answer, answer



def test_draw_refusal_and_none_sentinel_survive_a_leading_interjection(monkeypatch):
    import lumen.commands as lc
    from lumen import router_config as lumen_router_config

    monkeypatch.setattr(lumen_router_config, "_munito_active", lambda: True)
    monkeypatch.setattr(lumen_router_config, "_munito_payload_extras", lambda: {})
    monkeypatch.setattr(lc, "_description_budget_left", lambda: True)
    monkeypatch.setattr(lc, "_note_description_call", lambda: None)
    monkeypatch.setattr(lumen_quotas, "_record_quota_usage", lambda *args, **kwargs: None)
    deadline = bot.time.monotonic() + 10

    def _patch(answer):
        async def fake_request(*_args, **_kwargs):
            return {"choices": [{"message": {"content": answer}}]}

        monkeypatch.setattr(lumen_routes, "_munito_request", fake_request)

    # Round 9 (draw critic F2/F3 + two panels): a refusal with an English label or an interjection at
    # the start was not counted as a refusal, and the paid slot drew the model's phrase instead of the subject.
    for answer in (
        "Result: NONE",
        "Answer: NONE",
        "Result: NONE of them",
        "The image description NONE",
        "I can not draw that request.",
        "Sure! I can't draw this real person.",
        "This request is not allowed for me.",
        "Not able to comply with that request, sorry not possible",
        "**Of course!** I won't draw that.",
    ):
        _patch(answer)
        assert asyncio.run(lc._prepare_draw_prompt("рыжий кот спит", deadline)) == "рыжий кот спит", answer
        assert asyncio.run(lc._prepare_draw_prompt("сделай ночь", deadline, edit=True)) == "сделай ночь", answer

    # The same refusal must also be detected directly, without a workaround.
    assert lc._meta_refusal("Sure! I can't draw this real person.")
    assert lc._draw_none_sentinel("Result: NONE")

    # Legitimate descriptions containing the same words inside are not considered a refusal.
    for answer in (
        "A shop sign that reads 'no parking, not allowed after 8pm'",
        "Refuse collection route map, retro poster",
        "Image of a red fox: golden hour light",
        "Answer key worksheet with math problems, 4:3",
        "A neon sign that reads: NONE",
    ):
        _patch(answer)
        assert asyncio.run(lc._prepare_draw_prompt("кот", deadline)) == answer, answer



def test_gemini_tts_reports_the_last_model_failure_not_a_stale_one():
    from lumen.tts import _gemini_tts_bytes as synth

    class _R9RateLimit(Exception):
        pass

    tried = []
    events = []

    class _Interactions:
        async def create(self, **kwargs):
            model = kwargs["model"]
            tried.append(model)
            if model == "m1":
                # 200 without sound is not an exception but a failure of this model.
                return SimpleNamespace(output_audio=None, candidates=[])
            raise _R9RateLimit("429 too many requests")

    client = SimpleNamespace(aio=SimpleNamespace(interactions=_Interactions()))
    # Previously, the first model's resp/audio survived the second: «нет звуковых данных» went out,
    # and the caller gave tts_err_generic and an extra Sentry-ERROR instead of tts_err_exhausted
    # (review 30.11.2026, round 9, TTS panel).
    with pytest.raises(_R9RateLimit):
        asyncio.run(synth(
            client, "текст", tts_models=["m1", "m2"],
            is_rate_limit_error=lambda e: isinstance(e, _R9RateLimit),
            on_model_exhausted=lambda m: events.append(("exhausted", m)),
            on_model_success=lambda m: events.append(("ok", m)),
        ))
    assert tried == ["m1", "m2"]
    assert events == [("exhausted", "m2")]

    # The reverse order is equally honest: an empty 200 does not override another model's real error,
    # otherwise the caller loses the 429 and the daily cooldown (round 10, TTS panel).
    tried.clear()
    events.clear()

    class _Interactions2:
        async def create(self, **kwargs):
            model = kwargs["model"]
            tried.append(model)
            if model == "m1":
                raise _R9RateLimit("429 too many requests")
            return SimpleNamespace(output_audio=None, candidates=[])

    client2 = SimpleNamespace(aio=SimpleNamespace(interactions=_Interactions2()))
    with pytest.raises(_R9RateLimit) as excinfo:
        asyncio.run(synth(
            client2, "текст", tts_models=["m1", "m2"],
            is_rate_limit_error=lambda e: isinstance(e, _R9RateLimit),
            on_model_exhausted=lambda m: events.append(("exhausted", m)),
            on_model_success=lambda m: events.append(("ok", m)),
        ))
    assert not isinstance(excinfo.value, __import__("lumen.tts", fromlist=["x"]).TtsNoAudioError)
    assert tried == ["m1", "m2"]
    assert events == [("exhausted", "m1")]



# round 9: flat RuntimeError relay, release without reservation, loading flag isolation


def _r9_relay_flattened(source):
    """Runs a network error through the real relay-middleware and returns what
    _tg_call will see (aiogram does not wrap it: it is not its type)."""
    import yarl
    from multidict import CIMultiDict

    from lumen.telegram_transport import proxy_auth_middlewares

    (authenticate,) = proxy_auth_middlewares(
        proxy_secret="k" * 40, proxy_base_urls=("https://relay.example/dev",)
    )

    class _Handler:
        async def __call__(self, request):
            raise source

    class _Request:
        def __init__(self):
            self.headers = CIMultiDict()
            self.url = yarl.URL("https://relay.example/dev/bot123/sendPhoto")

    try:
        asyncio.run(authenticate(_Request(), _Handler()))
    except RuntimeError as flat:
        return flat
    raise AssertionError("middleware не пробросил сетевую ошибку")


def test_relay_flattened_torn_response_is_still_an_unknown_outcome(monkeypatch):
    import aiohttp

    reasons = _r8_transport_env(monkeypatch, [])
    breaker = lumen_transport_calls._tg_proxy_breaker
    attempts = []
    payload = aiohttp.ClientPayloadError("Response payload is not completed: <TransferEncodingError: 400>")
    flat = _r9_relay_flattened(payload)
    # Aiogram-compatible field: without it, the outcome of a body break after headers is lost.
    assert flat.original is payload

    async def method(**kwargs):
        attempts.append(kwargs)
        raise flat

    # A retry would create duplicate media, and None would return the paid slot (round 9).
    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=2)) is lumen_transport_calls._TG_UNKNOWN
    assert len(attempts) == 1
    assert reasons == ["вызове (не-JSON ответ прокси)"]
    assert breaker.success == 0


def test_relay_flattened_disconnect_timeout_and_connect_keep_their_kinds(monkeypatch):
    import aiohttp

    reasons = _r8_transport_env(monkeypatch, [])
    # We build flat errors before starting the loop: the middleware itself is asynchronous.
    flat_disc = _r9_relay_flattened(aiohttp.ServerDisconnectedError("Server disconnected"))
    flat_conn = _r9_relay_flattened(aiohttp.ConnectionTimeoutError())
    flat_cannot = _r9_relay_flattened(
        aiohttp.ClientConnectorError.__new__(aiohttp.ClientConnectorError)
    )

    async def raise_disc(**kwargs):
        raise flat_disc

    assert asyncio.run(lumen_transport._tg_call(raise_disc, chat_id=1, retries=1)) is lumen_transport_calls._TG_UNKNOWN
    assert reasons[-1] == "вызове (разрыв после отправки)"

    async def raise_conn(**kwargs):
        raise flat_conn

    assert asyncio.run(lumen_transport._tg_call(raise_conn, chat_id=1, retries=1)) is None
    assert reasons[-1] == "вызове (таймаут соединения)"

    calls = []

    async def raise_cannot(**kwargs):
        calls.append(1)
        raise flat_cannot

    # The socket did not open: the request did not go out, retry is allowed, and the outcome is definitely absent.
    # This double's __str__ raises: classification must not throw from an except block.
    assert asyncio.run(lumen_transport._tg_call(raise_cannot, chat_id=1, retries=1)) is None
    assert len(calls) == 2


def test_release_without_a_reservation_does_not_raise_and_refunds_nothing(monkeypatch):
    import copy
    import lumen.quotas as lq

    uid = 777551
    saved = copy.deepcopy(_r6b_quota_state(lq))
    monkeypatch.setattr(lumen_chat_state, "_is_owner", lambda u: False)
    monkeypatch.setattr(lumen_chat_state, "mark_quota_dirty", lambda *a, **k: None)
    try:
        lq.GLOBAL_QUOTA["quota_day"] = lumen_state_storage._current_quota_day()
        lq.GLOBAL_QUOTA["user_daily"] = {
            str(uid): {"total": 1, "gemini": 0, "tts": 0, "draw": 0, "bonus": 0}}
        lq._user_daily_reservation.set(None)
        # The binding done callback calls release with None when no reservation was issued: a crash inside
        # the callback swallowed the slot return on a real cancellation (round 9).
        lq._release_user_daily_reservation(uid, None)
        assert lq.GLOBAL_QUOTA["user_daily"][str(uid)]["total"] == 1
        assert lq._user_daily_reservation.get() is None
    finally:
        lq._user_daily_reservation.set(None)
        _r6b_quota_restore(lq, saved)


def test_a_test_can_leave_the_load_failure_flags_set():
    # The paired test below fails if the guard in conftest stops clearing the flags (round 9).
    import lumen.chat_state as lcs

    lcs._state_load_failed = True
    lcs._quota_load_failed = True
    lcs._chat_snapshot_unloaded.add(424242)


def test_load_failure_flags_do_not_leak_between_tests():
    import lumen.chat_state as lcs

    assert lcs._state_load_failed is False
    assert lcs._quota_load_failed is False
    assert 424242 not in lcs._chat_snapshot_unloaded


# round 10: TTS outcomes, flat relay classification, short secret, chain limit


def _r10_wav(data_len: int, body: bytes) -> bytes:
    """WAV with a controllable body length in the header: wave trusts the header, not the buffer."""
    import struct
    return (
        b"RIFF" + struct.pack("<I", 36 + data_len) + b"WAVE"
        + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)
        + b"data" + struct.pack("<I", data_len) + body
    )


def _r10_inline_resp(data: bytes, mime: str = "audio/wav"):
    return SimpleNamespace(
        output_audio=None,
        candidates=[SimpleNamespace(content=SimpleNamespace(
            parts=[SimpleNamespace(inline_data=SimpleNamespace(data=data, mime_type=mime))]
        ))],
    )


def test_tts_rejects_a_wav_header_larger_than_its_payload():
    from lumen.tts import _tts_audio_from_response

    honest = _r10_wav(8, b"\x00" * 8)
    assert _tts_audio_from_response(_r10_inline_resp(honest)) == (honest, "audio/wav")
    # The header promises 2000 bytes with 8 actual: getnframes() counts from the header,
    # the «не ноль» check let such a response through, and a click went out instead of speech
    # (review 30.11.2026, round 10, TTS panel).
    assert _tts_audio_from_response(_r10_inline_resp(_r10_wav(2000, b"\x00" * 8))) is None
    assert _tts_audio_from_response(_r10_inline_resp(_r10_wav(0, b""))) is None


def test_gemini_tts_no_audio_outcome_is_expected_not_an_error_log():
    from lumen.tts import TtsNoAudioError, _gemini_tts_bytes as synth
    import lumen.commands as lc

    class _Interactions:
        async def create(self, **kwargs):
            return SimpleNamespace(output_audio=None, candidates=[])

    client = SimpleNamespace(aio=SimpleNamespace(interactions=_Interactions()))
    with pytest.raises(TtsNoAudioError) as info:
        asyncio.run(synth(
            client, "текст", tts_models=["m1", "m2"],
            is_rate_limit_error=lambda e: False,
            on_model_exhausted=lambda m: None,
            on_model_success=lambda m: None,
        ))
    txt = lumen_errors._error_text(info.value).strip() or info.value.__class__.__name__
    # The provider returned 200 without sound — an exhausted outcome: a warning with the model name already exists,
    # and Sentry-ERROR spawns a separate event for every voiceover (round 10).
    assert lc._expected_provider_outcome(info.value, txt) is True
    plain = RuntimeError(str(info.value))
    assert lc._expected_provider_outcome(plain, lumen_errors._error_text(plain).strip()) is False


def test_tts_does_not_fall_back_to_an_unsendable_container(monkeypatch):
    import lumen.commands as lc
    from lumen.tts import TtsContainerUnusableError

    async def no_ffmpeg(*args, **kwargs):
        raise FileNotFoundError("ffmpeg")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_ffmpeg)

    async def fake_wav(text):
        return _r10_wav(8, b"\x00" * 8), "audio/wav", "m1"

    monkeypatch.setattr(lumen_commands, "_gemini_tts_bytes", fake_wav)
    # sendVoice accepts only OGG/MP3: the WAV fallback meant a guaranteed rejected send
    # after paid synthesis (round 10).
    with pytest.raises(TtsContainerUnusableError):
        asyncio.run(lc._synthesize_tts_voice("текст"))

    async def fake_mp3(text):
        return b"ID3\x03\x00" + b"\x00" * 8, "audio/mpeg", "m1"

    monkeypatch.setattr(lumen_commands, "_gemini_tts_bytes", fake_mp3)
    audio, name, duration = asyncio.run(lc._synthesize_tts_voice("текст"))
    assert name == "speech.mp3" and audio.startswith(b"ID3") and duration == 0
    err = TtsContainerUnusableError("Не удалось получить голосовой контейнер.")
    assert lc._expected_provider_outcome(err, lumen_errors._error_text(err).strip()) is True


def test_relay_flattened_reset_by_peer_stays_an_unknown_outcome(monkeypatch):
    import aiohttp

    reasons = _r8_transport_env(monkeypatch, [])
    breaker = lumen_transport_calls._tg_proxy_breaker
    payload = aiohttp.ClientOSError(104, "Connection reset by peer")
    flat = _r9_relay_flattened(payload)
    # Classification read only the wrapper, and it contains only the class name: a break after headers
    # was treated as a normal retry, and the call went out a second time — duplicate media (round 10).
    assert "reset" not in str(flat).lower()
    attempts = []

    async def method(**kwargs):
        attempts.append(kwargs)
        raise flat

    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=2)) is lumen_transport_calls._TG_UNKNOWN
    assert len(attempts) == 1
    assert reasons == ["вызове (разрыв после отправки)"]
    assert breaker.success == 0


def test_relay_flattened_proxy_connect_failure_is_counted_and_definite(monkeypatch):
    import aiohttp
    import lumen.transport_calls as ltc

    reasons = _r8_transport_env(monkeypatch, [])
    conn = aiohttp.ClientProxyConnectionError(
        SimpleNamespace(host="api.telegram.org", port=443, ssl="default"),
        OSError(104, "Connection reset by peer"),
    )
    flat = _r9_relay_flattened(conn)
    assert ltc._tg_proxy_garbage(flat) is True
    attempts = []

    async def method(**kwargs):
        attempts.append(kwargs)
        raise flat

    # The socket with the proxy did not open: the request did not go out — definitely None with retry, not unknown,
    # and the node failure was counted once (round 10).
    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=1)) is None
    assert len(attempts) == 2
    assert reasons == ["вызове (не-JSON ответ прокси)"]


def test_short_secret_is_still_masked_in_logs_and_sentry(monkeypatch):
    monkeypatch.delenv("ADMIN_PANEL_KEY", raising=False)
    key = "abc123"
    monkeypatch.setattr(lumen_config, "ADMIN_PANEL_KEY", key, raising=False)
    assert key in bot._current_log_secrets()
    formatter = bot._SecretLogFormatter("%(message)s")
    record = logging.LogRecord("bot", logging.WARNING, __file__, 1, f"panel key {key} here", (), None)
    assert key not in formatter.format(record)
    scrubbed = bot._scrub_sentry_value({"k": f"token={key}"}, bot._redactable_secrets())
    assert key not in json.dumps(scrubbed, ensure_ascii=False)


def test_sentry_chain_caps_agree_for_a_long_cause_chain():
    # Index-based type matching in _sentry_scrub_secrets goes by position: the SDK serializes the whole
    # safe chain, while _exception_chain truncates at the limit, so an extra link shifts
    # the types and HTTP statuses one node forward (review 30.11.2026, round 10).
    def _deep(depth):
        if depth == 0:
            raise ValueError("bottom")
        try:
            _deep(depth - 1)
        except BaseException as inner:  # each level holds the previous one in full
            raise RuntimeError(f"level-{depth}") from inner

    exc = None
    try:
        _deep(80)
    except RuntimeError as deep_exc:
        exc = deep_exc
    safe = bot._safe_exception(exc, "Tick")
    depth = 0
    current = safe
    while current is not None and depth <= bot._EXCEPTION_CHAIN_LIMIT + 5:
        depth += 1
        current = bot._exception_cause(current)
    assert depth <= bot._EXCEPTION_CHAIN_LIMIT, depth

def test_conftest_neutralizes_every_import_time_env_read():
    """bot.py and lumen/*.py do not read the environment at import time outside tests/conftest.py.

    Round 10 (critic F1): tests must produce the same result in the owner's shell and in CI.
    Top-level variables (state paths, transport, limits) enter the code before the first
    fixture, so the only way to neutralize them is to unset them in conftest before importing bot."""
    import ast
    root = pathlib.Path(bot.__file__).parent
    conftest_src = (root / "tests" / "conftest.py").read_text(encoding="utf-8")

    def _env_name(node) -> str | None:
        args = getattr(node, "args", None) or [node.slice]
        arg = args[0]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            if arg.value.replace("_", "").isupper() and len(arg.value) > 2:
                return arg.value
        return None

    def _is_os_environ_read(node) -> bool:
        base = getattr(node, "value", None)
        return (isinstance(base, ast.Attribute) and base.attr == "environ"
                and isinstance(base.value, ast.Name) and base.value.id == "os")

    names: set[str] = set()
    for path in [root / "bot.py", *sorted(root.glob("lumen/*.py"))]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue  # variables read inside functions are neutralized selectively by the test itself
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Call):
                    func = sub.func
                    matched = ((isinstance(func, ast.Attribute) and func.attr == "getenv")
                               or (isinstance(func, ast.Attribute) and func.attr == "get"
                                   and _is_os_environ_read(func))
                               or (isinstance(func, ast.Name) and func.id == "getenv"))
                    if matched and sub.args:
                        found = _env_name(sub)
                        if found:
                            names.add(found)
                elif isinstance(sub, ast.Subscript) and _is_os_environ_read(sub):
                    found = _env_name(sub)
                    if found:
                        names.add(found)
    unpinned = sorted(name for name in names if f'"{name}"' not in conftest_src)
    assert not unpinned, f"tests/conftest.py не нейтрализует импорт-переменные: {unpinned}"


def test_tg_call_survives_an_exception_with_a_hostile_str(monkeypatch):
    # Round 11 (found by execution itself): str(exc) on a partially constructed aiohttp exception
    # raises AttributeError directly from __str__, and _tg_call escaped as an exception instead of
    # the «результат / None / _TG_UNKNOWN» contract.
    import lumen.transport_calls as tx
    class _Hostile(Exception):
        def __str__(self):
            raise AttributeError("_conn_key")

    async def hostile():
        raise _Hostile()

    monkeypatch.setattr(lumen_transport_calls._tg_proxy_breaker, "down_until", 0.0)
    result = asyncio.run(tx._tg_call(hostile, retries=0))
    assert result is None
    # The same retry_after classifier must silently return None, not raise.
    assert tx._tg_retry_after_sec(_Hostile()) is None
    assert tx._tg_failure_text(_Hostile()).strip() != ""

def test_tts_rejects_a_wav_header_lying_by_exactly_its_header_size():
    from lumen.tts import _tts_audio_from_response
    # Round 11 (TTS panel): a 44-byte RIFF declaring 44 audio bytes with an empty body,
    # passed the «declared > len(file)» check (44 > 44 is false) and went to chat as silent 0:00.
    assert _tts_audio_from_response(_r10_inline_resp(_r10_wav(44, b""))) is None
    assert _tts_audio_from_response(_r10_inline_resp(_r10_wav(8, b"\x00" * 8))) is not None


def test_tts_container_comes_from_magic_bytes_not_the_defaulted_mime(monkeypatch):
    import lumen.commands as lc
    from lumen.tts import TtsContainerUnusableError

    seen = {}

    async def failing_ffmpeg(*args, **kwargs):
        # args = ("ffmpeg", "-y", "-i", src_path, ...) before the process crashes.
        with open(args[3], "rb") as fh:
            seen["src"] = fh.read()
        raise FileNotFoundError("ffmpeg")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", failing_ffmpeg)

    async def fake_pcm(text):
        # Raw PCM without mime: _tts_audio_from_response leaves the default «audio/mp3»,
        # and previously this byte stream went to chat as speech.mp3 (round 11).
        return b"\x00\x10" * 4800, "audio/mp3", "m1"

    monkeypatch.setattr(lumen_commands, "_gemini_tts_bytes", fake_pcm)
    with pytest.raises(TtsContainerUnusableError):
        asyncio.run(lc._synthesize_tts_voice("текст"))
    assert seen["src"][:4] == b"RIFF"

    async def fake_real_mp3(text):
        return b"\xff\xfb\x90\x00" + b"\x00" * 200, "application/octet-stream", "m1"

    monkeypatch.setattr(lumen_commands, "_gemini_tts_bytes", fake_real_mp3)
    audio, name, duration = asyncio.run(lc._synthesize_tts_voice("текст"))
    assert name == "speech.mp3" and audio.startswith(b"\xff\xfb")

def test_upload_aborted_body_is_a_definite_non_delivery(monkeypatch):
    import aiohttp
    from aiogram.exceptions import TelegramNetworkError

    reasons = _r8_transport_env(monkeypatch, [])
    err = TelegramNetworkError("sendPhoto", "bot network error")
    err.original = aiohttp.UploadAbortedError("The request body was not fully sent")
    attempts = []

    async def method(**kwargs):
        attempts.append(kwargs)
        raise err

    # The body did not go out completely: Telegram could not accept the mutation, and «unknown» forbade both retry
    # and slot return — a paid drawing vanished without a single attempt (round 11, transport panel).
    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=1)) is None
    # Round 12 (panel C): a node failure counts (otherwise an always-aborting relay would never
    # rotate), and retry is useless — the body did not go out, the response would not come faster.
    assert len(attempts) == 1
    assert reasons == ["вызове (тело запроса не отправлено)"]
    ltc = _r8_transport_calls_ltc()
    assert ltc._tg_is_body_not_sent(err) is True
    assert ltc._tg_is_body_not_sent(
        _r9_relay_flattened(aiohttp.ClientOSError(104, "Connection reset by peer"))
    ) is False
    assert ltc._tg_is_body_not_sent(
        aiohttp.ClientConnectorError(MagicMock(), OSError("cannot connect to host"))
    ) is True


def test_real_aborted_upload_shape_is_a_counted_definite_failure(monkeypatch):
    # aiohttp re-wraps a body-write abort as ClientOSError("Can not write request body for …")
    # (client_reqrep.py:1603); aiogram does not read UploadAbortedError in response.upload_complete,
    # so the previous check (round 11) never triggered even once (round 12, panel C).
    import aiohttp
    from aiogram.exceptions import TelegramNetworkError

    reasons = _r8_transport_env(monkeypatch, [])
    attempts = []

    async def method(**kwargs):
        attempts.append(kwargs)
        exc = TelegramNetworkError("sendPhoto", "bot network error")
        exc.original = aiohttp.ClientOSError(
            1, "Can not write request body for https://api.telegram.org/botXXX/sendPhoto"
        )
        raise exc

    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=1)) is None
    assert len(attempts) == 1
    assert reasons == ["вызове (тело запроса не отправлено)"]
    # A break AFTER the body write remains unknown: duplicate media costs more than a lost slot.
    late = TelegramNetworkError("sendPhoto", "bot network error")
    late.original = aiohttp.ClientOSError(104, "Connection reset by peer")
    assert _r8_transport_calls_ltc()._tg_is_body_not_sent(late) is False


def _r8_transport_calls_ltc():
    from lumen import transport_calls as lumen_transport_calls

    return lumen_transport_calls


def test_relay_redirect_is_an_unknown_outcome_and_never_retried(monkeypatch):
    import inspect

    import lumen.telegram_transport as ltt

    reasons = _r8_transport_env(monkeypatch, [])
    redirect = RuntimeError("Authenticated proxy redirects are disabled")
    redirect._lumen_tg_unknown = True
    attempts = []

    async def method(**kwargs):
        attempts.append(kwargs)
        raise redirect

    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=2)) is lumen_transport_calls._TG_UNKNOWN
    assert len(attempts) == 1
    assert reasons == ["вызове (помеченный неизвестный исход)"]
    # Contract between layers: middleware must set the same tag, otherwise the classifier is blind.
    src = inspect.getsource(ltt.proxy_auth_middlewares)
    assert "redirects are disabled" in src and "_lumen_tg_unknown = True" in src

def test_tts_rejects_a_packetless_ogg_that_ffprobe_reports_as_empty(monkeypatch):
    import lumen.commands as lc
    from lumen.tts import TtsContainerUnusableError

    async def fake_exec(*args, **kwargs):
        if args[0] == "ffmpeg":
            # Exact form of ffmpeg's response to empty input: rc=0 and a nonzero file with no audio packets.
            with open(args[-1], "wb") as fh:
                fh.write(b"OggS" + b"\x00" * 131)
        return SimpleNamespace(pid=1, returncode=0, kill=lambda: None)

    async def no_duration(proc, timeout=0):
        return b"", b""

    async def fake_ogg(text):
        return _r10_wav(8, b"\x00" * 8), "audio/wav", "m1"

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(lc, "_communicate_process", no_duration)
    monkeypatch.setattr(lumen_commands, "_gemini_tts_bytes", fake_ogg)
    # Silent 0:00 instead of an error: the container is formally created but has nothing to speak with,
    # and sendVoice with duration=None still goes to chat and costs the user neurons (round 11).
    with pytest.raises(TtsContainerUnusableError):
        asyncio.run(lc._synthesize_tts_voice("текст"))

    async def honest_duration(proc, timeout=0):
        return b"3\n", b""

    monkeypatch.setattr(lc, "_communicate_process", honest_duration)
    audio, name, duration = asyncio.run(lc._synthesize_tts_voice("текст"))
    assert name == "speech.ogg" and duration == 3 and audio.startswith(b"OggS")


def test_tts_keeps_a_real_voice_when_ffprobe_prints_nothing(monkeypatch):
    # Round 12 (panel C): rejection based on voice_duration == 0 alone also fired on a valid
    # container if ffprobe was silent (rc!=0, empty stdout). Now an empty file is distinguished from
    # a silent probe by size: 451 B is real voiceover at 1 ms.
    import lumen.commands as lc
    from lumen.tts import TtsContainerUnusableError

    async def fake_exec(*args, **kwargs):
        if args[0] == "ffmpeg":
            with open(args[-1], "wb") as fh:
                fh.write(b"OggS" + b"\x00" * 447)
        return SimpleNamespace(pid=1, returncode=0, kill=lambda: None)

    async def silent_probe(proc, timeout=0):
        return b"", b""

    async def fake_ogg(text):
        return _r10_wav(8, b"\x00" * 8), "audio/wav", "m1"

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(lc, "_communicate_process", silent_probe)
    monkeypatch.setattr(lumen_commands, "_gemini_tts_bytes", fake_ogg)
    audio, name, duration = asyncio.run(lc._synthesize_tts_voice("текст"))
    assert name == "speech.ogg" and len(audio) == 451 and duration == 0

    # The same silent probe on a 135-byte container with no packets remains a rejection.
    async def fake_exec_empty(*args, **kwargs):
        if args[0] == "ffmpeg":
            with open(args[-1], "wb") as fh:
                fh.write(b"OggS" + b"\x00" * 131)
        return SimpleNamespace(pid=1, returncode=0, kill=lambda: None)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec_empty)
    with pytest.raises(TtsContainerUnusableError):
        asyncio.run(lc._synthesize_tts_voice("текст"))


def test_falsy_exception_group_child_keeps_its_place_in_the_chain():
    # Round 11 (Sentry panel): event_from_exception puts EVERY member of the group
    # into exception.values regardless of truthiness (checked on this vendor's SDK: ValueError, Falsy,
    # ExceptionGroup), while scrub matches original types by index. Filtering by `if child`
    # produced a shorter chain and shifted the status.
    class _Falsy(Exception):
        def __bool__(self):
            return False

        def __len__(self):
            return 0

    child = _Falsy("child text")
    child._lumen_http_status = 429
    group = ExceptionGroup("task group", [child, ValueError("second")])
    assert [type(e).__name__ for e in bot._exception_chain(group)] == [
        "ValueError",
        "_Falsy",
        "ExceptionGroup",
    ]
    safe = bot._safe_exception(group, "provider failed")
    # The sanitizer rebuilds children into safe classes but preserves composition, order, and status.
    assert [e._lumen_original_type.__name__ for e in safe.exceptions] == ["_Falsy", "ValueError"]
    assert safe.exceptions[0]._lumen_http_status == 429
    assert safe.exceptions[1]._lumen_http_status is None


def test_chat_error_reply_survives_a_cancelled_exception_sanitizer(rate_guard_setup, monkeypatch):
    # Round 11 (Sentry panel): _safe_exception intentionally re-raises CancelledError and sits
    # inside except before the service response — sanitizer cancellation left the person without a message
    # (the same wrap is already in lumen_tts.py).
    from unittest.mock import AsyncMock

    message = rate_guard_setup()
    message.text = "привет"

    def hostile(exc, prefix):
        raise asyncio.CancelledError()

    replies = []

    async def record_reply(msg, text):
        replies.append(text)

    monkeypatch.setattr(bot, "_safe_exception", hostile)
    monkeypatch.setattr(lumen_routes, "_run_route", AsyncMock(side_effect=ValueError("route exploded")))
    monkeypatch.setattr(lumen_rich, "_safe_reply", record_reply)
    try:
        asyncio.run(lumen_message_core._handle_message_core(message))
    finally:
        lumen_chat_state.chat_state.pop(123, None)
    assert replies, "пользователь остался без сервисного ответа"


def test_main_finishes_cleanup_even_when_its_task_is_cancelled(monkeypatch):
    # Round 11 (Sentry panel) suggested letting hard cancellation of the main() task escape: that
    # would come back as a failure because the finally tail — final state reset and closing
    # sessions — would stop running (LUMEN-2, comment about server.capture_signals).
    # Broad suppression here is intentional: we requested the flush_task cancellation ourselves on the line above.
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    monkeypatch.setattr(bot, "_require_bot_token", lambda: "123:abc")
    monkeypatch.setattr(bot, "Bot", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(lumen_telegram_transport, "IPv4AiohttpSession", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(bot, "genai", SimpleNamespace(Client=lambda *a, **k: SimpleNamespace()))
    monkeypatch.setattr(bot.uvicorn, "Config", lambda *a, **k: SimpleNamespace())

    closed = AsyncMock()
    drained = AsyncMock()
    monkeypatch.setattr(lumen_transport_calls, "_close_sessions", closed)
    monkeypatch.setattr(bot, "_drain_inflight_tasks", drained)
    flushed_now = []
    monkeypatch.setattr(lumen_chat_state, "_flush_state_now", lambda: flushed_now.append("chats"))
    monkeypatch.setattr(lumen_chat_state, "save_global_quota", lambda: flushed_now.append("quota"))
    # The final reset is called only when there are dirty chats (dangling state reservation).
    orig_dirty = set(lumen_chat_state._dirty_chat_ids)
    lumen_chat_state._dirty_chat_ids.clear()
    lumen_chat_state._dirty_chat_ids.add(999001)

    class _StoppedServer:
        should_exit = True

        async def serve(self):
            await asyncio.sleep(3600)

    monkeypatch.setattr(bot.uvicorn, "Server", lambda cfg: _StoppedServer())

    async def scenario():
        outer = asyncio.current_task()

        async def hostile_forever():
            # Hard stop: cancel the main() task, as an external kill does.
            outer.cancel()
            await asyncio.sleep(3600)

        monkeypatch.setattr(lumen_chat_state, "_flush_dirty_state", hostile_forever)
        monkeypatch.setattr(bot, "_webhook_startup", hostile_forever)
        await bot.main()

    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(scenario())
        assert drained.await_count == 1, "хвост очистки был оборван отменой"
        assert closed.await_count == 1, "сессии не закрыты: соединение и состояние остались висеть"
        assert flushed_now == ["chats", "quota"], "финальный сброс состояния пропущен"
    finally:
        lumen_chat_state._dirty_chat_ids.clear()
        lumen_chat_state._dirty_chat_ids.update(orig_dirty)


def test_service_error_reply_survives_a_hostile_error_text(rate_guard_setup, monkeypatch):
    # Round 13 (message-core panel): _error_text and _error_status read str() and provider
    # exception properties without a wrapper, and sit in the except tail before the service response.
    from unittest.mock import AsyncMock
    import lumen.errors as le

    class Hostile(Exception):
        def __str__(self):
            raise RuntimeError('no str')

        @property
        def message(self):
            raise RuntimeError('no message')

        @property
        def detail(self):
            raise RuntimeError('no detail')

        @property
        def status_code(self):
            raise RuntimeError('no status')

    exc = Hostile()
    assert le._error_text(exc) == ''
    assert le._error_status(exc, '') is None
    assert le._or_error_msg(exc, 'ru') == le._model_error_text('other', 'ru')

    message = rate_guard_setup()
    message.text = 'привет'
    replies = []

    async def record_reply(msg, text):
        replies.append(text)

    monkeypatch.setattr(lumen_routes, '_run_route', AsyncMock(side_effect=exc))
    monkeypatch.setattr(lumen_rich, '_safe_reply', record_reply)
    try:
        asyncio.run(lumen_message_core._handle_message_core(message))
    finally:
        lumen_chat_state.chat_state.pop(123, None)
    assert replies, 'человек остался без сервисного ответа'


def test_stopped_by_user_flag_does_not_leak_after_a_failed_turn(rate_guard_setup, monkeypatch):
    # Round 13 (message-core panel): the stop flag was cleared only on the success path, and after
    # a failure the next full response was marked interrupted, while «продолжить» resumed the wrong turn.
    from unittest.mock import AsyncMock

    message = rate_guard_setup()
    message.text = 'привет'
    state = {'stopped_by_user': True}
    monkeypatch.setattr(lumen_chat_state, 'get_state', lambda chat_id: state)
    monkeypatch.setattr(lumen_routes, '_run_route', AsyncMock(side_effect=ValueError('route exploded')))
    monkeypatch.setattr(lumen_rich, '_safe_reply', AsyncMock())
    try:
        asyncio.run(lumen_message_core._handle_message_core(message))
    finally:
        lumen_chat_state.chat_state.pop(123, None)
    assert 'stopped_by_user' not in state, 'флаг пережил сбойный ход'


def test_clean_draw_answer_keeps_a_noun_label_that_starts_the_description():
    from lumen import commands as lumen_commands
    # Round 13 (draw panel): noun labels from _DRAW_FILLER were stripped as a lead-in.
    for text in (
        "Portrait: woman in red dress",
        "Scene: a red fox in snow, golden hour",
        "A portrait, two dogs and a parrot in a park",
    ):
        assert lumen_commands._clean_draw_answer(text) == text, text
    assert lumen_commands._clean_draw_answer("Sure: a red cat") == "a red cat"
    assert lumen_commands._clean_draw_answer("Вот результат: рыжий кот у окна") == "рыжий кот у окна"


def test_draw_none_sentinel_reads_a_refusal_behind_a_noun_label():
    from lumen import commands as lumen_commands
    # Round 13 (draw panel): the broad slice lives only in failure search.
    for text in ("Portrait: NONE", "The picture: NONE", "Scene: NONE", "Sure: NONE"):
        assert lumen_commands._draw_none_sentinel(text), text
    # Round 15 (draw panel): the same slice must not eat the refusal itself.
    for text in ("NONE. Nothing more in the frame", "NONE. I can't draw that",
                 "**NONE**\nNothing else in the scene"):
        assert lumen_commands._draw_none_sentinel(text), text


def test_draw_none_sentinel_keeps_a_description_that_begins_with_no():
    from lumen import commands as lumen_commands
    # Round 15 (draw panel): «No, none of them are missing» is a description, not a refusal: the lead-in
    # slice left «none of them are missing», and the lenient rule treated it as NONE.
    for text in ("No, none of them are missing", "Now, none of the flags are missing",
                 "none of them are missing, parade at dusk"):
        assert not lumen_commands._draw_none_sentinel(text), text


def test_draw_prompt_ascii_keeps_a_fraction_attached_to_its_integer():
    from lumen import commands as lumen_commands
    # Round 13 (draw panel): «1½ cup» collapsed into «11/2 cup», «2×3 m» into «23 m».
    assert lumen_commands._draw_prompt_ascii("1\u00bd cup") == "1 1/2 cup"
    assert lumen_commands._draw_prompt_ascii("a \u00be inch") == "a 3/4 inch"
    assert lumen_commands._draw_prompt_ascii("a poster 2\u00d73 m wide") == "a poster 2*3 m wide"
    assert lumen_commands._draw_prompt_ascii("16\u00d79 grid") == "16*9 grid"


def test_conftest_env_guard_ignores_a_local_dotenv_file(tmp_path):
    # Round 13 (test-infra panel): the loader in bot.py inserts back exactly the names that
    # conftest removed, and in a checkout with .env tests saw transport and paths from the developer's
    # environment (in CI the file is absent, so the degradation is invisible). Check in a subprocess:
    # in the test process itself bot is already imported.
    import os
    import subprocess

    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    (tmp_path / ".env").write_text(
        "TELEGRAM_API_BASE_URL=https://tg-env.example.invalid\r\n"
        "RICH_MESSAGES_ENABLED=0\r\n",
        encoding="utf-8",
    )
    snippet = (
        "import sys; sys.path.insert(0, r'{repo}');"
        "exec(open(r'{conf}', encoding='utf-8').read(), {{'__name__': 'probe'}});"
        "import bot; import lumen.limits as lumen_limits; import lumen.transport_calls as ltc; print('PROBE', ltc.TELEGRAM_API_BASE_URL, lumen_limits.RICH_MESSAGES_ENABLED)"
    ).format(repo=repo, conf=os.path.join(repo, "tests", "conftest.py"))
    res = subprocess.run(
        [sys.executable, "-c", snippet], cwd=str(tmp_path),
        capture_output=True, text=True, timeout=180,
    )
    line = next((ln for ln in res.stdout.splitlines() if ln.startswith("PROBE")), "")
    assert line, f"бот не собрался импортироваться: {res.stderr[-400:]}"
    assert "api.telegram.org" in line and "True" in line, line


def test_tts_needs_a_full_frame_header_to_call_bytes_mp3():
    # Round 13 (TTS panel): two sync-word bytes are not enough — raw PCM with such a start went
    # to chat as unreadable speech.mp3.
    from lumen.tts import _looks_like_mp3, _tts_container_ext

    assert _looks_like_mp3(b"\xff\xfb\x90\x00") is True
    assert _looks_like_mp3(b"\xff\xe0\x00\x00") is False
    assert _looks_like_mp3(b"\x00\x10" * 8) is False
    assert _tts_container_ext(b"OggS\x00\x02") == ".ogg"
    assert _tts_container_ext(b"fLaC\x00\x00\x00\x22") == ".flac"
    assert _tts_container_ext(b"\x00\x00\x00\x18ftypM4A ") == ".m4a"
    assert _tts_container_ext(b"\x00\x10" * 8) is None


def test_tts_routes_a_compressed_container_instead_of_wrapping_pcm(monkeypatch):
    # Round 13 (TTS panel): OggS/fLaC/ftyp fell into the «сырой PCM» branch, and ffmpeg turned
    # them into a silent 1 s OGG, which also deducted neurons.
    import lumen.commands as lc
    from lumen.tts import TtsContainerUnusableError

    seen = {}

    async def capture_ffmpeg(*args, **kwargs):
        with open(args[3], "rb") as fh:
            seen["head"] = fh.read(4)
        seen["src"] = args[3]
        raise FileNotFoundError("ffmpeg")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture_ffmpeg)

    async def fake_ogg(text):
        return b"OggS\x00\x02" + b"\x00" * 200, "audio/opus", "m1"

    monkeypatch.setattr(lumen_commands, "_gemini_tts_bytes", fake_ogg)
    # Fallback: sendVoice accepts only OGG/MP3 by content, so a rejection is expected here,
    # but the source file sent must be Ogg itself, not a WAV wrapper.
    with pytest.raises(TtsContainerUnusableError):
        asyncio.run(lc._synthesize_tts_voice("текст"))
    assert seen["src"].endswith(".ogg") and seen["head"] == b"OggS"


def test_tts_accepts_a_streaming_wav_with_an_unknown_size():
    # Round 13 (TTS panel): ffmpeg writing to a non-seekable stream writes data size 0xFFFFFFFF with
    # a fully valid body — previously such synthesis was discarded as «пустой».
    import struct

    from lumen.tts import _tts_audio_from_response

    def streamed(body: bytes) -> bytes:
        # ffmpeg writing to a non-seekable stream writes both sizes as 0xFFFFFFFF: 36 + data_len
        # does not overflow here because the real header size is also a sentinel.
        return (
            b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)
            + b"data" + struct.pack("<I", 0xFFFFFFFF) + body
        )

    assert _tts_audio_from_response(_r10_inline_resp(streamed(b"\x00" * 4096))) is not None
    assert _tts_audio_from_response(_r10_inline_resp(streamed(b""))) is None


def test_sentry_chain_caps_agree_for_a_wide_exception_group():
    # Round 13 (Sentry panel): _exception_chain truncates by node count, while the safe copy
    # truncates only by depth. A wide group reached the scrubber with more values than
    # nodes in the chain, and types along with HTTP statuses drifted to the group width.
    import json

    from sentry_sdk.utils import exceptions_from_error_tuple

    canary = "WIDE-CANARY-9f2"
    children = [type(f"wide{i:03d}", (ValueError,), {})(f"provider said {canary}") for i in range(61)]
    children[7]._lumen_http_status = 429
    safe = bot._safe_exception(ExceptionGroup("task group", children), "Update error")
    chain = bot._exception_chain(safe)
    exc_info = (type(safe), safe, safe.__traceback__)
    values = exceptions_from_error_tuple(exc_info)
    assert len(values) == len(chain) == bot._EXCEPTION_CHAIN_LIMIT
    out = bot._scrub_event_secrets(
        {"exception": {"values": values}, "extra": {"p": canary}, "tags": {"c": canary}},
        {"exc_info": exc_info},
    )
    labels = [node._lumen_original_type.__name__ for node in chain]
    assert [v["type"] for v in out["exception"]["values"]] == labels
    assert [i for i, v in enumerate(out["exception"]["values"]) if "HTTP 429" in v["value"]] == [
        labels.index("wide007")
    ]
    assert canary not in json.dumps(out, ensure_ascii=False)


def test_tg_call_relay_nested_decode_error_is_unknown(monkeypatch):
    reasons = _r8_transport_env(monkeypatch, [])
    attempts = []

    async def method(**kwargs):
        attempts.append(kwargs)
        exc = RuntimeError("Authenticated proxy request failed: UnicodeDecodeError")
        # UnicodeDecodeError is a ValueError, not ClientError or OSError: the whitelist
        # _tg_relay_original does not see it, and a failure on an already sent request was retried as a duplicate.
        exc.original = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        raise exc

    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=2)) is lumen_transport_calls._TG_UNKNOWN
    assert len(attempts) == 1
    assert reasons == ["вызове (не-JSON ответ прокси)"]


def test_tg_call_relay_nested_incomplete_read_is_unknown(monkeypatch):
    reasons = _r8_transport_env(monkeypatch, [])
    attempts = []

    async def method(**kwargs):
        attempts.append(kwargs)
        exc = RuntimeError("Authenticated proxy request failed: IncompleteReadError")
        exc.original = asyncio.IncompleteReadError(b"", 10)
        raise exc

    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=2)) is lumen_transport_calls._TG_UNKNOWN
    assert len(attempts) == 1
    assert reasons == ["вызове (не-JSON ответ прокси)"]


def test_tg_call_wrapper_text_still_wins_over_nested_incomplete_read(monkeypatch):
    reasons = _r8_transport_env(monkeypatch, [])

    async def method(**kwargs):
        exc = RuntimeError("Response payload is not completed")
        exc.original = asyncio.IncompleteReadError(b"", 10)
        raise exc

    # The nested type check runs BEFORE wrapper substitution: the previous form must not degrade
    # into definite None (round 14, critic E1).
    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=2)) is lumen_transport_calls._TG_UNKNOWN
    assert reasons == ["вызове (не-JSON ответ прокси)"]


def test_tg_call_localized_network_error_is_counted_as_unknown(monkeypatch):
    from aiogram.exceptions import TelegramNetworkError
    import aiohttp

    reasons = _r8_transport_env(monkeypatch, [])
    attempts = []

    async def method(**kwargs):
        attempts.append(kwargs)
        exc = TelegramNetworkError(method=MagicMock(), message="Bot Network Error")
        # The Russian strerror does not contain reset/aborted/eof/disconnected: the disconnect branch did not fire,
        # caller code got definite None and sent a second POST, while the relay was not considered unhealthy.
        exc.original = aiohttp.ClientOSError(10054, "Удаленный хост принудительно разорвал связь")
        raise exc

    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=2)) is lumen_transport_calls._TG_UNKNOWN
    assert len(attempts) == 1
    assert reasons == ["вызове (сетевой сбой без текстовых признаков)"]


def _r14_guard_probe_containers():
    import lumen.chat_state as lcs
    import lumen.commands as lcmd
    import lumen.limits as ll
    import lumen.model_speed as lms
    import lumen.search as ls
    import lumen.tiktok as lt
    import lumen.typing_pace as pace

    return [
        (pace._edit_gate_ts, 424242),
        (pace._edit_gate_interval, 424242),
        (lms._latency_ema, "probe-model"),
        (lcs._replacement_ambiguous_clears, 424242),
        (lcs._replacement_publication_dirty, 424242),
        (ll._pending_picks, "probe-pick"),
        (ls._search_api_user_calls, 424242),
        (ls._reference_cache, "probe-ref"),
        (lt._DSP_TRACK_CACHE, "probe-track"),
        (lcmd._reserve_translate_memo, "probe-src"),
    ]


def test_r14_guard_pair_plants_containers_outside_chat_state():
    """Round 14 (test-infra panel, F5): seeding — the next test checks rollback."""
    containers = _r14_guard_probe_containers()
    for container, key in containers:
        if isinstance(container, set):
            container.add(key)
        else:
            container[key] = 1
    assert all(key in container for container, key in containers)


def test_r14_guard_pair_leaves_no_planted_containers():
    """The global guard must return containers outside chat_state (review 30.11.2026)."""
    leaked = [repr(c) for c, k in _r14_guard_probe_containers() if k in c]
    assert not leaked


def test_tg_call_relay_http_error_status_still_retries_next_host(monkeypatch):
    import aiohttp

    _r8_transport_env(monkeypatch, [])
    attempts = []

    async def method(**kwargs):
        attempts.append(kwargs)
        exc = RuntimeError("Authenticated proxy request failed: ClientResponseError")
        exc.original = aiohttp.ClientResponseError(
            request_info=MagicMock(), history=(), status=502, message="Bad Gateway"
        )
        raise exc

    # The relay failed itself: the request did not reach Telegram, so retry on the next host is allowed.
    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=1)) is None
    assert len(attempts) == 2


def test_scrub_event_survives_a_non_dict_value_entry():
    import bot
    # Round 15 (Sentry panel): a non-dict as the last element of values crashed scrub, and the event
    # was lost entirely — exactly what the list was already guarded against in the loop.
    event = {"exception": {"values": [{"type": "ValueError", "value": "raw user text"}, None,
                                       "сырой текст из интеграции"]},
             "logentry": {"message": "raw user text", "params": ["x"]}}
    out = bot._scrub_event_secrets(event, {})
    assert out is not None
    # Round 15 (critic D1): a non-dict could not simply be skipped — the serializer would send
    # it as is, and raw text would go to Sentry.
    shipped = out["exception"]["values"]
    assert all(isinstance(entry, dict) for entry in shipped)
    assert "сырой текст" not in repr(out)
    assert shipped[-1]["value"] == "Exception (details redacted)"
    assert out["logentry"]["formatted"] == "Exception (details redacted)"


def test_scrub_event_aligns_originals_from_the_root():
    import bot
    from sentry_sdk.utils import event_from_exception
    # Round 15 (Sentry panel): with a wide group, values is longer than our traversal, and the previous
    # head-based matching assigned a type and HTTP status to the wrong node.
    kids = []
    for i in range(60):
        try:
            raise [ValueError, KeyError, TypeError, IndexError][i % 4]("k%d" % i)
        except Exception as exc:
            kids.append(exc)
    group = ExceptionGroup("wide", kids)
    ev, _hint = event_from_exception(group)
    values = [v for v in ev["exception"]["values"] if isinstance(v, dict)]
    chain = bot._exception_chain(group)
    assert len(values) > len(chain)
    ev["logentry"] = {"message": "wide", "params": []}
    head = len(values) - len(chain)
    head_types = [v["type"] for v in values[:head]]
    out = bot._scrub_event_secrets(ev, {"exc_info": (type(group), group, group.__traceback__)})
    out_values = out["exception"]["values"]
    assert out_values[-1]["type"] == "ExceptionGroup"
    for offset, original in enumerate(reversed(chain)):
        assert out_values[len(out_values) - 1 - offset]["type"] == type(original).__name__
    # Nodes beyond the cap are absent for us — they must keep their own SDK type, not get someone else's.
    assert [v["type"] for v in out_values[:head]] == head_types


def test_exception_group_children_iterates_any_exceptions_container():
    import bot
    # Round 15 (Sentry panel): the SDK expands a generator and a mixed list, while our traversal
    # saw only a list/tuple entirely of exceptions and lost the sub-entry.
    class GenGroup(Exception):
        @property
        def exceptions(self):
            return (e for e in (ValueError("a"), KeyError("b")))

    assert len(bot._exception_chain(GenGroup("g"))) == 3

    class MixedGroup(Exception):
        @property
        def exceptions(self):
            return [ValueError("a"), "не исключение"]

    assert len(bot._exception_chain(MixedGroup("m"))) == 2

    class BoomGroup(Exception):
        @property
        def exceptions(self):
            raise RuntimeError("boom")

    assert len(bot._exception_chain(BoomGroup("b"))) == 1


def test_draw_bare_ack_never_becomes_a_prompt():
    import lumen.commands as lc
    # Round 15 (draw panel, F3): a 20+ character interjection passed the length gate and
    # became a prompt; the edit branch checks only the one-word gate.
    for ack in ("Perfect! Here you go.", "Sounds good, coming up!", "Great!", "Understood.",
                "Noted.", "Хорошо.", "Ладно, сделано", "Any time!"):
        assert lc._DRAW_CHATTER_RE.match(ack) or lc._DRAW_ACK_ONLY_RE.match(ack), ack
    # A real description does not break down into function words.
    for keep in ("A cat on the roof", "Great Barrier Reef at sunset poster",
                 "Понятная схема узла", "Good vibes neon sign", "Nice poster of a rocket"):
        assert not lc._DRAW_CHATTER_RE.match(keep), keep
        assert not lc._DRAW_ACK_ONLY_RE.match(keep), keep


def test_draw_happy_scene_keeps_its_adjective():
    import lumen.commands as lc
    # Round 15 (draw panel, F5): happy was in the stripping anchor, and «Happy, colorful circus scene»
    # lost its mood descriptor. The interjection-based slice remains.
    assert lc._strip_draw_preamble(
        "Happy, colorful circus scene with balloons") == "Happy, colorful circus scene with balloons"
    assert lc._strip_draw_preamble("Sure, a ginger cat on the roof") == "a ginger cat on the roof"
    assert lc._clean_draw_answer("Хорошо, вот промпт: кот на крыше") == "кот на крыше"


def test_draw_prompt_ascii_folds_glyphs_without_losing_letters():
    import lumen.commands as lc
    # Round 15 (draw panel, F4): NFKD decomposes № and Roman numerals into letters, and the previous
    # strict gate rolled back the whole fold — the prompt stayed non-ASCII and sana rejected it.
    assert lc._draw_prompt_ascii("dom № 5 in Moscow").isascii()
    assert lc._draw_prompt_ascii("Ⅳ roman numeral poster") == "IV roman numeral poster"
    assert lc._draw_prompt_ascii("2 \u00d7 3 = 6") == "2 * 3 = 6"
    assert lc._draw_prompt_ascii("10\u00f72") == "10/2"
    # Protection against loss of the object and letters remains the same.
    assert lc._draw_prompt_ascii("кот 16\u00d79") == "кот 16\u00d79"
    assert lc._draw_prompt_ascii("\u00f8l street") == "\u00f8l street"
    assert lc._draw_prompt_ascii("\u2615\u2615") == "\u2615\u2615"
    assert lc._draw_prompt_ascii("caf\u00e9") == "cafe"


def test_draw_filler_words_cannot_blow_up_the_regexes():
    import time
    import lumen.commands as lc
    # Round 15: the stopword list participates in three regexes; the token boundary must remain,
    # otherwise the webhook process (one for all) hangs on exponential backtracking.
    for probe in (("good " * 120) + "x", ("sounds good " * 60) + "!", "хорошо " * 120):
        started = time.monotonic()
        lc._DRAW_CHATTER_RE.match(probe)
        lc._DRAW_LABEL_META_RUN_RE.match(probe)
        lc._DRAW_ACK_ONLY_RE.match(probe)
        assert time.monotonic() - started < 0.5, probe[:20]


def test_error_status_skips_a_non_http_close_code():
    import lumen.errors as le
    # Round 15 (errors panel): genai puts the websocket close code (1008) in .status, while it keeps the HTTP code
    # in .code — the previous first int encountered gave 1008 and lost rate_limit.
    class GenaiLike(Exception):
        status = 1008
        code = 429

    err = GenaiLike("Too Many Requests")
    assert le._error_status(err, str(err)) == 429
    assert le._classify_model_error(le._error_status(err, str(err)), str(err)) == "rate_limit"

    class ResponseOnly(Exception):
        class _Inner:
            status = 403
        response = _Inner()

    err2 = ResponseOnly("forbidden")
    assert le._error_status(err2, str(err2)) == 403

    class Normal(Exception):
        status = 503

    assert le._error_status(Normal("unavailable"), "unavailable") == 503


def test_tg_call_hostile_exception_fields_keep_the_tri_state(monkeypatch):
    import asyncio
    import lumen.transport_calls as tc

    # Round 15 (transport panel, F17): a network exception's property or __str__ may throw,
    # and then _tg_call escapes instead of returning result / None / _TG_UNKNOWN.
    class BoomRetryAfter(Exception):
        @property
        def retry_after(self):
            raise ValueError("nope")

    class BoomOriginal(Exception):
        @property
        def original(self):
            raise TypeError("nope")

    for hostile in (BoomRetryAfter("flood"), BoomOriginal("reset")):
        async def scenario(exc=hostile):
            calls = []

            async def method(*args, **kwargs):
                calls.append(kwargs)
                raise exc

            async def close_session(*args, **kwargs):
                return None

            monkeypatch.setattr(tc, "_tg_relay_session", lambda: None, raising=False)
            out = await tc._tg_call(method, "sendMessage", retries=0,
                                    _session_closer=close_session)
            return out, len(calls)

        out, attempts = asyncio.run(scenario())
        assert out is None or out is tc._TG_UNKNOWN, type(hostile).__name__
        assert attempts == 1, type(hostile).__name__

    # The helpers themselves are total too.
    assert tc._tg_retry_after_sec(BoomRetryAfter("x")) is None
    assert tc._tg_relay_original(BoomOriginal("x")) is None
    assert tc._tg_is_post_response_garbage(BoomOriginal("x")) is False


def test_falsy_exception_node_ships_no_cause_or_children():
    import bot
    from sentry_sdk.utils import event_from_exception

    # Round 15 (Sentry panel, critic D2): the SDK reads the cause and children only from a truthy node
    # (`exc_value and ...`) and drops a falsy link (`if causing_exception:`).
    class FalsyWithChildren(Exception):
        def __bool__(self):
            return False

        @property
        def exceptions(self):
            return [ValueError("a"), KeyError("b")]

    class FalsyWithCause(Exception):
        def __bool__(self):
            return False

    class HostileBool(Exception):
        def __bool__(self):
            raise RuntimeError("no bool")

        @property
        def exceptions(self):
            return [ValueError("a")]

    def linked():
        inner = FalsyWithCause("host")
        try:
            raise ValueError("outer") from inner
        except ValueError as outer:
            return outer

    shapes = {
        "falsy node with children": FalsyWithChildren("g"),
        "falsy cause link": linked(),
        "falsy child inside a real group": ExceptionGroup("outer", [FalsyWithChildren("g")]),
    }
    for name, exc in shapes.items():
        ev, _hint = event_from_exception(exc)
        shipped = [v for v in ev["exception"]["values"] if isinstance(v, dict)]
        chain = bot._exception_chain(exc)
        assert len(chain) == len(shipped), (name, len(chain), len(shipped))
        safe = bot._safe_exception(exc, "probe")
        assert len(bot._exception_chain(safe)) == len(shipped), name
    # A hostile __bool__ must not crash either the traversal or the event niche: the SDK itself crashes
    # inside exceptions_from_error on such a shape, so we compare only our totality.
    assert len(bot._exception_chain(HostileBool("h"))) == 2
    assert type(bot._safe_exception(HostileBool("h"), "probe")).__name__.endswith("ExceptionGroup")
    assert bot._scrub_event_secrets(
        {"exception": {"values": [{"type": "HostileBool", "value": "raw", "module": "x"}]}},
        {"exc_info": (HostileBool, HostileBool("h"), None)},
    ) is not None


def test_draw_none_sentinel_cuts_a_label_only_at_a_strong_separator():
    from lumen.commands import _draw_none_sentinel
    # Round 15 (draw critic): slicing the lead-in up to the last NONE lost refusals like «ярлык: NONE of
    # them», while slicing to the first strong separator (except comma and period) catches them without touching
    # descriptions starting with «No, none ...».
    for refusal in (
        "The picture: NONE of them",
        "The picture: NONE of them are missing",
        "Portrait: NONE \u2014 nothing else to add",
        "\u041f\u0440\u043e\u043c\u043f\u0442: NONE \u2014 \u043d\u0438\u0447\u0435\u0433\u043e \u043b\u0438\u0448\u043d\u0435\u0433\u043e",
        "Sure! NONE",
        "NONE. Nothing more in the frame",
        "**NONE**\nNothing else in the scene",
    ):
        assert _draw_none_sentinel(refusal), refusal
    for description in (
        "No, none of them are missing",
        "No. None of them are missing",
        "Final image: none of the flags are missing, parade at dusk, 16:9 aspect ratio",
        "none of the dogs are in the yard, cat on a sofa, 3:2",
    ):
        assert not _draw_none_sentinel(description), description


def test_sentry_scrub_keeps_sdk_types_when_the_chain_diverges():
    import bot
    # Round 15 (critic D1): if our traversal lost a node in the middle of the tree, tail
    # alignment attributed someone else's type and HTTP status. Then we keep the SDK labels;
    # the text is still redacted.
    event = {"exception": {"values": [
        {"type": "ValueError", "value": "raw one"},
        {"type": "KeyError", "value": "raw two"},
        {"type": "TypeError", "value": "raw three"},
    ]}}
    try:
        raise ValueError("boom")
    except ValueError as exc:
        out = bot._scrub_event_secrets(event, {"exc_info": (type(exc), exc, None)})
    types = [entry["type"] for entry in out["exception"]["values"]]
    assert types == ["ValueError", "KeyError", "TypeError"]
    assert [entry["value"] for entry in out["exception"]["values"]] == [
        "ValueError (details redacted)", "KeyError (details redacted)", "TypeError (details redacted)",
    ]
    assert "raw" not in repr(out)


def test_tts_mp3_guess_reads_the_real_layer_bits():
    from lumen.tts import _looks_like_mp3, _tts_container_ext
    # Round 15 (TTS panel + critic): MPEG 2.5 was rejected, ADTS was treated as MP3.
    assert _looks_like_mp3(bytes.fromhex("ffe344c0")) is True
    assert _looks_like_mp3(bytes.fromhex("fffb9064")) is True
    assert _looks_like_mp3(bytes.fromhex("fff35044")) is True
    assert _looks_like_mp3(bytes.fromhex("fff15840")) is False
    assert _looks_like_mp3(bytes.fromhex("ffe00000")) is False
    assert _looks_like_mp3(bytes.fromhex("ffffffff")) is False
    assert _tts_container_ext(bytes.fromhex("fff15840")) == ".aac"
    assert _tts_container_ext(bytes.fromhex("fff1c040")) is None
    assert _tts_container_ext(b"\xff\xf1") is None


def test_tts_refuses_a_container_ffmpeg_could_not_decode(monkeypatch):
    import lumen.commands as lc
    from lumen.tts import TtsContainerUnusableError
    # Round 15 (TTS panel): PCM whose first bytes are a valid MPEG header went to chat
    # as speech.mp3 (48000 B of raw PCM, duration 0) or as noisy OGG with a neuron charge.
    pcm = bytes.fromhex("fffb9064") + b"\x00" * 400

    async def fake_exec(*args, **kwargs):
        return SimpleNamespace(pid=1, returncode=1, kill=lambda: None)

    async def fake_comm(proc, timeout=0):
        return b"", b""

    async def fake_bytes(text):
        return pcm, "audio/mpeg", "m1"

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(lc, "_communicate_process", fake_comm)
    monkeypatch.setattr(lumen_commands, "_gemini_tts_bytes", fake_bytes)
    with pytest.raises(TtsContainerUnusableError):
        asyncio.run(lc._synthesize_tts_voice("текст"))


# round 16, panel F: broken HTTP parsing and classifier totality

def _r16_wire(monkeypatch, reply: bytes, *, rst: bool):
    """How many POSTs the node received and which of the three states _tg_call returned. Only 127.0.0.1."""
    import socket
    import struct

    from aiogram import Bot
    from aiogram.client.telegram import TelegramAPIServer

    import lumen.telegram_transport as tr

    st = {"posts": 0}
    br = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=5)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", br)

    async def notify(*a, **k):
        return None

    async def no_rotate():
        return False

    monkeypatch.setattr(lumen_chat_state, "_notify_owner", notify)
    monkeypatch.setattr(lumen_transport_calls, "_rotate_telegram_proxy", no_rotate)

    async def scenario():
        async def handle(reader, writer):
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = await asyncio.wait_for(reader.read(8192), 10)
                if not chunk:
                    return
                head += chunk
            st["posts"] += 1
            writer.write(reply)
            await writer.drain()
            if rst:
                sock = writer.transport.get_extra_info("socket")
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                writer.transport.abort()
            else:
                writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        session = tr.IPv4AiohttpSession(
            api=TelegramAPIServer.from_base(f"http://127.0.0.1:{port}"),
            proxy_secret="", proxy_base_urls=(), timeout=6.0,
        )
        tg = Bot("123456:AUDIT", session=session)
        try:
            return await lumen_transport._tg_call(
                tg.send_message, chat_id=1, text="x", retries=1, call_timeout=6.0,
            )
        finally:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(session.close(), 2)
            server.close()

    return st, br, asyncio.run(asyncio.wait_for(scenario(), 30))


def test_tg_call_node_replies_non_http_is_unknown_not_duplicate(monkeypatch):
    # A node accepted POST and responded non-HTTP: definite None here = duplicate retry and slot return.
    st, br, res = _r16_wire(monkeypatch, b"not-a-status-line\r\n\r\n", rst=False)
    assert lumen_transport._tg_outcome_unknown(res) is True
    assert st["posts"] == 1
    assert br.consecutive_failures == 1


def test_tg_call_http_502_json_stays_retryable(monkeypatch):
    # Round 15 (panel F): a structural marker must not break failover. An HTTP response with JSON
    # has no HttpProcessingError in its cause, and the request must be retried on the next node.
    body = b'{"ok":false,"error_code":502,"description":"Bad Gateway"}'
    head = ("HTTP/1.1 502 Bad Gateway\r\nContent-Type: application/json\r\nConnection: close\r\n"
            "Content-Length: %d\r\n\r\n" % len(body)).encode()
    st, br, res = _r16_wire(monkeypatch, head + body, rst=False)
    assert res is None
    assert st["posts"] == 2


def test_tg_call_plain_text_relay_page_stays_unknown():
    # R4-03 legacy (verified on the round 16 baseline before the fix): non-JSON from a node after a response
    # = unknown outcome, slot is not returned. A retry would duplicate media, so the panel F fix
    # had to leave this branch untouched.
    import aiohttp
    import lumen.transport_calls as tc

    err = RuntimeError("RelayError")
    err.original = aiohttp.ContentTypeError(MagicMock(), (), message="Cannot connect to host")
    assert tc._tg_is_post_response_garbage(err) is True
    assert tc._tg_is_response_parse_garbage(err) is False
def test_response_parse_garbage_is_structural_not_a_status_number():
    import aiohttp
    from aiohttp.http_exceptions import HttpProcessingError

    import lumen.transport_calls as tc

    plain = aiohttp.ClientResponseError(MagicMock(), (), status=502, message="Bad Gateway")
    assert tc._tg_is_response_parse_garbage(plain) is False
    assert tc._tg_is_post_response_garbage(plain) is False

    parsed = aiohttp.ClientResponseError(MagicMock(), (), status=400, message="Bad status line")
    parsed.__cause__ = HttpProcessingError(code=400, message="Bad status line")
    assert tc._tg_is_response_parse_garbage(parsed) is True
    assert tc._tg_is_post_response_garbage(parsed) is True

    # Relay wrapper: the root cause makes the decision, not the wrapper's name.
    wrapped = RuntimeError("RelayError")
    wrapped.original = parsed
    assert tc._tg_is_post_response_garbage(wrapped) is True


def test_tg_call_survives_str_raising_base_exception(monkeypatch):
    # A __str__ that throws CancelledError escaped the _tg_call except block: caller code
    # lost the tri-state, the slot was not returned, and fallback was not sent (round 15, panel F).
    reasons = []

    async def fake_handler(reason):
        reasons.append(reason)

    br = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=5)
    monkeypatch.setattr(lumen_transport_calls, "_handle_proxy_failure", fake_handler)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", br)

    class BadStr(Exception):
        def __str__(self):
            raise asyncio.CancelledError()

    calls = []

    async def method(**kwargs):
        calls.append(kwargs)
        raise BadStr()

    assert asyncio.run(lumen_transport._tg_call(method, chat_id=1, retries=1)) is None
    assert len(calls) == 2


def test_tg_call_proxy_garbage_unknown_still_logs_the_failure(caplog, monkeypatch):
    # Round 16: the «не-JSON ответ прокси» branch exited _tg_call before the common log line,
    # and Space was left with neither the error class nor the method name.
    import logging

    import lumen.transport_calls as tc

    async def fake_handler(reason):
        return None

    br = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=5)
    monkeypatch.setattr(lumen_transport_calls, "_handle_proxy_failure", fake_handler)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", br)

    import aiohttp

    err = RuntimeError("RelayError")
    err.original = aiohttp.ClientPayloadError("Response payload is not completed: <TransferEncodingError: 400>")

    async def method(**kwargs):
        raise err

    with caplog.at_level(logging.WARNING, logger="bot"):
        res = asyncio.run(tc._tg_call(method, chat_id=1, retries=1))
    assert lumen_transport._tg_outcome_unknown(res) is True
    assert "[telegram] call failed" in caplog.text
    # We intentionally do not log the root cause (in .original aiogram may hold the token):
    # the line must contain at least the wrapper class name by which the node is recognized.
    assert "RuntimeError: RelayError" in caplog.text


def test_tg_call_unknown_outcome_beats_node_controlled_text(monkeypatch, caplog):
    # Round 16 (critic 1): aiohttp embeds the node's raw bytes into the ClientPayloadError text, and the phrase
    # «message is not modified» from the tail of _tg_call turned unknown into definite None and also zeroed
    # the relay counter: the slot was returned while media accepted by the node could be sent again (R4-03).
    import aiohttp

    br = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=5)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", br)

    async def notify(*a, **k):
        return None

    async def no_rotate():
        return False

    monkeypatch.setattr(lumen_chat_state, "_notify_owner", notify)
    monkeypatch.setattr(lumen_transport_calls, "_rotate_telegram_proxy", no_rotate)

    seen = []

    async def method(**kwargs):
        seen.append(kwargs)
        err = RuntimeError("Relay torn response")
        err.original = aiohttp.ClientPayloadError("Invalid chunk length b'message is not modified'")
        raise err

    res = asyncio.run(lumen_transport._tg_call(method, chat_id=1, text="x", retries=0, call_timeout=5.0))
    assert lumen_transport._tg_outcome_unknown(res) is True
    assert br.consecutive_failures == 1
    assert len(seen) == 1
    assert "[telegram] call failed" in caplog.text


def test_tg_call_decode_error_with_digit_relay_page_is_unknown(monkeypatch):
    # Round 16 (critic 3): aiogram ClientDecodeError prints the raw response body in «Content:»,
    # and its MRO passes under neither TelegramNetworkError nor aiohttp.ClientError. The number from
    # the relay page («error 403») was scraped by text, the client error branch fired before
    # the garbage branch, and the outcome «тело не разобрано» turned into definite None: slot return and
    # retry of media already accepted by the node.
    from aiogram.exceptions import ClientDecodeError

    # Round 18 (critic V): the text matcher _looks_like_proxy_garbage also saw «decode»
    # and gave unknown without an isinstance guard, so the test did not pin the fix itself. The guard
    # remains the only path to unknown.
    import lumen.transport_calls as tc

    monkeypatch.setattr(tc, "_looks_like_proxy_garbage", lambda exc: False)

    br = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=5)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", br)

    async def notify(*a, **k):
        return None

    async def no_rotate():
        return False

    monkeypatch.setattr(lumen_chat_state, "_notify_owner", notify)
    monkeypatch.setattr(lumen_transport_calls, "_rotate_telegram_proxy", no_rotate)

    async def one(body):
        async def method(**kwargs):
            raise ClientDecodeError("Failed to decode", original=None, data=body)

        return await lumen_transport._tg_call(method, chat_id=1, text="x", retries=0, call_timeout=5.0)

    res = asyncio.run(one(b'{"error 403 Forbidden": true}'))
    assert lumen_transport._tg_outcome_unknown(res) is True
    assert br.consecutive_failures == 1


def test_tg_call_wire_relay_error_page_with_digits_is_unknown(monkeypatch):
    # Positive control on a real loopback node: POST accepted, response is 200 + html page
    # «error 403», and aiogram raises specifically ClientDecodeError. Without parsing this would look like
    # a client error 403 -> definite None -> slot return and media duplicate.
    # Round 18 (critic V): the text matcher _looks_like_proxy_garbage also saw «decode»
    # and gave unknown without an isinstance guard, so the test did not pin the fix itself. The guard
    # remains the only path to unknown.
    import lumen.transport_calls as tc
    monkeypatch.setattr(tc, "_looks_like_proxy_garbage", lambda exc: False)
    page = b"<html>nginx error 403 forbidden</html>"
    reply = (b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\nContent-Length: "
             + str(len(page)).encode() + b"\r\n\r\n" + page)
    st, br, res = _r16_wire(monkeypatch, reply, rst=False)
    assert lumen_transport._tg_outcome_unknown(res) is True
    assert st["posts"] == 1
    assert br.consecutive_failures == 1


def test_tg_call_wire_deserialize_error_body_is_unknown_single_post(monkeypatch):
    # Round 17 (panel C, critic K1): the body parses as JSON but does not fit the Telegram response
    # model, and aiogram raises ClientDecodeError with the text «Failed to deserialize object» —
    # without the word «decode», text matching did not see it, and the mutation went into a blind retry: two
    # POSTs for one message and the broken-node counter untouched.
    page = b'{"ok": true, "result": {"id": 9, "error 403": "Forbidden"}}'
    reply = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
             + str(len(page)).encode() + b"\r\n\r\n" + page)
    st, br, res = _r16_wire(monkeypatch, reply, rst=False)
    assert lumen_transport._tg_outcome_unknown(res) is True
    assert st["posts"] == 1
    assert br.consecutive_failures == 1


def test_tg_is_client_error_never_scrapes_aiogram_typed_text():
    # Round 17 (panel A): aiogram already chose the class by HTTP status, and its str() = description
    # from the node's body. A number like «error 403» in this description was scraped from text, and a 5xx from a foreign
    # node was considered a client error: definite None (slot return, retry of accepted media) plus
    # note_success() on a broken relay. Real 4xx are covered by types; text is not needed for them.
    from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter, TelegramServerError

    import lumen.transport_calls as tc

    bad = TelegramBadRequest(method=None, message="Bad Request: bot was blocked by the user")
    assert tc._tg_is_client_error(bad) is True
    server = TelegramServerError(method=None, message="Internal server error: upstream error 403 from edge")
    assert tc._tg_is_client_error(server) is False
    flood = TelegramRetryAfter(method=None, message="Too many requests: retry after 30", retry_after=30)
    assert tc._tg_is_client_error(flood) is False
    assert tc._tg_retry_after_sec(flood) == 30.0


def test_tg_call_decode_error_body_never_reaches_log(monkeypatch, caplog):
    # Round 17 (critic K3): pydantic truncates the repr of the response body in the middle, so replacing the whole
    # BOT_TOKEN in _tg_log_text does not find the value, and a token fragment (along with the message text and
    # the group name from the body) goes into the Space log. For ClientDecodeError we print only the class name
    # and the service field message: the raw body belongs to the node and is not needed for diagnostics.
    from aiogram.exceptions import ClientDecodeError

    fake = "123456789:AA" + "Zq" * 15
    monkeypatch.setattr(lumen_config, "BOT_TOKEN", fake)
    br = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=5)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", br)

    async def notify(*a, **k):
        return None

    async def no_rotate():
        return False

    monkeypatch.setattr(lumen_chat_state, "_notify_owner", notify)
    monkeypatch.setattr(lumen_transport_calls, "_rotate_telegram_proxy", no_rotate)

    fragment = fake[3:33]
    body = f"nginx 502 for {fragment}/setWebhook, chat title «Рабочий чат», text «привет»"

    async def one():
        async def method(**kwargs):
            raise ClientDecodeError("Failed to decode object", original=None, data=body)

        return await lumen_transport._tg_call(method, chat_id=1, text="x", retries=0, call_timeout=5.0)

    with caplog.at_level(logging.WARNING, logger="bot"):
        res = asyncio.run(one())
    assert lumen_transport._tg_outcome_unknown(res) is True
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "[telegram] call failed" in logged
    assert fragment not in logged
    assert "Рабочий чат" not in logged

def test_reserve_user_daily_survives_garbage_counters(monkeypatch):
    # A broken counter field in a restored snapshot must not leave a person without an answer:
    # peek returns a dict without normalizing _user_daily_entry, and a bare int() threw ValueError
    # from _reserve_user_daily even before the try in the chat handler (round 17, panel D; the file's
    # convention is «each conversion is wrapped in try/except»).
    import lumen.quotas as lq

    uid = 999888601
    monkeypatch.setattr(lq, "_last_quota_check_monotonic", -1e9)
    monkeypatch.setitem(lumen_quotas.GLOBAL_QUOTA, "quota_day", lumen_state_storage._current_quota_day())
    monkeypatch.setitem(lumen_quotas.GLOBAL_QUOTA, lq.USER_DAILY_KEY, {
        str(uid): {"total": "три", "gemini": None, "tts": [1], "draw": {"a": 1}, "bonus": "x"},
    })
    reservation = lumen_quotas._reserve_user_daily(uid, total=1, tts=1)
    assert reservation is not None
    entry = lumen_quotas.GLOBAL_QUOTA[lq.USER_DAILY_KEY][str(uid)]
    # Garbage is read as zero (as in _user_daily_*_exhausted), so reserve = 1, not 1+garbage.
    assert entry["total"] == 1
    assert entry["tts"] == 1


def test_refund_user_daily_survives_garbage_counters(monkeypatch):
    # The same bare int() in _refund_user_daily: the delayed slot return crashed in the callback,
    # and the counter stayed charged until midnight for a response that never happened.
    import lumen.quotas as lq

    uid = 999888602
    monkeypatch.setattr(lq, "_last_quota_check_monotonic", -1e9)
    monkeypatch.setitem(lumen_quotas.GLOBAL_QUOTA, "quota_day", lumen_state_storage._current_quota_day())
    monkeypatch.setitem(lumen_quotas.GLOBAL_QUOTA, lq.USER_DAILY_KEY, {str(uid): {"total": 0}})
    reservation = lumen_quotas._reserve_user_daily(uid, total=1, tts=1, draw=1)
    assert reservation is not None
    entry = lumen_quotas.GLOBAL_QUOTA[lq.USER_DAILY_KEY][str(uid)]
    entry["total"] = "три"
    entry["tts"] = [1]
    entry["draw"] = {"a": 1}
    lumen_quotas._refund_user_daily(uid, reservation=reservation, total=1, tts=1, draw=1)
    assert entry["total"] == 0
    assert entry["tts"] == 0
    assert entry["draw"] == 0


def test_quota_rollover_throttle_falls_back_on_bad_reset_helper(monkeypatch):
    # lumen_quotas.py:136-137: if _quota_day_reset_in_sec throws (broken zone), the throttle
    # falls back to _QUOTA_CHECK_THROTTLE_SEC; this branch was not covered by tests before.
    import time as _time

    import lumen.quotas as lq

    monkeypatch.setattr(lq, "_last_quota_check_monotonic", _time.monotonic() - 1e6)
    monkeypatch.setattr(lq, "_quota_rollover_due_mono", _time.monotonic() - 1e6)
    monkeypatch.setattr(lumen_state_storage, "_quota_day_reset_in_sec", lambda: (_ for _ in ()).throw(RuntimeError("bad zone")))
    monkeypatch.setitem(lumen_quotas.GLOBAL_QUOTA, "quota_day", lumen_state_storage._current_quota_day())
    before = _time.monotonic()
    lq._reset_quota_if_new_day()
    due = lq._quota_rollover_due_mono
    assert before <= due <= before + lq._QUOTA_CHECK_THROTTLE_SEC + 1.0

def test_deferred_user_daily_refund_lands_once_when_entry_returns(monkeypatch):
    # Round 18 coverage (panel D): the previous test checked only that the token survived, but not that
    # the delayed return landed exactly once when the record came back. Otherwise the slot is burned
    # until midnight for a response that never happened.
    import lumen.quotas as lq

    uid = 999888603
    monkeypatch.setattr(lq, "_last_quota_check_monotonic", -1e9)
    monkeypatch.setitem(lumen_quotas.GLOBAL_QUOTA, "quota_day", lumen_state_storage._current_quota_day())
    bucket = lumen_quotas.GLOBAL_QUOTA.setdefault(lq.USER_DAILY_KEY, {})
    reservation = lumen_quotas._reserve_user_daily(uid, total=1, tts=1, draw=1)
    assert reservation is not None
    assert (reservation.total, reservation.tts, reservation.draw) == (1, 1, 1)
    # A snapshot that does not exist yet (restore has not been applied yet): the return must be deferred.
    saved = bucket.pop(str(uid))
    lq._release_user_daily_reservation(uid, reservation)
    assert (reservation.total, reservation.tts, reservation.draw) == (1, 1, 1)
    bucket[str(uid)] = saved
    lq._release_user_daily_reservation(uid, reservation)
    assert (bucket[str(uid)]["total"], bucket[str(uid)]["tts"], bucket[str(uid)]["draw"]) == (0, 0, 0)
    assert (reservation.total, reservation.tts, reservation.draw) == (0, 0, 0)
    # The third release must neither double the return nor go negative.
    lq._release_user_daily_reservation(uid, reservation)
    assert (bucket[str(uid)]["total"], bucket[str(uid)]["tts"], bucket[str(uid)]["draw"]) == (0, 0, 0)

def test_tg_call_api_error_description_never_reaches_the_log(monkeypatch, caplog):
    # Round 18 (panel U): aiogram builds TelegramBadRequest/ServerError from the response
    # body's description (check_response), so «TelegramAPIError: …» in the Space log is raw node bytes:
    # a URL-encoded token fragment, group name, message text. The ClientDecodeError branch
    # was closed in round 17; the other API errors remained.
    from urllib.parse import quote

    from aiogram.exceptions import TelegramServerError

    fake = "123456789:" + "Aa" * 15
    monkeypatch.setattr(lumen_config, "BOT_TOKEN", fake)

    async def method(**kwargs):
        raise TelegramServerError(
            method="sendPhoto",
            message=f"upstream {quote(fake, safe='')}/sendPhoto, чат «Рабочий чат», текст «привет»",
        )

    with caplog.at_level(logging.WARNING, logger="bot"):
        asyncio.run(lumen_transport._tg_call(method, chat_id=1, text="x", retries=0, call_timeout=5.0))
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "[telegram] call failed" in logged
    assert fake not in logged
    assert quote(fake, safe="") not in logged
    assert "Рабочий чат" not in logged
    assert "привет" not in logged
    # The class name remains: that is how the node is recognized.
    assert "TelegramServerError" in logged


def test_tg_call_network_error_keeps_its_own_message(monkeypatch, caplog):
    # Round 18 (critic X1): the TelegramAPIError guard must not swallow TelegramNetworkError —
    # its message is assembled by aiohttp from its own connection error, not from the node body, and by this
    # text the node is distinguished. (TelegramEntityTooLarge inherits from it, but comes from
    # check_response with the node's description and is therefore swallowed intentionally.)
    from aiogram.exceptions import TelegramNetworkError

    async def method(**kwargs):
        raise TelegramNetworkError(method="sendPhoto", message="Connection timeout to host relay")

    with caplog.at_level(logging.WARNING, logger="bot"):
        asyncio.run(lumen_transport._tg_call(method, chat_id=1, text="x", retries=0, call_timeout=5.0))
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "[telegram] call failed" in logged
    assert "TelegramNetworkError: HTTP Client says - Connection timeout to host relay" in logged


def test_tg_breaker_not_reset_by_node_text_in_server_error(monkeypatch):
    # Round 18 (panel U): the _tg_call tail reads «message is not modified» from the node text without
    # a type guard, so a 5xx with such a phrase zeroed the broken relay counter and downgraded the result to
    # definite None: the slot was returned, media accepted by the node was sent again, and the node was not rotated.
    from aiogram.exceptions import TelegramServerError

    br = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=5)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", br)
    for _ in range(4):
        br.note_failure()

    posts = []

    async def method(**kwargs):
        posts.append(kwargs)
        raise TelegramServerError(method="editMessageText", message="oops, message is not modified")

    res = asyncio.run(lumen_transport._tg_call(method, chat_id=1, text="x", retries=1, call_timeout=5.0))
    assert lumen_transport._tg_outcome_unknown(res) is False
    assert br.consecutive_failures == 4
    assert len(posts) == 2


def test_tg_breaker_still_reset_by_genuine_client_noop(monkeypatch):
    # Same round: a genuine 400 «message is not modified» is a semantic no-op, and streaming
    # relies on it (tests/test_bot_streaming.py). The type guard must preserve this path.
    from aiogram.exceptions import TelegramBadRequest

    br = lumen_telegram_transport._TelegramProxyCircuitBreaker(cooldown_sec=20.0, trip_threshold=5)
    monkeypatch.setattr(lumen_transport_calls, "_tg_proxy_breaker", br)
    for _ in range(4):
        br.note_failure()

    async def method(**kwargs):
        raise TelegramBadRequest(method="editMessageText", message="message is not modified")

    res = asyncio.run(lumen_transport._tg_call(method, chat_id=1, text="x", retries=0, call_timeout=5.0))
    assert res is None
    assert br.consecutive_failures == 0

def test_daily_counters_survive_infinity_and_negative_balance(monkeypatch):
    # Round 18 (panel Q): int(float("inf")) raises OverflowError, which was not in
    # the counter readers' except tuple, and a raw negative peek turned tts/draw into a negative
    # and produced about 10000 extra attempts per day.
    import lumen.quotas as lq

    uid = 999888701
    monkeypatch.setattr(lq, "_last_quota_check_monotonic", -1e9)
    monkeypatch.setitem(lumen_quotas.GLOBAL_QUOTA, "quota_day", lumen_state_storage._current_quota_day())
    bucket = lumen_quotas.GLOBAL_QUOTA.setdefault(lq.USER_DAILY_KEY, {})
    bucket[str(uid)] = {"total": float("inf"), "gemini": 0, "tts": float("-inf"), "draw": -9999, "bonus": 0}

    reservation = lumen_quotas._reserve_user_daily(uid, total=1, tts=1, draw=1)
    assert reservation is not None
    entry = bucket[str(uid)]
    assert (entry["total"], entry["tts"], entry["draw"]) == (1, 1, 1)


# Round 19 (R-F2): non-numbers in the storage snapshot
# Decisive vote: «бот сам пишет NaN в квоту» was disproved — quota writers already have
# allow_nan=False, and load rejects literals. What remains is defense-in-depth: chat snapshot
# dumps and int()/float() readers. Reachable through external storage corruption (low severity),
# but the bot must not crash or lock out the feature.


class _AdminReq:
    headers = {}


def test_chat_snapshot_writers_reject_non_finite(monkeypatch):
    captured = []
    monkeypatch.setattr(lcs, "_state_load_failed", False)
    monkeypatch.setattr(lumen_chat_state, "_storage_write_text",
                        lambda key, path, payload: captured.append(payload) or True)
    assert lcs._save_chat_to_storage(777002, {"history": [], "last_drawn_at": float("nan"),
                                              "last_activity": 0.0}) is False
    assert captured == []
    assert asyncio.run(lcs._save_chat_to_storage_limited(
        777003, {"history": [], "last_activity": float("inf")})) is False
    assert captured == []


def test_stats_entry_survives_infinity(monkeypatch):
    monkeypatch.setattr(lq, "_last_quota_check_monotonic", -1e9)
    lumen_quotas.GLOBAL_QUOTA["stats"] = {"messages_received": float("inf")}
    assert lq._stats_entry()["messages_received"] == 0


def test_image_usage_total_survives_infinity():
    lumen_quotas.GLOBAL_QUOTA["image"] = {"cf": {"used": float("inf"), "neurons": 1.0}}
    assert lq._image_usage_total() == 0


def test_image_neurons_total_infinity_falls_back_to_frames():
    # Infinity must not lock images until midnight, and NaN must not hide usage:
    # both go into the already documented frame-count calculation.
    lumen_quotas.GLOBAL_QUOTA["image"] = {"cf": {"used": 1, "neurons": float("inf")}}
    assert lq._image_neurons_total() == pytest.approx(lq.IMAGE_UNIT_NEURONS)
    lumen_quotas.GLOBAL_QUOTA["image"] = {"cf": {"used": 2, "neurons": float("nan")}}
    assert lq._image_neurons_total() == pytest.approx(2 * lq.IMAGE_UNIT_NEURONS)


def test_record_quota_usage_survives_infinity(monkeypatch):
    monkeypatch.setattr(lq, "_last_quota_check_monotonic", -1e9)
    lumen_quotas.GLOBAL_QUOTA["gemini"] = {"m1": {"used": float("inf"), "exhausted_at": None,
                                         "cooldown_until": None}}
    lq._record_quota_usage("gemini", "m1")
    assert lumen_quotas.GLOBAL_QUOTA["gemini"]["m1"]["used"] == 1


def test_note_image_success_never_persists_non_finite(monkeypatch):
    monkeypatch.setattr(lq, "_last_quota_check_monotonic", -1e9)
    lumen_quotas.GLOBAL_QUOTA["image"] = {"cf": {"used": float("inf"), "neurons": float("inf")}}
    lq._note_image_success("cf", units=1.0)
    entry = lumen_quotas.GLOBAL_QUOTA["image"]["cf"]
    assert entry["used"] == 1
    assert entry["neurons"] == pytest.approx(lq.IMAGE_UNIT_NEURONS)
    # A charged entry must serialize: otherwise the quota is not saved until midnight.
    json.dumps({"image": {"cf": entry}}, allow_nan=False)


def test_corrupt_quota_file_rejected_and_export_asks_retry(monkeypatch):
    # Normal protection, not a crash: the validator rejects Infinity, reservations are closed,
    # /export_state asks for a retry so cron does not commit an empty snapshot.
    raw = json.dumps({"gemini": {}, "user_daily": {"1": {"total": 1}}, "stats": {}})
    raw = raw.replace('"total": 1', '"total": Infinity')
    monkeypatch.setattr(lumen_chat_state, "_storage_read_text", lambda key, path: raw)
    assert lq.load_global_quota() is False
    assert lcs._quota_load_failed is True
    assert lq._reserve_user_daily(123456, total=1) is None
    monkeypatch.setattr(lumen_admin, "_check_admin_key", lambda request: True)
    monkeypatch.setattr(lcs, "_state_load_failed", False)
    monkeypatch.setattr(bot, "_state_ready", True, raising=False)
    assert asyncio.run(lumen_admin.export_state(_AdminReq())).status_code == 503

def test_cloudflare_error_status_is_structural_not_text():
    # Round 22 (panel M + critics r22M2/r22V2): the body «upstream status 503» with an honest
    # HTTP 200 was read as a status, and the provider got parked on a false 503.
    import lumen.images as li

    body = {"success": False, "errors": [{"message": "upstream status 503"}]}
    try:
        li._cloudflare_image_result(200, None, body)
        raise AssertionError("ожидался ImageProviderError")
    except li.ImageProviderError as exc:
        assert bot._exception_http_status(exc) == 200
    try:
        li._cloudflare_image_result(429, 30.0, {"errors": [{"message": "daily allocation"}]})
        raise AssertionError("ожидался ImageBudgetExhaustedError")
    except li.ImageBudgetExhaustedError as exc:
        assert bot._exception_http_status(exc) == 429


# Round 20 (coverage panel r20T): two closed Round 18 fixes without regression
# Panel measurement: reverting the counter reads in lumen_commands.py (Round 18, panel Q) and removing
# max(0, ...) in lumen_quotas._daily_field leave the entire gate green. Below are tests that
# are red on exactly these two mutations.

def test_draw_series_refusal_certain_survives_poisoned_peek(monkeypatch):
    # Round 18 (panel Q): the advisory series check read peek with a bare int(...), and int(float("inf"))
    # raises OverflowError, which was not in the except tuple — the whole incoming update crashed,
    # not just the image rejection. Garbage must read as zero: «не блокировать», as before.
    from lumen import commands as lumen_commands

    uid, chat_id = 777531, 999931
    incoming, saved_day = _daily_case(monkeypatch, uid, chat_id, 12401)
    monkeypatch.setattr(lumen_chat_state, "_image_budget_exhausted", lambda: False)
    monkeypatch.setattr(bot, "DAILY_USER_DRAW_LIMIT", 5)
    monkeypatch.setattr(bot, "DAILY_USER_MESSAGE_LIMIT", 30)
    try:
        bucket = lumen_quotas.GLOBAL_QUOTA.setdefault(lq.USER_DAILY_KEY, {})
        bucket[str(uid)] = {"total": float("inf"), "gemini": 0, "tts": 0, "draw": float("inf"), "bonus": 0}
        assert lumen_commands._draw_series_refusal_certain(incoming) is False
        # Same peek when negative: reads as zero, no exception.
        bucket[str(uid)] = {"total": -9999, "gemini": 0, "tts": -9999, "draw": -9999, "bonus": 0}
        assert lumen_commands._draw_series_refusal_certain(incoming) is False
        # The clamp must not hide real usage (the «всегда 0» mutant turns red here).
        bucket[str(uid)] = {"total": 0, "gemini": 0, "tts": 0, "draw": 5, "bonus": 0}
        assert lumen_commands._draw_series_refusal_certain(incoming) is True
    finally:
        _daily_cleanup(uid, chat_id, saved_day)


def test_inline_tts_denies_poisoned_peek_without_crash(monkeypatch):
    # Round 18 (panel Q), second location: in the /tts rejection branch the counter was read with the same bare int().
    # Infinity crashed the whole TTS, and -9999 under a tight limit looked like «место есть» and went
    # into synthesis instead of rejection. Expected: one chat reply, no voice sent.
    import lumen.chat_state as lcs

    uid, chat_id = 777532, 999932
    incoming, saved_day = _daily_case(monkeypatch, uid, chat_id, 12402)
    # The reservation has already failed — next comes that same branch with peek; without this stub the test would check
    # not the counter reader but the reservation arithmetic.
    fake_bot, notices = _tts_script(monkeypatch, ["ok", "ok"], 2)
    monkeypatch.setattr(lumen_quotas, "_reserve_user_daily", lambda *args, **kwargs: None)
    monkeypatch.setattr(bot, "DAILY_USER_MESSAGE_LIMIT", 30)
    monkeypatch.setattr(bot, "DAILY_USER_TTS_LIMIT", 1)
    monkeypatch.setattr(lcs, "_quota_load_failed", False, raising=False)

    def fake_t(chat_id_, key, **kw):
        return f"<{key}>"

    monkeypatch.setattr(lumen_chat_state, "_t", fake_t)
    monkeypatch.setattr(lumen_errors, "_model_error_text", lambda kind, lang: "<fallback>")
    try:
        bucket = lumen_quotas.GLOBAL_QUOTA.setdefault(lq.USER_DAILY_KEY, {})
        bucket[str(uid)] = {"total": float("inf"), "gemini": 0, "tts": float("inf"), "draw": 0, "bonus": 0}
        asyncio.run(lumen_commands.inline_tts(incoming, "text"))
        assert notices == ["<user_daily_tts>"], notices
        assert fake_bot.calls == 0
        notices[:] = []
        bucket[str(uid)] = {"total": -9999, "gemini": 0, "tts": -9999, "draw": -9999, "bonus": 0}
        asyncio.run(lumen_commands.inline_tts(incoming, "text"))
        # A negative remainder = exhausted, not «бесконечный запас попыток».
        assert notices == ["<user_daily_tts>"], notices
        assert fake_bot.calls == 0
    finally:
        _daily_cleanup(uid, chat_id, saved_day)


def test_daily_field_negative_counter_is_zero():
    # Round 18 (panel Q), the clamp itself in _daily_field. The Round 18 test goes through _reserve_user_daily,
    # where the entry first normalizes _user_daily_entry, so removing max(0, ...) does not make the gate
    # red — here the clamp is pinned directly, without normalization at the input.
    assert lq._daily_field({"tts": -9999}, "tts") == 0
    assert lq._daily_field({"draw": -2.7}, "draw") == 0
    assert lq._daily_field({"total": -9999}, "total") == 0
    # The flip side: the clamp is not required to hide real usage and must not raise —
    # OverflowError from Infinity and a garbage field read as zero.
    assert lq._daily_field({"total": 3}, "total") == 3
    assert lq._daily_field({"gemini": float("inf")}, "gemini") == 0
    assert lq._daily_field({"total": "три"}, "total") == 0
    assert lq._daily_field(None, "total") == 0


def test_negative_daily_balance_does_not_grant_extra_attempts(monkeypatch):
    # Round 18 (panel Q) through live peek: without the clamp in _daily_field the reservation check
    # (-9999 + 2 > 1) reads as «место есть», and the person gets thousands of extra attempts plus
    # a quota charge for TTS that the tight limit had already closed.
    import lumen.chat_state as lcs

    uid = 999888703
    monkeypatch.setattr(lq, "_last_quota_check_monotonic", -1e9)
    monkeypatch.setattr(lcs, "_quota_load_failed", False, raising=False)
    monkeypatch.setitem(lumen_quotas.GLOBAL_QUOTA, "quota_day", lumen_state_storage._current_quota_day())
    monkeypatch.setattr(bot, "DAILY_USER_MESSAGE_LIMIT", 1)
    monkeypatch.setattr(bot, "DAILY_USER_TTS_LIMIT", 1)
    monkeypatch.setattr(bot, "DAILY_USER_DRAW_LIMIT", 1)
    bucket = lumen_quotas.GLOBAL_QUOTA.setdefault(lq.USER_DAILY_KEY, {})
    bucket[str(uid)] = {"total": -9999, "gemini": 0, "tts": -9999, "draw": -9999, "bonus": 0}
    assert lumen_quotas._reserve_user_daily(uid, total=2, tts=2) is None
    # Rejection neither creates nor normalizes the entry (peek invariant).
    assert lq._user_daily_peek(uid)["total"] == -9999
    assert lumen_quotas._reserve_user_daily(uid, draw=2) is None
    assert lq._user_daily_peek(uid)["draw"] == -9999
    # A clean entry under the same limit: one slot is granted, two are not.
    bucket[str(uid)] = {"total": 0, "gemini": 0, "tts": 0, "draw": 0, "bonus": 0}
    assert lumen_quotas._reserve_user_daily(uid, total=2, tts=2) is None
    assert lumen_quotas._reserve_user_daily(uid, total=1, tts=1) is not None
