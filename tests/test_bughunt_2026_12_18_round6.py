"""Regression tests for the bug hunt of 2026-12-18 (round 6)."""
from __future__ import annotations

import pytest


def test_devtrace_scrubs_single_label_idn_email():
    # A domain without a dot is an IDN TLD in its single-label form: "user@xn--p1ai"
    # (A-label) or a U-label. The dot search in _fold_emails never found a separator,
    # so the whole address (local part included) reached the trace in clear text.
    from lumen import devtrace

    assert devtrace._scrub_pii("user@xn--p1ai") == "<email>"
    assert devtrace._scrub_pii("user@\u0440\u0444") == "<email>"
    assert devtrace._scrub_pii("a@xn--p1ai") == "<email>"
    assert devtrace._scrub_pii("mail user@xn--p1ai.") == "mail <email>."
    assert devtrace._scrub_pii("user@example.com") == "<email>"
    assert devtrace._scrub_pii("user@xn--80asehdb.xn--p1ai") == "<email>"


def test_extract_text_keeps_prose_around_a_bare_angle_bracket():
    # A bare "<" in prose is not markup: the span between "<" and ">" used to be
    # deleted, so the page text lost whole phrases and the model read wrong numbers
    # ("price < 100 and free > 50" became "price 50").
    from lumen import read_page as rp

    assert rp.extract_text("if x < 10 and y > 2 then done", 500) == "if x < 10 and y > 2 then done"
    assert rp.extract_text("price < 100 and free > 50", 500) == "price < 100 and free > 50"
    # Real markup is still removed.
    assert rp.extract_text("<p>ok</p>", 500) == "ok"
    assert rp.extract_text("<div>a</div><div>b</div>", 500) == "a\n\nb"


def test_tiktok_ssrf_guard_rejects_multicast_and_special_addresses():
    # is_global alone accepts 224.0.0.0/4 and ff00::/8, so a TikWM answer with a
    # multicast "play" URL passed the guard while the search classifier and the
    # relay reject the same ranges.
    from lumen import tiktok as tt

    assert tt._host_resolves_to_public("239.255.255.250") is False
    assert tt._host_resolves_to_public("224.0.0.1") is False
    assert tt._host_resolves_to_public("ff02::1") is False
    assert tt._host_resolves_to_public("0.0.0.0") is False
    assert tt._host_resolves_to_public("240.0.0.1") is False
    assert tt._host_resolves_to_public("8.8.8.8") is True
    assert tt._host_resolves_to_public("93.184.216.34") is True
    assert tt._resolve_result_is_public({"host": "239.255.255.250"}) is False
    assert tt._resolve_result_is_public({"host": "93.184.216.34"}) is True


def test_headless_scenario_without_assertions_is_not_a_pass(tmp_path):
    # A scenario that lost its "assertions" key was reported as PASS, because
    # all([]) is True: the regression gate stayed green while nothing was checked.
    import json
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from eval.headless import runner

    scenario = tmp_path / "no assertions.json"
    scenario.write_text(json.dumps({"steps": []}), encoding="utf-8")
    assert runner.run_scenario(scenario, tmp_path / "out") is False
    error = (tmp_path / "out" / "scenario" / "error.txt").read_text(encoding="utf-8")
    assert "no assertions" in error


def test_persona_eval_max_counts_only_judged_questions(monkeypatch, tmp_path):
    # A judge refusal is not zero points: the denominator must not count the
    # question without a score, otherwise the model is reported as 46/50 instead
    # of 46/48 and the comparison table ranks the wrong model.
    import argparse
    import json
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    sys.path.insert(0, str(repo_root / "eval"))
    import persona_models

    data = {"scale": {"2": "ok", "1": "partly", "0": "fail"},
            "questions": [
                {"id": 1, "lang": "ru", "turns": ["привет"], "expect": "ответ"},
                {"id": 2, "lang": "ru", "turns": ["привет"], "expect": "ответ"},
            ]}
    monkeypatch.setattr(persona_models, "load_env", lambda: None)
    monkeypatch.setattr(persona_models, "load_questions", lambda path=None: data)
    monkeypatch.setattr(persona_models, "check_quota_budget", lambda *args: None)
    monkeypatch.setattr(persona_models, "print_report", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        persona_models, "collect_answers",
        lambda target, questions: {
            "1": {"turns": ["привет"], "answer": "Привет!", "script_ok": True},
            "2": {"turns": ["привет"], "answer": "Привет!", "script_ok": True},
        },
    )

    def judge(target, question, answers, checks, data):
        if str(question["id"]) == "2":
            return {"error": "judge failed", "score": None}
        return {"score": 2, "reason": "ok"}

    monkeypatch.setattr(persona_models, "run_judge", judge)
    args = argparse.Namespace(
        questions=None, only=None, models="gemini:gemini-2.5-flash",
        judge="gemini:gemini-2.5-flash", out=str(tmp_path), dry_run=False,
    )
    assert persona_models.cmd_run(args) == 1
    scores = json.loads((tmp_path / "scores.json").read_text(encoding="utf-8"))
    entry = scores["gemini:gemini-2.5-flash"]
    assert entry["total"] == 2
    assert entry["judged"] == 1
    assert entry["errors"] == 1
    assert entry["max"] == 2


