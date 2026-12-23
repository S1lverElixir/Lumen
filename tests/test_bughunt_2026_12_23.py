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


def test_index_document_never_lists_a_recreated_chat_as_legacy_pending(monkeypatch):
    # _parse_index_document treats "legacy_pending is a subset of ids" as an
    # authority boundary and rejects the whole index otherwise; the next start
    # then fails to load every chat. The writer excluded a recreated chat from
    # ids but kept it in legacy_pending.
    import json

    from lumen import chat_state

    monkeypatch.setattr(chat_state, "chat_state", {6: {}})
    monkeypatch.setattr(chat_state, "_legacy_migration_pending_ids", {5})
    monkeypatch.setattr(chat_state, "_recreated_chat_ids", {5})
    monkeypatch.setattr(chat_state, "_index_extra_ids", set())
    monkeypatch.setattr(chat_state, "_pending_chat_deletions", set())
    monkeypatch.setattr(chat_state, "_deleting_chat_ids", set())
    monkeypatch.setattr(chat_state, "_deletion_index_pending_ids", set())

    parsed = chat_state._parse_index_document(json.dumps(chat_state._index_document()))
    assert parsed == ([6], set())
