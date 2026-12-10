"""MCP contract for moving a chat into and out of the archive."""

from unittest.mock import AsyncMock, Mock

import pytest
from telethon.errors import PeerIdInvalidError
from telethon.tl import functions, types

from telegram_mcp.tools import chats


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "folder_id", "success"),
    [
        ("archive_chat", 1, "Chat 42 archived."),
        ("unarchive_chat", 0, "Chat 42 unarchived."),
    ],
)
@pytest.mark.parametrize("request_fails", [False, True])
async def test_archive_request(monkeypatch, tool, folder_id, success, request_fails):
    failure = PeerIdInvalidError(request=None) if request_fails else None
    client = AsyncMock(side_effect=failure)
    get_client = Mock(return_value=client)
    peer = types.InputPeerChat(chat_id=42)
    resolve = AsyncMock(return_value=peer)
    report_error = Mock(wraps=chats.log_and_format_error)
    monkeypatch.setattr(chats, "get_client", get_client)
    monkeypatch.setattr(chats, "resolve_entity", resolve)
    monkeypatch.setattr(chats, "log_and_format_error", report_error)

    content, structured = await chats.mcp.call_tool(tool, {"chat_id": "42", "account": "work"})

    get_client.assert_called_once_with("work")
    resolve.assert_awaited_once_with(42, client)
    client.assert_awaited_once()
    request = client.await_args.args[0]
    assert isinstance(request, functions.folders.EditPeerFoldersRequest)
    assert request.folder_peers == [types.InputFolderPeer(peer=peer, folder_id=folder_id)]
    assert content[0].text == structured["result"]
    if request_fails:
        report_error.assert_called_once_with(tool, failure, chat_id=42)
        assert "Telegram returned PEER_ID_INVALID (PeerIdInvalidError)." in structured["result"]
    else:
        report_error.assert_not_called()
        assert structured["result"] == success


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["archive_chat", "unarchive_chat"])
async def test_archive_rejects_out_of_range_chat_before_request(monkeypatch, tool):
    get_client = Mock()
    monkeypatch.setattr(chats, "get_client", get_client)

    _, structured = await chats.mcp.call_tool(tool, {"chat_id": str(2**63), "account": "work"})

    assert "ID is out of the valid integer range." in structured["result"]
    get_client.assert_not_called()
