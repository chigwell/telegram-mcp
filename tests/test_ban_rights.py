"""Ban and unban requests retain their explicit restriction values."""

from datetime import datetime, timezone

import pytest
from telethon import functions, types

from telegram_mcp.tools import groups


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, banned, response",
    [
        (groups.ban_user, True, "User 101 banned from chat Test (ID: -100777)."),
        (groups.unban_user, False, "User 101 unbanned from chat Test (ID: -100777)."),
    ],
)
async def test_ban_requests_preserve_restrictions(monkeypatch, tool, banned, response):
    channel = types.Channel(
        id=777, title="Test", photo=types.ChatPhotoEmpty(), date=datetime.now(timezone.utc)
    )
    user = types.User(id=101, access_hash=2)
    requests = []

    async def client(request):
        requests.append(request)

    async def resolve(identifier, cl=None):
        return channel if identifier == -100777 else user

    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.setattr(groups, "get_client", lambda account=None: client)
    monkeypatch.setattr(groups, "resolve_entity", resolve)

    assert await tool(chat_id=-100777, user_id=101) == response
    (request,) = requests
    assert isinstance(request, functions.channels.EditBannedRequest)
    expected = types.ChatBannedRights(
        until_date=None,
        view_messages=banned,
        send_messages=banned,
        send_media=banned,
        send_stickers=banned,
        send_gifs=banned,
        send_games=banned,
        send_inline=banned,
        embed_links=banned,
        send_polls=banned,
        change_info=banned,
        invite_users=banned,
        pin_messages=banned,
    )
    assert request.banned_rights.to_dict() == expected.to_dict()
