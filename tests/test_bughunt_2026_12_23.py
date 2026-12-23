"""Regression tests for the bug hunt of 2026-12-23 (round 7)."""
from __future__ import annotations


def test_devtrace_scrubs_email_with_domain_literal():
    # RFC 5321 allows an address literal as the domain (user@[127.0.0.1]);
    # docs/SECURITY_MODEL.md promises that email addresses are folded into
    # placeholders, but the domain scan stopped at "[" and the local part
    # reached the trace in clear text.
    from lumen import devtrace

    assert devtrace._scrub_pii("mail user@[127.0.0.1] end") == "mail <email> end"
    assert devtrace._scrub_pii("mail user@[IPv6:2001:db8::1] end") == "mail <email> end"