def test_harness_report_counts_a_crashed_task_in_the_denominator(monkeypatch, tmp_path):
    # A worker that crashes writes no result file: the report used to count only the
    # tasks that survived, so a partial batch looked like a clean run
    # (eval/HARNESS_EVAL.md: a partial batch is never reported as a clean run).
    import argparse
    import json
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    sys.path.insert(0, str(repo_root / "eval"))
    import harness_eval

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    for task_id, solved in (("task-a", True), ("task-b", True)):
        (out_dir / f"{task_id}.base.json").write_text(
            json.dumps({"task": task_id, "variant": "base", "solved": solved}),
            encoding="utf-8",
        )
    (out_dir / "attempted.base.json").write_text(
        json.dumps({"variant": "base", "tasks": ["task-a", "task-b", "task-crashed"]}),
        encoding="utf-8",
    )

    assert harness_eval.cmd_report(argparse.Namespace(out=str(out_dir))) == 0
    report = (out_dir / "report.md").read_text(encoding="utf-8")
    assert "base: 2/3" in report
    assert "ошибка" in report


def test_headless_wait_idle_step_ceiling_is_not_shorter_than_the_final_wait():
    # The step used a hardcoded 30 s ceiling while the final wait used the message
    # budget of the bot: a scenario with a bigger MESSAGE_TOTAL_BUDGET_SEC failed
    # while the bot was still inside its own budget.
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from eval.headless import runner

    env = {"MESSAGE_TOTAL_BUDGET_SEC": "90"}
    idle_timeout = runner._idle_timeout(env)
    assert idle_timeout > 30.0
    assert runner._step_wait_idle_timeout({}, 5.0, idle_timeout) == idle_timeout
    assert runner._step_wait_idle_timeout({"timeout_sec": 12}, 5.0, idle_timeout) == 12.0


def test_evidence_trace_lists_every_executed_query():
    # The trace was cut at the step cap (3): one step can issue several parallel tool
    # calls, and a query that was really executed has to be listed, otherwise the
    # model treats its own evidence as unsourced.
    from lumen import agent as lumen_agent

    queries = ["q1", "q2", "q3", "q4", "q5"]
    trace = lumen_agent.evidence_trace(queries)
    for query in queries:
        assert query in trace


def test_tiktok_budget_wait_gives_up_on_stop(monkeypatch):
    # The slideshow budget wait had no timeout: after /stop the handler held the
    # chat lock until the other slides released their reservations.
    import asyncio
    from lumen import tiktok_flow

    monkeypatch.setattr(tiktok_flow, "_tiktok_abort", lambda chat_id: "stop")

    async def scenario():
        condition = asyncio.Condition()
        async with condition:
            return await tiktok_flow._wait_for_budget_slot(condition, 123456789)

    assert asyncio.run(scenario()) is False


def test_tiktok_budget_wait_returns_when_the_budget_frees_up(monkeypatch):
    import asyncio
    from lumen import tiktok_flow

    monkeypatch.setattr(tiktok_flow, "_tiktok_abort", lambda chat_id: None)

    async def scenario():
        condition = asyncio.Condition()

        async def notifier():
            await asyncio.sleep(0.05)
            async with condition:
                condition.notify_all()

        async with condition:
            task = asyncio.create_task(notifier())
            try:
                return await tiktok_flow._wait_for_budget_slot(condition, 123456789)
            finally:
                await task

    assert asyncio.run(scenario()) is True


