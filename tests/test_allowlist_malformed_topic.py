"""A malformed ``chat:topic`` allowlist entry is reported, not silently ignored.

``_TOPIC_ENTRY_RE`` accepts only a positive topic id. An entry such as
``-100123:0``, ``-100123:-5`` or ``-100123:5:`` therefore falls through to the
username path: it is stored as that literal string, matches no chat, and while
the allowlist is enabled the operator's intended chat is refused with nothing in
the log to explain it.
"""

from __future__ import annotations

import logging

import pytest


@pytest.mark.parametrize("raw", ["-100123:0", "-100123:-5", "-100123:5:"])
def test_a_malformed_topic_entry_is_reported(caplog, raw):
    from telegram_mcp import runtime

    with caplog.at_level(logging.ERROR, logger="telegram_mcp"):
        ids = runtime._parse_allowed_chat_ids(raw, allow_topics=True)

    assert ids == {raw}
    # The message is a constant literal and never carries the entry: every
    # persistent log line in this package is privacy-safe (test_error_logging).
    assert any("chat:topic" in record.getMessage() for record in caplog.records), caplog.text


def test_a_well_formed_entry_says_nothing(caplog):
    from telegram_mcp import runtime

    with caplog.at_level(logging.ERROR, logger="telegram_mcp"):
        ids = runtime._parse_allowed_chat_ids("-100123:5", allow_topics=True)

    assert ids == {-100123}
    assert caplog.records == []


def test_a_plain_chat_entry_says_nothing(caplog):
    from telegram_mcp import runtime

    with caplog.at_level(logging.ERROR, logger="telegram_mcp"):
        ids = runtime._parse_allowed_chat_ids("-100123,@mychat", allow_topics=True)

    assert ids == {-100123, "mychat"}
    assert caplog.records == []


def test_a_malformed_config_is_reported_once_until_the_config_changes(monkeypatch, caplog):
    from telegram_mcp import runtime

    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "-100456:0")
    for _ in range(3):
        assert runtime.is_chat_allowlist_enabled()
        assert not runtime.is_chat_allowed(-100456)

    entries = [record.message for record in caplog.records if "chat:topic" in record.message]
    assert len(entries) == 1
    assert "-100456:0" not in caplog.text

    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "-100456:5")
    assert runtime.is_chat_allowed(-100456)
    assert runtime.get_allowed_topics(-100456) == frozenset({5})
