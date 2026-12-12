"""Spam reporting must respect Telegram peer settings and report the outcome."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.tl import functions

from telegram_mcp.tools import messages


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allowed", "accepted", "expected", "calls"),
    [
        (True, True, "reported as spam", 2),
        (False, True, "does not allow", 1),
        (True, False, "did not confirm", 2),
    ],
)
async def test_report_spam_checks_peer_settings(
    monkeypatch, tmp_path, allowed, accepted, expected, calls
):
    audit_log = tmp_path / "audit.jsonl"
    monkeypatch.setenv("TELEGRAM_AUDIT_LOG", str(audit_log))
    peer = object()
    client = AsyncMock(
        side_effect=[
            SimpleNamespace(settings=SimpleNamespace(report_spam=allowed)),
            accepted,
        ]
    )
    monkeypatch.setattr(messages, "get_client", lambda account: client)
    monkeypatch.setattr(messages, "ensure_connected", AsyncMock())
    monkeypatch.setattr(messages, "resolve_input_entity", AsyncMock(return_value=peer))

    result = await messages.report_spam(chat_id=123, account="default")

    assert expected in result
    assert client.await_count == calls
    settings_request = client.await_args_list[0].args[0]
    assert isinstance(settings_request, functions.messages.GetPeerSettingsRequest)
    assert settings_request.peer is peer
    if allowed:
        report_request = client.await_args_list[1].args[0]
        assert isinstance(report_request, functions.messages.ReportSpamRequest)
        assert report_request.peer is peer
    (event,) = map(json.loads, audit_log.read_text().splitlines())
    assert event["tool"] == "report_spam"
    assert event["chat_id"] == 123
    assert event["account"] == "default"
    assert event["outcome"] == (
        "reported"
        if allowed and accepted
        else "unconfirmed" if allowed else "refused: peer settings"
    )


def test_report_spam_is_registered_as_destructive():
    tool = next(t for t in messages.mcp._tool_manager.list_tools() if t.name == "report_spam")
    assert tool.annotations.destructiveHint is True
    assert tool.annotations.readOnlyHint is not True
    assert tool.annotations.idempotentHint is False
