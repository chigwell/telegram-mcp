"""Behavior of leave_chat for basic groups and private chats."""

from unittest.mock import AsyncMock, Mock, call

import pytest
from telethon import functions, types

from telegram_mcp.tools import groups


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "retry", "failure"])
async def test_leave_basic_group_request_order_and_response(monkeypatch, outcome):
    group = types.Chat(
        id=42,
        title="Basic Group",
        photo=types.ChatPhotoEmpty(),
        participants_count=2,
        date=None,
        version=1,
    )
    input_peer = types.InputPeerUser(user_id=101, access_hash=1)
    user = types.User(id=101)
    first_request = functions.messages.DeleteChatUserRequest(chat_id=group.id, user_id=input_peer)
    retry_request = functions.messages.DeleteChatUserRequest(chat_id=group.id, user_id=user.id)
    final_error = RuntimeError("invalid chat from Telegram")
    client = AsyncMock()
    client.get_me.side_effect = [input_peer, user]
    if outcome != "success":
        client.side_effect = [
            RuntimeError("first attempt failed"),
            final_error if outcome == "failure" else None,
        ]
    format_error = Mock(return_value="Formatted leave error")
    monkeypatch.setattr(groups, "get_client", lambda account=None: client)
    monkeypatch.setattr(groups, "resolve_entity", AsyncMock(return_value=group))
    monkeypatch.setattr(groups, "log_and_format_error", format_error)

    _, response = await groups.mcp.call_tool("leave_chat", {"chat_id": -42, "account": "default"})

    expected = [call.get_me(input_peer=True), call(first_request)]
    if outcome != "success":
        expected += [call.get_me(), call(retry_request)]
    assert client.mock_calls == expected
    if outcome == "failure":
        format_error.assert_called_once_with("leave_chat", final_error, chat_id=-42)
        assert response["result"] == "Formatted leave error"
    else:
        format_error.assert_not_called()
        assert response["result"] == "Left basic group Basic Group (ID: -42)."


@pytest.mark.asyncio
async def test_leave_chat_explains_that_a_private_chat_cannot_be_left(monkeypatch):
    friend = types.User(id=101, first_name="Ivan", access_hash=1)

    async def resolve(chat_id, cl=None):
        return friend

    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.setattr(groups, "get_client", lambda account=None: object())
    monkeypatch.setattr(groups, "resolve_entity", resolve)

    result = await groups.leave_chat(chat_id=101)

    assert result == "Error: chat_id must be a group or channel, not a user."
