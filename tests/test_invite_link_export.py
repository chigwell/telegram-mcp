"""Both invite-link tools export a link and report why Telegram refuses it."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient, errors, functions, types

from telegram_mcp.tools import groups

TOOLS = pytest.mark.parametrize("tool", [groups.get_invite_link, groups.export_chat_invite])


def _channel(**kwargs):
    return types.Channel(id=42, title="Channel", photo=None, date=None, **kwargs)


def _full_chat(link):
    invite = types.ChatInviteExported(link=link, admin_id=1, date=None) if link else None
    return SimpleNamespace(full_chat=SimpleNamespace(exported_invite=invite))


@pytest.fixture
def connect(monkeypatch):
    def connect(chat, *responses):
        # The spec allows only what Telethon's client really has.
        client = AsyncMock(spec=TelegramClient, side_effect=responses)
        monkeypatch.setattr(groups, "get_client", lambda account=None: client)
        monkeypatch.setattr(groups, "resolve_entity", AsyncMock(return_value=chat))
        return client

    return connect


def _requests(client):
    return [type(call.args[0]) for call in client.await_args_list]


@pytest.mark.asyncio
@TOOLS
async def test_exports_a_link(connect, tool):
    chat = _channel()
    client = connect(chat, SimpleNamespace(link="https://t.me/+primary"))

    assert await tool(42) == "https://t.me/+primary"

    client.assert_awaited_once()
    request = client.await_args.args[0]
    assert isinstance(request, functions.messages.ExportChatInviteRequest)
    assert request.peer is chat


@pytest.mark.asyncio
@TOOLS
async def test_reports_missing_admin_rights(connect, tool):
    connect(_channel(), errors.ChatAdminRequiredError(None), _full_chat(None))

    assert "Telegram returned CHAT_ADMIN_REQUIRED" in await tool(42)


@pytest.mark.asyncio
@TOOLS
async def test_reports_a_flood_wait_without_another_request(connect, tool):
    client = connect(_channel(username="public"), errors.FloodWaitError(None, capture=77))

    assert "77" in await tool(42)
    client.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_invite_link_reports_a_flood_wait_of_the_lookup(connect):
    client = connect(
        _channel(), errors.ChatAdminRequiredError(None), errors.FloodWaitError(None, capture=77)
    )

    result = await groups.get_invite_link(42)

    assert "requires waiting 77 seconds" in result
    assert "CHAT_ADMIN_REQUIRED" not in result
    assert client.await_count == 2


@pytest.mark.asyncio
async def test_get_invite_link_returns_the_public_link(connect):
    client = connect(_channel(username="public"), errors.ChatAdminRequiredError(None))

    assert await groups.get_invite_link(42) == "https://t.me/public"
    client.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chat", "lookup"),
    [
        (_channel(), functions.channels.GetFullChannelRequest),
        (
            types.Chat(
                id=42, title="Group", photo=None, participants_count=2, date=None, version=1
            ),
            functions.messages.GetFullChatRequest,
        ),
    ],
)
async def test_get_invite_link_returns_the_link_in_the_full_info(connect, chat, lookup):
    client = connect(chat, RuntimeError("export failed"), _full_chat("https://t.me/+stored"))

    assert await groups.get_invite_link(42) == "https://t.me/+stored"
    assert _requests(client) == [functions.messages.ExportChatInviteRequest, lookup]


@pytest.mark.asyncio
async def test_get_invite_link_keeps_the_export_error_when_the_lookup_fails(connect):
    connect(_channel(), errors.ChatAdminRequiredError(None), RuntimeError("lookup failed"))

    assert "Telegram returned CHAT_ADMIN_REQUIRED" in await groups.get_invite_link(42)
