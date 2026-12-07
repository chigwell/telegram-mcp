"""A forward of more than 100 messages must reach Telegram in batches.

ForwardMessagesRequest takes at most 100 IDs, so the "single atomic call" the
tool advertises failed for any larger batch: the server rejected it and nothing
was forwarded.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon import functions, types
from telethon.tl.types import User

from telegram_mcp.tools import messages

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
SOURCE = User(id=42, first_name="Ann", access_hash=1)
DEST = User(id=43, first_name="Bob", access_hash=2)


class _Client:
    def __init__(self):
        self.batches = []
        self.requests = []

    async def forward_messages(self, to_entity, ids, from_entity, silent=False):
        self.batches.append(list(ids))
        return []

    async def __call__(self, request):
        self.requests.append(len(request.id))
        return SimpleNamespace(updates=[])


@pytest.fixture
def client(monkeypatch):
    fake = _Client()

    async def fake_resolve(chat_id, cl=None):
        return SOURCE if str(chat_id) == "42" else DEST

    async def fake_forward(to_entity, ids, from_entity, silent=False):
        fake.batches.append(list(ids))
        return []

    fake.forward_messages = fake_forward
    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS", raising=False)
    monkeypatch.setattr(messages, "get_client", lambda account=None: fake)
    monkeypatch.setattr(messages, "resolve_entity", fake_resolve)
    return fake


@pytest.mark.asyncio
async def test_more_than_one_hundred_ids_are_forwarded_in_batches(client):
    ids = list(range(1, 151))

    result = await messages.forward_messages(
        from_chat_id=42, message_ids=ids, to_chat_id=43
    )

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
    assert client.requests == [100, 50]


@pytest.mark.asyncio
async def test_a_single_id_still_goes_through(client):
    result = await messages.forward_messages(
        from_chat_id=42, message_ids=[7], to_chat_id=43
    )

    assert result == "1 messages forwarded from 42 to 43."
    assert client.batches == [[7]]


class _IdReturningClient(_Client):
    """Answers each ForwardMessagesRequest with the destination IDs it created."""

    async def __call__(self, request):
        self.requests.append(len(request.id))
        return SimpleNamespace(
            updates=[
                types.UpdateMessageID(id=1000 + i, random_id=rid)
                for i, rid in enumerate(request.random_id)
            ]
        )


@pytest.mark.asyncio
async def test_drop_author_batches_and_keeps_every_destination_id(monkeypatch):
    fake = _IdReturningClient()

    async def fake_resolve(chat_id, cl=None):
        return SOURCE if str(chat_id) == "42" else DEST

    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS", raising=False)
    monkeypatch.setattr(messages, "get_client", lambda account=None: fake)
    monkeypatch.setattr(messages, "resolve_entity", fake_resolve)

    result = await messages.forward_messages(
        from_chat_id=42, message_ids=list(range(1, 151)), to_chat_id=43, drop_author=True
    )

    assert fake.requests == [100, 50]
    assert "Destination message IDs:" in result
    # 150 ids correlated across the two requests, none dropped between batches
    listed = result.split("Destination message IDs: ", 1)[1].rstrip(".")
    assert len(listed.split(",")) == 150
