"""A bulk delete over 100 IDs must reach Telegram in batches.

messages.deleteMessages and channels.deleteMessages accept at most 100 IDs per
request; a longer list comes back as an error and nothing is deleted. The tool
sent the whole list in one request, so `delete_messages_bulk` failed for any
caller that passed more.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon import functions, types
from telethon.tl.types import Channel, ChatPhotoEmpty

from telegram_mcp.tools import messages

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)


class _ChannelClient:
    def __init__(self):
        self.requests = []

    async def get_messages(self, *args, **kwargs):
        raise AssertionError("channel deletes are already scoped by Telegram")

    async def __call__(self, request):
        self.requests.append(request)
        return SimpleNamespace(pts_count=len(request.id))


@pytest.fixture
def channel_client(monkeypatch):
    channel = Channel(
        id=1555000000, title="Team", photo=ChatPhotoEmpty(), date=NOW, megagroup=True
    )

    async def fake_resolve(chat_id, cl=None):
        return channel

    async def connected(cl=None):
        return None

    client = _ChannelClient()
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", fake_resolve)
    monkeypatch.setattr(messages, "ensure_connected", connected)
    return client


@pytest.mark.asyncio
async def test_more_than_one_hundred_ids_are_sent_in_batches(channel_client):
    ids = list(range(1, 151))

    result = await messages.delete_messages_bulk(
        chat_id=-1001555000000, message_ids=ids
    )

    assert result == "Deleted 150 of 150 messages from chat -1001555000000."
    sizes = [len(r.id) for r in channel_client.requests]
    assert sizes == [100, 50]
    assert all(isinstance(r, functions.channels.DeleteMessagesRequest)
               for r in channel_client.requests)


@pytest.mark.asyncio
async def test_exactly_one_hundred_ids_fit_one_request(channel_client):
    result = await messages.delete_messages_bulk(
        chat_id=-1001555000000, message_ids=list(range(1, 101))
    )

    assert result == "Deleted 100 of 100 messages from chat -1001555000000."
    assert len(channel_client.requests) == 1


class _PrivateChatClient:
    """A user chat: the ownership lookup runs before the delete."""

    def __init__(self):
        self.lookups = []
        self.deletes = []

    async def get_messages(self, entity, ids=None, **kwargs):
        self.lookups.append(list(ids))
        return [SimpleNamespace(id=i, message="hi") for i in ids]

    async def __call__(self, request):
        self.deletes.append(len(request.id))
        return SimpleNamespace(pts_count=len(request.id))


@pytest.mark.asyncio
async def test_a_private_chat_looks_up_ownership_in_batches_too(monkeypatch):
    client = _PrivateChatClient()
    person = SimpleNamespace(id=42, first_name="Ann", last_name=None, username=None)

    async def fake_resolve(chat_id, cl=None):
        return person

    async def connected(cl=None):
        return None

    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", fake_resolve)
    monkeypatch.setattr(messages, "ensure_connected", connected)

    result = await messages.delete_messages_bulk(chat_id=42, message_ids=list(range(1, 151)))

    assert result == "Deleted 150 of 150 messages from chat 42."
    assert [len(batch) for batch in client.lookups] == [100, 50]
    assert client.deletes == [100, 50]
