"""get_full_chat returns linked_chat_id as a marked -100... channel ID."""

import json
from types import SimpleNamespace

import pytest
from telethon import functions, types, utils

from telegram_mcp.tools import chats

CHANNEL = types.Channel(
    id=1111111111, title="News", photo=None, date=None, access_hash=1, broadcast=True
)
DISCUSSION = types.Channel(
    id=2012345678, title="News Chat", photo=None, date=None, access_hash=2, megagroup=True
)
BASIC_GROUP = types.Chat(
    id=555, title="Friends", photo=None, participants_count=3, date=None, version=1
)


@pytest.fixture
def fake_client(monkeypatch):
    by_peer = {
        (CHANNEL.id, types.PeerChannel): CHANNEL,
        (DISCUSSION.id, types.PeerChannel): DISCUSSION,
        (BASIC_GROUP.id, types.PeerChat): BASIC_GROUP,
    }
    linked = {CHANNEL.id: DISCUSSION.id, DISCUSSION.id: CHANNEL.id}

    class FakeClient:
        async def __call__(self, request):
            if isinstance(request, functions.channels.GetFullChannelRequest):
                cid = request.channel.id
                chat = CHANNEL if cid == CHANNEL.id else DISCUSSION
                full = SimpleNamespace(about="", participants_count=10, linked_chat_id=linked[cid])
                return SimpleNamespace(full_chat=full, chats=[chat])
            full = SimpleNamespace(about="", participants=SimpleNamespace(participants=[1, 2, 3]))
            return SimpleNamespace(full_chat=full, chats=[BASIC_GROUP])

    async def resolve(chat_id, cl):
        return by_peer[utils.resolve_id(int(chat_id))]

    async def connected(cl):
        return None

    fake = FakeClient()
    monkeypatch.setattr(chats, "get_client", lambda account=None: fake)
    monkeypatch.setattr(chats, "resolve_entity", resolve)
    monkeypatch.setattr(chats, "ensure_connected", connected)
    return linked


@pytest.mark.asyncio
async def test_linked_chat_id_is_marked_and_reusable(fake_client):
    channel = json.loads(await chats.get_full_chat(chat_id=-1001111111111))
    assert (channel["id"], channel["linked_chat_id"]) == (-1001111111111, -1002012345678)

    discussion = json.loads(await chats.get_full_chat(chat_id=channel["linked_chat_id"]))
    assert (discussion["id"], discussion["linked_chat_id"]) == (-1002012345678, -1001111111111)


@pytest.mark.asyncio
async def test_unlinked_channel_and_basic_group_return_none(fake_client):
    assert json.loads(await chats.get_full_chat(chat_id=-555))["linked_chat_id"] is None
    fake_client[CHANNEL.id] = None
    assert json.loads(await chats.get_full_chat(chat_id=-1001111111111))["linked_chat_id"] is None
