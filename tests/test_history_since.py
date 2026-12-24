"""get_history(since=...) cuts history at an ISO-8601 instant with the time of day."""

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from telethon.tl import types

from telegram_mcp.tools import messages

CHANNEL_ID = 1234567890
TOPIC_ID = 3173


def _msg(msg_id, reply_to_msg_id=None, top_id=None, day=5, hour=12):
    return types.Message(
        id=msg_id,
        peer_id=types.PeerChannel(CHANNEL_ID),
        date=datetime(2026, 10, day, hour, tzinfo=timezone.utc),
        message=f"m{msg_id}",
        reply_to=(
            types.MessageReplyHeader(
                forum_topic=True, reply_to_msg_id=reply_to_msg_id, reply_to_top_id=top_id
            )
            if reply_to_msg_id is not None
            else None
        ),
    )


@pytest.fixture
def client(monkeypatch):
    cl = AsyncMock()
    monkeypatch.setattr(messages, "get_client", lambda account=None: cl)
    monkeypatch.setattr(
        messages,
        "resolve_entity",
        AsyncMock(
            return_value=types.Channel(
                id=CHANNEL_ID,
                title="Forum",
                photo=types.ChatPhotoEmpty(),
                date=datetime(2026, 1, 1, tzinfo=timezone.utc),
                megagroup=True,
                forum=True,
                access_hash=5,
            )
        ),
    )
    monkeypatch.setattr(messages, "ensure_connected", AsyncMock())
    monkeypatch.setattr(messages.transcription, "prefetch_transcripts", AsyncMock())
    monkeypatch.setattr(messages, "topics_for_messages", AsyncMock(return_value={}))
    return cl


@pytest.mark.asyncio
async def test_get_history_cuts_topic_thread_by_since(client):
    client.get_messages.return_value = [
        _msg(12, TOPIC_ID, day=6),
        _msg(11, 12, TOPIC_ID, day=6),
        _msg(10, TOPIC_ID, day=4),
    ]

    result = await messages.get_history(
        chat_id=-1001234567890, limit=50, topic_id=TOPIC_ID, since="2026-10-05T00:00:00Z"
    )

    assert client.get_messages.await_args.kwargs == {"limit": 50, "reply_to": TOPIC_ID}
    records = json.loads(result)["results"]
    assert [r["id"] for r in records] == [12, 11]
    assert all(r["topic"] == TOPIC_ID for r in records)


@pytest.mark.asyncio
async def test_get_history_since_keeps_the_time_of_day(client):
    client.get_messages.return_value = [
        _msg(3, day=5, hour=13),
        _msg(2, day=5, hour=3),
    ]

    result = await messages.get_history(chat_id=-1001234567890, since="2026-10-05T08:00:00Z")

    assert [r["id"] for r in json.loads(result)["results"]] == [3]


@pytest.mark.asyncio
async def test_get_history_since_date_without_time_is_utc(client):
    client.get_messages.return_value = [_msg(2, day=5), _msg(1, day=4)]
    result = await messages.get_history(chat_id=-1001234567890, since="2026-10-05")
    assert [r["id"] for r in json.loads(result)["results"]] == [2]


@pytest.mark.asyncio
async def test_get_history_rejects_bad_since(client):
    result = await messages.get_history(chat_id=-1001234567890, since="yesterday")
    assert result == "Error: since must be an ISO-8601 date or datetime."
    client.get_messages.assert_not_awaited()
