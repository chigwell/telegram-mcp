"""A forward of more than 100 messages must reach Telegram in batches.

Telegram accepts up to 100 IDs per request. Large calls use separate requests.
"""

from types import SimpleNamespace

import pytest
from telethon import errors, types
from telethon.tl.types import User

from telegram_mcp.tools import messages

SOURCE = User(id=42, first_name="Ann", access_hash=1)
DEST = User(id=43, first_name="Bob", access_hash=2)


class _Client:
    def __init__(self):
        self.batches = []
        self.requests = []
        self.album = set()
        self.not_found = set()
        self.not_forwarded = set()
        self.second_batch_error = None

    async def get_messages(self, entity, *, ids):
        return [
            SimpleNamespace(id=i, grouped_id=1001 if i in self.album else None)
            for i in ids
            if i not in self.not_found
        ]

    async def forward_messages(self, to_entity, ids, from_entity, silent=False):
        self.batches.append(list(ids))
        if len(self.batches) == 2 and self.second_batch_error:
            raise self.second_batch_error
        return [None if i in self.not_forwarded else SimpleNamespace(id=i + 1000) for i in ids]

    async def __call__(self, request):
        self.requests.append(list(request.id))
        if len(self.requests) == 2 and self.second_batch_error:
            raise self.second_batch_error
        return SimpleNamespace(
            updates=[
                types.UpdateMessageID(id=i + 1000, random_id=rid)
                for i, rid in zip(request.id, request.random_id)
            ]
        )


@pytest.fixture
def client(monkeypatch):
    fake = _Client()

    async def fake_resolve(chat_id, cl=None):
        return SOURCE if str(chat_id) == "42" else DEST

    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS", raising=False)
    monkeypatch.setattr(messages, "get_client", lambda account=None: fake)
    monkeypatch.setattr(messages, "resolve_entity", fake_resolve)
    return fake


@pytest.mark.asyncio
async def test_more_than_one_hundred_ids_are_forwarded_in_batches(client):
    ids = list(range(1, 151))

    result = await messages.forward_messages(from_chat_id=42, message_ids=ids, to_chat_id=43)

    assert result == "150 messages forwarded from 42 to 43."
    assert [len(b) for b in client.batches] == [100, 50]


@pytest.mark.asyncio
async def test_exactly_one_hundred_ids_fit_one_request(client):
    result = await messages.forward_messages(
        from_chat_id=42, message_ids=list(range(1, 101)), to_chat_id=43
    )

    assert result == "100 messages forwarded from 42 to 43."
    assert len(client.batches) == 1


@pytest.mark.asyncio
async def test_a_topic_forward_batches_the_explicit_request(client):
    ids = list(range(1, 151))

    result = await messages.forward_messages(
        from_chat_id=42, message_ids=ids, to_chat_id=43, topic_id=5
    )

    assert "150 messages forwarded from 42 to 43 (topic 5)." in result
    assert client.requests == [ids[:100], ids[100:]]


@pytest.mark.asyncio
async def test_a_single_id_still_goes_through(client):
    result = await messages.forward_messages(from_chat_id=42, message_ids=[7], to_chat_id=43)

    assert result == "1 messages forwarded from 42 to 43."
    assert client.batches == [[7]]


@pytest.mark.asyncio
async def test_drop_author_batches_and_keeps_every_destination_id(client):
    ids = list(range(1, 151))
    result = await messages.forward_messages(
        from_chat_id=42, message_ids=ids, to_chat_id=43, drop_author=True
    )

    assert client.requests == [ids[:100], ids[100:]]
    assert "Destination message IDs:" in result
    listed = result.split("Destination message IDs: ", 1)[1].rstrip(".")
    assert len(listed.split(",")) == 150


@pytest.mark.asyncio
async def test_album_at_the_request_boundary_stays_in_one_request(client):
    client.album = {100, 101}
    ids = list(range(1, 103))

    await messages.forward_messages(42, ids, 43)

    assert client.batches == [ids[:99], ids[99:]]


@pytest.mark.asyncio
async def test_a_large_forward_with_a_missing_source_id_stops_before_sending(client):
    client.not_found = {101}

    with pytest.raises(messages.ToolError, match=r"Source message IDs not found: \[101\]"):
        await messages.forward_messages(42, list(range(1, 103)), 43)

    assert client.batches == []
    assert client.requests == []


@pytest.mark.asyncio
async def test_forward_reports_ids_telethon_could_not_forward(client):
    client.not_forwarded = {2}

    result = await messages.forward_messages(42, [1, 2, 3], 43)

    assert result == "2 messages forwarded from 42 to 43. Source message IDs not forwarded: [2]."


@pytest.mark.asyncio
@pytest.mark.parametrize("routed", [False, True])
async def test_later_forward_error_reports_completed_requests(client, routed):
    client.second_batch_error = errors.FloodWaitError(request=None, capture=37)
    ids = list(range(1, 251))
    route = {"topic_id": 7} if routed else {}

    reply = await messages.forward_messages(42, ids, 43, **route)

    assert "37 seconds" in reply
    assert f"acknowledged requests for source message IDs {ids[:100]}" in reply
    assert f"Destination message IDs: {list(range(1001, 1101))}" in reply
    assert (client.requests if routed else client.batches) == [ids[:100], ids[100:200]]
