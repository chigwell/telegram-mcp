"""get_messages pages of more than 100 messages after the first one.

Telethon reads such a page in several requests of at most 100 and repeats
add_offset in every one of them, so each later request skipped that many
messages again.
"""

import re
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl import functions, types

from telegram_mcp import runtime
from telegram_mcp.tools import messages

CHAT_ID = -1000000001001
TOPIC_ID = 5
DATE = datetime(2026, 9, 24, tzinfo=timezone.utc)


class _HistoryClient(TelegramClient):
    """Real Telethon paging over messages 1000..1; only the network is replaced.

    A page starts add_offset results after offset_id, as
    https://core.telegram.org/api/offsets describes.
    """

    def __init__(self):
        super().__init__(StringSession(), 1, "0" * 32)
        self.requests = []

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        self.requests.append(type(request))
        ids = list(range(1000, 0, -1))
        newer = sum(1 for i in ids if request.offset_id and i >= request.offset_id)
        start = newer + request.add_offset
        header = None
        if isinstance(request, functions.messages.GetRepliesRequest):
            header = types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=TOPIC_ID)
        return types.messages.MessagesSlice(
            count=len(ids),
            messages=[
                types.Message(
                    id=i, peer_id=types.PeerChannel(1001), date=DATE, message="x", reply_to=header
                )
                for i in ids[start : start + request.limit]
            ],
            topics=[],
            chats=[],
            users=[],
        )


@pytest.fixture
def history(monkeypatch):
    client = _HistoryClient()
    entity = types.Channel(
        id=1001,
        title="Group",
        photo=types.ChatPhotoEmpty(),
        date=DATE,
        access_hash=1,
        megagroup=True,
        forum=True,
    )
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", AsyncMock(return_value=entity))
    monkeypatch.setattr(messages, "topics_for_messages", AsyncMock(return_value={}))
    return client


def _ids(result):
    return [int(found) for found in re.findall(r"^ID: (\d+) ", result, re.MULTILINE)]


@pytest.mark.asyncio
@pytest.mark.parametrize("topic_id", [None, TOPIC_ID])
@pytest.mark.parametrize(
    ("page", "page_size", "newest", "oldest"),
    [
        (1, 150, 1000, 851),
        (2, 100, 900, 801),
        (2, 101, 899, 799),
        (2, 150, 850, 701),
        (3, 200, 600, 401),
        (4, 300, 100, 1),
    ],
)
async def test_page_holds_the_messages_of_that_page(
    history, topic_id, page, page_size, newest, oldest
):
    result = await messages.get_messages(
        CHAT_ID, page=page, page_size=page_size, topic_id=topic_id
    )

    assert _ids(result) == list(range(newest, oldest - 1, -1))
    read = (
        functions.messages.GetRepliesRequest if topic_id else functions.messages.GetHistoryRequest
    )
    assert set(history.requests) == {read}


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [6, 9])
async def test_page_past_the_oldest_message_is_empty(history, page):
    result = await messages.get_messages(CHAT_ID, page=page, page_size=200)

    assert result == "No messages found for this page."