def test_crypto_layer_ignores_the_broadcast_phrase():
    # The case-form match (added 18.12.2026) made "кто сегодня в эфире?" a crypto
    # question: the CoinGecko layer fetched an Ethereum price and injected it into
    # the prompt of a question about television.
    from lumen import search as lumen_search

    assert lumen_search._crypto_ids("\u043a\u0442\u043e \u0441\u0435\u0433\u043e\u0434\u043d\u044f \u0432 \u044d\u0444\u0438\u0440\u0435?") == []
    assert lumen_search._CRYPTO_RE.search("\u043a\u0442\u043e \u0441\u0435\u0433\u043e\u0434\u043d\u044f \u0432 \u044d\u0444\u0438\u0440\u0435?") is None
    # The currency itself is still recognized.
    assert lumen_search._crypto_ids("\u0446\u0435\u043d\u0430 \u044d\u0444\u0438\u0440\u0430") == ["ethereum"]
    assert lumen_search._crypto_ids("\u0441\u043a\u043e\u043b\u044c\u043a\u043e \u0441\u0442\u043e\u0438\u0442 \u044d\u0444\u0438\u0440\u0438\u0443\u043c") == ["ethereum"]
    assert lumen_search._crypto_ids("\u0446\u0435\u043d\u0430 \u0431\u0438\u0442\u043a\u043e\u0438\u043d\u0430") == ["bitcoin"]
    assert lumen_search._crypto_ids("\u0446\u0435\u043d\u0430 \u0442\u043e\u043d\u043a\u043e\u0438\u043d\u0430") == ["the-open-network"]


def test_image_daily_budget_429_is_recognised_beyond_the_detail_cap():
    # The 429 branch looked for the daily-budget words in the 400-character cut,
    # while the moderation branch in the same function uses the full text: a long
    # provider body hid the keyword and the exhausted daily budget was treated as a
    # one-minute rate limit.
    from lumen import images as lumen_images

    body = {"errors": [{"message": "x" * 500 + " daily allocation exceeded"}]}
    try:
        lumen_images._cloudflare_image_result(429, None, body)
    except lumen_images.ImageBudgetExhaustedError:
        pass
    else:
        raise AssertionError("the daily budget 429 was not recognised")


def test_resumed_status_ticker_survives_the_age_of_the_bubble(monkeypatch):
    # resume() starts a new ticker, but the lifetime guard was measured from the
    # creation of the bubble: the resumed ticker died at once and the status stayed
    # frozen - exactly what resume() is documented to prevent.
    import asyncio
    import time

    from lumen import status as lumen_status

    monkeypatch.setattr(lumen_status, "take_edit_slot", lambda chat_id, force=False: False)

    async def scenario():
        status = lumen_status.StatusMessage(message=object(), lang="en")
        status._created = time.monotonic() - 1000.0
        status.resume()
        # The real dots delay (0.5 s) plus the first tick: the guard must not
        # stop the ticker that was just started.
        await asyncio.sleep(0.7)
        assert status._task is not None
        assert not status._task.done()
        status._stopped = True
        await status._task

    asyncio.run(scenario())


def test_telegram_api_call_keeps_the_flood_wait_length(monkeypatch):
    # A 429 without retry_after in the log does not say how long the pause is; the
    # number travels structurally, like the status and the error code.
    import asyncio

    from lumen import transport_calls as lumen_transport_calls

    body = {"ok": False, "error_code": 429, "parameters": {"retry_after": 7},
            "description": "Too Many Requests: retry after 7"}

    class _Resp:
        status = 429

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self, content_type=None):
            return body

    class _Sess:
        def post(self, *args, **kwargs):
            return _Resp()

    async def fake_session():
        return _Sess()

    monkeypatch.setattr(lumen_transport_calls, "_get_telegram_session", fake_session)
    breaker = lumen_transport_calls._tg_proxy_breaker
    saved = (breaker.consecutive_failures, breaker.down_until, breaker.down_logged_at)
    try:
        with pytest.raises(RuntimeError) as exc_info:
            asyncio.run(lumen_transport_calls.telegram_api_call("sendMessage", {"chat_id": 1}))
    finally:
        (breaker.consecutive_failures, breaker.down_until, breaker.down_logged_at) = saved
    assert getattr(exc_info.value, "retry_after", None) == 7
    assert "Too Many Requests" not in str(exc_info.value)
