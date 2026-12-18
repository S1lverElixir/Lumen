"""Regression tests for the bug hunt of 2026-12-18 (round 6)."""
from __future__ import annotations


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
