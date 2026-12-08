"""get_message_context marks the replied message's forum topic too.

Every message record in a forum carries `topic`, the id of the thread it belongs
to. The replied message was built without that flag, so the quoted copy of a
message in the same thread lost its topic while the message quoting it kept one.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telethon.tl import types

from telegram_mcp.tools import messages

DATE = datetime(2026, 12, 7, tzinfo=timezone.utc)
CHANNEL_ID = 1234567890
MARKED_CHANNEL_ID = -1001234567890
TOPIC = 99


def _forum_post(msg_id, reply_to_id=None):
    msg = types.Message(
        id=msg_id,
        peer_id=types.PeerChannel(CHANNEL_ID),
        date=DATE,
        message=f"post {msg_id}",
        reply_to=types.MessageReplyHeader(
            reply_to_msg_id=reply_to_id or 0,
            reply_to_top_id=TOPIC,
            forum_topic=True,
        ),
    )
    msg._chat = SimpleNamespace(id=CHANNEL_ID, title="Forum")
    return msg


@pytest.fixture
def client(monkeypatch):
    cl = AsyncMock()
    cl._mb_entity_cache = MagicMock()
    cl._mb_entity_cache.get.return_value = None
    monkeypatch.setattr(messages, "get_client", lambda account=None: cl)
    monkeypatch.setattr(
        messages,
        "resolve_entity",
        AsyncMock(
            return_value=types.Channel(
                id=CHANNEL_ID,
                title="Forum",
                photo=types.ChatPhotoEmpty(),
                date=DATE,
                forum=True,
            )
        ),
    )
    monkeypatch.setattr(messages, "ensure_connected", AsyncMock())
    monkeypatch.setattr(messages.transcription, "prefetch_transcripts", AsyncMock())
    return cl


@pytest.mark.asyncio
async def test_the_replied_message_keeps_its_topic(client):
    target = _forum_post(1, reply_to_id=2)
    replied = _forum_post(2)
    # before, central, after, then the replied lookup
    client.get_messages.side_effect = [[], target, [], replied]

    results = json.loads(
        await messages.get_message_context(chat_id=MARKED_CHANNEL_ID, message_id=1, account="test")
    )["results"]

    record = results[0]
    assert record["topic"] == TOPIC
    assert record["replied_message"]["topic"] == TOPIC


@pytest.mark.asyncio
async def test_external_reply_keeps_the_quote_without_expanding_a_local_message(client):
    target = _forum_post(1, reply_to_id=2)
    target.reply_to.reply_to_peer_id = types.PeerChannel(CHANNEL_ID + 1)
    target.reply_to.quote = True
    target.reply_to.quote_text = "Quoted excerpt"
    client.get_messages.side_effect = [[], target, [], _forum_post(2)]

    results = json.loads(
        await messages.get_message_context(chat_id=MARKED_CHANNEL_ID, message_id=1, account="test")
    )["results"]

    assert results[0]["reply_quote"]["text"] == "Quoted excerpt"
    assert "replied_message" not in results[0]
    assert client.get_messages.await_count == 3
