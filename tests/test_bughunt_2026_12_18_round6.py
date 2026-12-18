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
