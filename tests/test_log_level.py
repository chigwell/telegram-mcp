import logging

from telegram_mcp.runtime import console_log_level


def test_default_is_error(monkeypatch):
    monkeypatch.delenv("TELEGRAM_MCP_LOG_LEVEL", raising=False)
    assert console_log_level() == logging.ERROR


def test_named_levels(monkeypatch):
    monkeypatch.setenv("TELEGRAM_MCP_LOG_LEVEL", " info ")
    assert console_log_level() == logging.INFO
    assert console_log_level("warning") == logging.WARNING


def test_unknown_level_falls_back_to_error():
    assert console_log_level("verbose") == logging.ERROR
    assert console_log_level("") == logging.ERROR
