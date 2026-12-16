"""Contract checks for the Get Drafts MCP operation."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.tl import functions, types

from telegram_mcp.tools import messages


@pytest.fixture
def drafts_client(monkeypatch):
    client = AsyncMock()
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "")
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "")
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "ensure_connected", AsyncMock())
    return client


@pytest.mark.asyncio
async def test_get_drafts_returns_complete_records_in_order(drafts_client):
    first = SimpleNamespace(
        message="Plan",
        date=datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc),
        no_webpage=True,
        reply_to=SimpleNamespace(reply_to_msg_id=73),
        entities=[types.MessageEntityBold(offset=0, length=4)],
    )
    second = SimpleNamespace(message="Plain")
    drafts_client.return_value = SimpleNamespace(
        updates=[
            SimpleNamespace(peer=types.PeerUser(42), draft=first),
            types.UpdateUserStatus(user_id=42, status=types.UserStatusEmpty()),
            SimpleNamespace(peer=types.PeerChannel(77), draft=second),
            SimpleNamespace(peer=types.PeerUser(99), draft=None),
        ]
    )

    content, response = await messages.mcp.call_tool("get_drafts", {"account": "test"})
    assert content[0].text == response["result"]
    result = json.loads(response["result"])

    assert result == {
        "drafts": [
            {
                "peer_id": 42,
                "message": "Plan",
                "date": "2026-01-02T03:04:00+00:00",
                "no_webpage": True,
                "reply_to_msg_id": 73,
                "message_html": "<strong>Plan</strong>",
            },
            {
                "peer_id": -1000000000077,
                "message": "Plain",
                "date": None,
                "no_webpage": False,
                "reply_to_msg_id": None,
            },
        ],
        "count": 2,
    }
    messages.ensure_connected.assert_awaited_once_with(drafts_client)
    drafts_client.assert_awaited_once()
    assert isinstance(drafts_client.await_args.args[0], functions.messages.GetAllDraftsRequest)


@pytest.mark.asyncio
async def test_get_drafts_without_updates_returns_no_drafts(drafts_client):
    drafts_client.return_value = SimpleNamespace()
    assert await messages.get_drafts(account="test") == "No drafts found."


@pytest.mark.asyncio
async def test_get_drafts_reports_a_record_formatting_error(drafts_client, monkeypatch):
    drafts_client.return_value = SimpleNamespace(
        updates=[SimpleNamespace(peer=types.PeerUser(42), draft=SimpleNamespace(message="Plan"))]
    )

    def fail_formatting(draft):
        raise ValueError("private details")

    monkeypatch.setattr(messages, "get_custom_emoji_metadata", fail_formatting)
    assert await messages.get_drafts(account="test") == "An error occurred (code: GEN-ERR-179)."
