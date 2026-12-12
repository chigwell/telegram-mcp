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


def _top_message(index):
    return SimpleNamespace(
        id=1000 + index,
        date=datetime(2026, 1, 1, 0, index, tzinfo=timezone.utc),
    )


def _paged_topic(index):
    topic = _topic(index)
    topic.top_message = 1000 + index
    return topic


class CursorClient:
    """Three pages, each one ordered by the full cursor Telegram uses."""

    def __init__(self):
        self.requests = []
        self.pages = [
            ([_paged_topic(3), _paged_topic(2)], [_top_message(3), _top_message(2)]),
            ([_paged_topic(9), _paged_topic(8)], [_top_message(9), _top_message(8)]),
            ([_paged_topic(5), _paged_topic(4)], [_top_message(5), _top_message(4)]),
        ]

    async def __call__(self, request):
        assert isinstance(request, chats.GetForumTopicsRequest)
        self.requests.append(request)
        assert len(self.requests) <= len(self.pages), "read past the last page"
        topics, messages = self.pages[len(self.requests) - 1]
        return SimpleNamespace(topics=topics, messages=messages)


class CyclicClient:
    """Repeats the pages [1, 2], [2, 1], [1, 2] forever."""

    def __init__(self):
        self.requests = []
        self.pages = [
            [_topic(1), _topic(2)],
            [_topic(2), _topic(1)],
            [_topic(1), _topic(2)],
        ]

    async def __call__(self, request):
        self.requests.append(request)
        if len(self.requests) > 8:
            raise AssertionError("pagination did not terminate")
        return SimpleNamespace(topics=self.pages[(len(self.requests) - 1) % 3], messages=[])


@pytest.mark.asyncio
async def test_the_next_page_carries_topic_date_and_message_id(monkeypatch):
    client = CursorClient()
    _patch(monkeypatch, client)

    result = await chats.list_topics(chat_id=CHAT_ID, limit=6)

    records = json.loads(result)["results"]
    assert [record["id"] for record in records] == [3, 2, 9, 8, 5, 4]
    assert len(client.requests) == 3
    # Telegram orders forum topics by the last message: continuing a page needs
    # that message's ID and date, not just the topic ID.
    cursors = [
        (request.offset_topic, request.offset_id, request.offset_date, request.limit)
        for request in client.requests
    ]
    assert cursors == [
        (0, 0, 0, 6),
        (2, 1002, datetime(2026, 1, 1, 0, 2, tzinfo=timezone.utc), 4),
        (8, 1008, datetime(2026, 1, 1, 0, 8, tzinfo=timezone.utc), 2),
    ]


@pytest.mark.asyncio
async def test_a_cycle_of_pages_terminates_without_new_topics(monkeypatch):
    client = CyclicClient()
    _patch(monkeypatch, client)

    result = await chats.list_topics(chat_id=CHAT_ID, limit=5)

    records = json.loads(result)["results"]
    assert sorted(record["id"] for record in records) == [1, 2]
    # The second page brings no topic that was not already seen, so the read
    # stops there instead of cycling through the same pages forever.
    assert len(client.requests) == 2
