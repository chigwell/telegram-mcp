"""list_topics reads the whole forum, not one server-sized page.

messages.getForumTopics lets the server choose the page size, and Telegram
serves about 100 topics per request. The tool asked for `limit` in one call
(the default was 200) and returned that page as if it were the full list, so a
forum with more than one page was reported as having only the first one.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.tl import types

from telegram_mcp.tools import chats

CHAT_ID = 12345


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


def _topic(index):
    return SimpleNamespace(
        id=index,
        title=f"Topic {index}",
        total_messages=index,
        unread_count=0,
        closed=False,
        hidden=False,
        top_message=None,
    )


class PagedClient:
    """Serves at most 100 topics per request and pages by offset_topic."""

    def __init__(self, total):
        self.total = total
        self.requests = []

    async def __call__(self, request):
        assert isinstance(request, chats.GetForumTopicsRequest)
        self.requests.append(request)
        start = request.offset_topic
        size = min(request.limit, 100)  # Telegram decides the page size
        page = [_topic(index) for index in range(start + 1, min(start + size, self.total) + 1)]
        return SimpleNamespace(topics=page, messages=[])


class StuckClient:
    """Always answers with the same page, whatever offset it is given."""

    def __init__(self):
        self.requests = []

    async def __call__(self, request):
        self.requests.append(request)
        return SimpleNamespace(topics=[_topic(7)], messages=[])


def _patch(monkeypatch, client):
    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "ensure_connected", lambda cl: _done())

    async def fake_resolve(chat_id, cl):
        return _forum()

    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)


async def _done():
    return None


@pytest.mark.asyncio
async def test_the_default_limit_reads_past_the_first_page(monkeypatch):
    client = PagedClient(total=200)
    _patch(monkeypatch, client)

    result = await chats.list_topics(chat_id=CHAT_ID)

    records = json.loads(result)["results"]
    assert len(records) == 200
    # No request asks for more than a Telegram page, and the second one
    # continues after the last topic of the first.
    assert [(r.offset_topic, r.limit) for r in client.requests] == [(0, 100), (100, 100)]


@pytest.mark.asyncio
async def test_a_page_that_does_not_advance_the_offset_ends_the_read(monkeypatch):
    client = StuckClient()
    _patch(monkeypatch, client)

    result = await chats.list_topics(chat_id=CHAT_ID, limit=5)

    records = json.loads(result)["results"]
    assert [record["id"] for record in records] == [7]
    assert len(client.requests) == 2
