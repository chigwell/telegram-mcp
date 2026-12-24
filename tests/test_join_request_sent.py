"""A filed join request is a success, although Telegram reports it as an error."""

import pytest
from telethon import functions, types
from telethon.errors.rpcerrorlist import InviteRequestSentError

from telegram_mcp.tools import chats, groups

CHANNEL = types.Channel(id=42, title="Book Club", photo=None, date=None)


class ApprovalClient:
    """Answers the way Telegram does for a chat whose admins approve new members."""

    async def __call__(self, request):
        if isinstance(request, functions.messages.CheckChatInviteRequest):
            return types.ChatInvite(
                title="Book Club",
                photo=types.PhotoEmpty(id=0),
                participants_count=3,
                color=0,
                request_needed=True,
            )
        raise InviteRequestSentError(request=request)


@pytest.fixture(autouse=True)
def approval_client(monkeypatch):
    async def connected(client):
        return None

    async def resolve(chat_id, client):
        return CHANNEL

    for module in (chats, groups):
        monkeypatch.setattr(module, "get_client", lambda account=None: ApprovalClient())
    monkeypatch.setattr(groups, "ensure_connected", connected)
    monkeypatch.setattr(chats, "resolve_entity", resolve)


@pytest.mark.asyncio
async def test_join_chat_by_link_reports_the_sent_request():
    assert await groups.join_chat_by_link("https://t.me/+example") == (
        "Join request sent. You will join this chat once an admin approves it."
    )


@pytest.mark.asyncio
async def test_import_chat_invite_reports_the_sent_request():
    assert await groups.import_chat_invite("example") == (
        "Join request sent. You will join this chat once an admin approves it."
    )


@pytest.mark.asyncio
async def test_subscribe_public_channel_reports_the_sent_request():
    assert await chats.subscribe_public_channel("bookclub") == (
        "Join request sent to Book Club. You will join once an admin approves it."
    )
