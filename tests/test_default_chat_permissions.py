"""set_default_chat_permissions keeps the restrictions it has no parameter for."""

import pytest
from telethon import functions, types

from telegram_mcp.tools import groups


async def _set_permissions(monkeypatch, chat, **permissions):
    requests = []

    class FakeClient:
        async def __call__(self, request):
            requests.append(request)

    async def resolve(chat_id, cl):
        return chat

    async def connected(cl):
        return None

    monkeypatch.setattr(groups, "get_client", lambda account=None: FakeClient())
    monkeypatch.setattr(groups, "resolve_entity", resolve)
    monkeypatch.setattr(groups, "ensure_connected", connected)

    result = await groups.set_default_chat_permissions(42, **permissions)

    assert result == "Default permissions for chat 42 updated."
    (request,) = requests
    assert isinstance(request, functions.messages.EditChatDefaultBannedRightsRequest)
    return {name for name, banned in request.banned_rights.to_dict().items() if banned is True}


def _forum(**restrictions):
    return types.Channel(
        id=42,
        title="Forum",
        photo=types.ChatPhotoEmpty(),
        date=None,
        megagroup=True,
        forum=True,
        default_banned_rights=types.ChatBannedRights(until_date=None, **restrictions),
    )


@pytest.mark.asyncio
async def test_keeps_topics_and_reactions_restricted(monkeypatch):
    forum = _forum(manage_topics=True, send_reactions=True, edit_rank=True)

    banned = await _set_permissions(monkeypatch, forum, send_polls=False)

    assert banned == {
        "send_polls",
        "change_info",
        "pin_messages",
        "manage_topics",
        "send_reactions",
        "edit_rank",
    }


@pytest.mark.asyncio
async def test_parameters_still_decide_about_their_own_permissions(monkeypatch):
    forum = _forum(send_polls=True, invite_users=True, pin_messages=True)

    banned = await _set_permissions(monkeypatch, forum, pin_messages=True, send_media=False)

    assert banned == {"send_media", "change_info"}


@pytest.mark.asyncio
async def test_chat_without_default_restrictions(monkeypatch):
    group = types.Chat(
        id=42,
        title="Group",
        photo=types.ChatPhotoEmpty(),
        participants_count=2,
        date=None,
        version=1,
    )

    assert await _set_permissions(monkeypatch, group) == {"change_info", "pin_messages"}
