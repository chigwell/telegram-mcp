"""A bulk delete over 100 IDs must reach Telegram in batches.

messages.deleteMessages and channels.deleteMessages accept at most 100 IDs per
request; a longer list comes back as an error and nothing is deleted. The tool
sent the whole list in one request, so `delete_messages_bulk` failed for any
caller that passed more.
"""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon import errors, functions
from telethon.tl.types import Channel, ChatPhotoEmpty

from telegram_mcp.tools import messages

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)


class _ChannelClient:
    def __init__(self):
        self.requests = []
        self.second_batch_error = None

    async def get_messages(self, *args, **kwargs):
        raise AssertionError("channel deletes are already scoped by Telegram")

    async def __call__(self, request):
        self.requests.append(request)
        if len(self.requests) == 2 and self.second_batch_error:
            raise self.second_batch_error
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

    result = await messages.delete_messages_bulk(chat_id=-1001555000000, message_ids=ids)

    assert result == "Deleted 150 of 150 messages from chat -1001555000000."
    sizes = [len(r.id) for r in channel_client.requests]
    assert sizes == [100, 50]
    assert all(
        isinstance(r, functions.channels.DeleteMessagesRequest) for r in channel_client.requests
    )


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
        return [SimpleNamespace(id=i, message="hi") for i in ids if i != self.missing_id]

    async def __call__(self, request):
        self.deletes.append(len(request.id))
        return SimpleNamespace(pts_count=len(request.id))


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_id", [None, 150])
async def test_private_chat_validates_every_id_before_any_deletion(monkeypatch, missing_id):
    client = _PrivateChatClient()
    client.missing_id = missing_id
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

    assert client.lookups == [list(range(1, 151))]
    if missing_id is None:
        assert result == "Deleted 150 of 150 messages from chat 42."
        assert client.deletes == [100, 50]
    else:
        assert "Message(s) 150 are not in chat 42; nothing was deleted." == result
        assert client.deletes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_bulk_delete_records_completed_requests_when_the_next_batch_stops(
    channel_client, monkeypatch, tmp_path, cancelled
):
    audit_file = tmp_path / "audit.jsonl"
    monkeypatch.setenv("TELEGRAM_AUDIT_LOG", str(audit_file))
    ids = list(range(1, 251))
    if cancelled:
        channel_client.second_batch_error = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await messages.delete_messages_bulk(-1001555000000, ids)
    else:
        channel_client.second_batch_error = errors.ChatAdminRequiredError(request=None)
        result = await messages.delete_messages_bulk(-1001555000000, ids)
        assert "admin privileges are required" in result
        assert "acknowledged deletion requests for the first 100 of 250 IDs" in result

    assert [request.id for request in channel_client.requests] == [ids[:100], ids[100:200]]
    (event,) = map(json.loads, audit_file.read_text().splitlines())
    assert event["outcome"].startswith("partial:")
    assert event["extra"] == {"acknowledged_ids": 100, "submitted_ids": 200, "pts_count": 100}
