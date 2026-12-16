"""mark_topic_as_read resolves its topic by id.

The tool read the first page of forum topics and looked for the id there. A
forum with more topics than that page holds reported a real topic as missing,
so its read status was never changed.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.tl import functions, types

from telegram_mcp.tools import chats

CHAT_ID = 1234567890
TOPIC = 250
PAGE = 200


def _forum():
    return types.Channel(
        id=CHAT_ID,
        title="Forum",
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        megagroup=True,
        forum=True,
        access_hash=1,
    )


class _Client:
    def __init__(self, topic):
        self.topic = topic
        self.read = []

    async def __call__(self, request):
        if isinstance(request, functions.messages.GetForumTopicsByIDRequest):
            assert request.topics == [TOPIC]
            return SimpleNamespace(topics=[self.topic], messages=[])
        if isinstance(request, chats.GetForumTopicsRequest):
            return SimpleNamespace(
                topics=[SimpleNamespace(id=i, top_message=i) for i in range(1, PAGE + 1)]
            )
        assert isinstance(request, functions.messages.ReadDiscussionRequest)
        self.read.append((request.msg_id, request.read_max_id))
        return True


@pytest.fixture
def patch_topic_client(monkeypatch):
    monkeypatch.delenv("TELEGRAM_READ_STATUS_CHAT_IDS", raising=False)

    def patch(topic):
        client = _Client(topic)

        async def resolve(chat_id, cl):
            return _forum()

        monkeypatch.setattr(chats, "get_client", lambda account=None: client)
        monkeypatch.setattr(chats, "resolve_entity", resolve)
        return client

    return patch


@pytest.mark.asyncio
async def test_a_topic_past_the_first_page_is_still_marked_read(patch_topic_client):
    client = patch_topic_client(SimpleNamespace(id=TOPIC, top_message=9001))
    result = await chats.mark_topic_as_read(CHAT_ID, TOPIC)

    assert result == f"Marked all messages as read in topic {TOPIC} of chat {CHAT_ID}."
    assert client.read == [(TOPIC, 9001)]


@pytest.mark.asyncio
async def test_a_deleted_topic_is_not_marked_read(patch_topic_client):
    client = patch_topic_client(types.ForumTopicDeleted(id=TOPIC))

    result = await chats.mark_topic_as_read(CHAT_ID, TOPIC)

    assert result == f"Topic {TOPIC} not found in chat {CHAT_ID}."
    assert client.read == []
