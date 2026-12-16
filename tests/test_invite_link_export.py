"""Both invite-link tools prefer the same two Telegram export methods."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from telethon import functions, types

from telegram_mcp.tools import groups


@pytest.fixture
def invite_export(monkeypatch):
    chat = types.Channel(id=42, title="Channel", photo=None, date=None)
    client = AsyncMock()
    client.export_chat_invite_link = AsyncMock()
    resolve = AsyncMock(return_value=chat)
    error_response = Mock(return_value="Formatted error")
    monkeypatch.setattr(groups, "get_client", lambda account=None: client)
    monkeypatch.setattr(groups, "resolve_entity", resolve)
    monkeypatch.setattr(groups, "log_and_format_error", error_response)
    return chat, client, resolve, error_response


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [groups.get_invite_link, groups.export_chat_invite])
async def test_primary_invite_link(invite_export, tool):
    chat, client, resolve, _ = invite_export
    client.return_value = SimpleNamespace(link="https://t.me/+primary")

    assert await tool(42) == "https://t.me/+primary"

    resolve.assert_awaited_once_with(42, client)
    client.assert_awaited_once()
    request = client.await_args.args[0]
    assert isinstance(request, functions.messages.ExportChatInviteRequest)
    assert request.peer is chat
    client.export_chat_invite_link.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [groups.get_invite_link, groups.export_chat_invite])
@pytest.mark.parametrize(
    ("primary_response", "warning"),
    [
        (SimpleNamespace(), "ExportChatInviteRequest not available, using alternative method"),
        (
            RuntimeError("primary failed"),
            "ExportChatInviteRequest failed; trying alternative method",
        ),
    ],
)
async def test_alternate_invite_link(invite_export, tool, primary_response, warning, monkeypatch):
    chat, client, _, _ = invite_export
    client.side_effect = [primary_response]
    client.export_chat_invite_link.return_value = ""
    log_warning = Mock()
    monkeypatch.setattr(groups.logger, "warning", log_warning)

    assert await tool(42) == ""

    request = client.await_args.args[0]
    assert isinstance(request, functions.messages.ExportChatInviteRequest)
    assert client.mock_calls == [
        call(request),
        call.export_chat_invite_link(chat),
    ]
    log_warning.assert_called_once_with(warning)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("full_chat", "expected"),
    [
        (SimpleNamespace(invite_link="https://t.me/+stored"), "https://t.me/+stored"),
        (SimpleNamespace(invite_link=None), "No invite link available."),
        (RuntimeError("chat lookup failed"), "Could not retrieve invite link for this chat."),
    ],
)
async def test_get_invite_link_final_chat_lookup(invite_export, full_chat, expected):
    chat, client, _, error_response = invite_export
    client.export_chat_invite_link.side_effect = RuntimeError("alternate failed")
    response = (
        full_chat if isinstance(full_chat, Exception) else SimpleNamespace(full_chat=full_chat)
    )
    client.side_effect = [RuntimeError("primary failed"), response]

    assert await groups.get_invite_link(42) == expected

    primary, alternate, final = client.mock_calls
    assert isinstance(primary.args[0], functions.messages.ExportChatInviteRequest)
    assert alternate == call.export_chat_invite_link(chat)
    assert isinstance(final.args[0], functions.messages.GetFullChatRequest)
    assert final.args[0].chat_id == chat.id
    error_response.assert_not_called()


@pytest.mark.asyncio
async def test_export_chat_invite_reports_alternate_failure(invite_export):
    chat, client, _, error_response = invite_export
    error = RuntimeError("alternate failed")
    client.side_effect = RuntimeError("primary failed")
    client.export_chat_invite_link.side_effect = error

    assert await groups.export_chat_invite(42) == "Formatted error"

    client.assert_awaited_once()
    client.export_chat_invite_link.assert_awaited_once_with(chat)
    error_response.assert_called_once_with("export_chat_invite", error, chat_id=42)
