"""list_messages turns YYYY-MM-DD bounds into the exact UTC instants it asks for.

from_date starts at its midnight; to_date covers its whole day, so the read ends one
microsecond before the next midnight. A bound that is not a day is refused before any
Telegram request is made.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from telegram_mcp.tools import messages

DAY = "2026-11-20"
MIDNIGHT = datetime(2026, 11, 20, tzinfo=timezone.utc)


def _msg(msg_id, date):
    return SimpleNamespace(id=msg_id, sender=None, sender_id=1, date=date, message="x")


class _RecordingClient:
    def __init__(self, found=()):
        self.found = list(found)
        self.calls = []
        self.get_messages_calls = []

    async def get_messages(self, entity, **kwargs):
        self.get_messages_calls.append(kwargs)
        return self.found

    def iter_messages(self, entity, **kwargs):
        self.calls.append(kwargs)

        async def _gen():
            for message in self.found:
                yield message

        return _gen()


@pytest.fixture
def patch_client(monkeypatch):
    def _patch(client):
        monkeypatch.setattr(messages, "get_client", lambda account=None: client)
        monkeypatch.setattr(messages, "resolve_entity", AsyncMock(return_value=SimpleNamespace()))
        monkeypatch.setattr(messages, "get_marked_id", lambda entity: -1001)
        monkeypatch.setattr(messages.transcription, "prefetch_transcripts", AsyncMock())

    return _patch


@pytest.mark.asyncio
async def test_from_date_reads_from_its_utc_midnight(patch_client):
    client = _RecordingClient([_msg(5, MIDNIGHT)])
    patch_client(client)

    await messages.list_messages(chat_id=-1001, from_date=DAY, limit=5, account=None)

    assert client.calls == [{"offset_date": MIDNIGHT, "reverse": True}]


@pytest.mark.asyncio
async def test_to_date_covers_the_whole_day(patch_client):
    client = _RecordingClient([_msg(5, MIDNIGHT)])
    patch_client(client)

    await messages.list_messages(chat_id=-1001, to_date=DAY, limit=5, account=None)

    last_microsecond = MIDNIGHT + timedelta(days=1, microseconds=-1)
    assert client.calls == [{"offset_date": last_microsecond + timedelta(microseconds=1)}]


@pytest.mark.asyncio
async def test_invalid_bounds_are_refused_without_an_api_call(patch_client):
    client = _RecordingClient()
    patch_client(client)

    assert (
        await messages.list_messages(chat_id=-1001, from_date="20.11.2026", account=None)
        == "Invalid from_date format. Use YYYY-MM-DD."
    )
    assert (
        await messages.list_messages(chat_id=-1001, to_date="2026-11-31", account=None)
        == "Invalid to_date format. Use YYYY-MM-DD."
    )
    assert client.calls == [] and client.get_messages_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [None, "x"])
async def test_date_range_filters_in_iteration_order_and_stops_at_limit(patch_client, search):
    dates = [
        MIDNIGHT - timedelta(seconds=1),
        MIDNIGHT,
        MIDNIGHT + timedelta(hours=1),
        MIDNIGHT + timedelta(days=1),
    ]
    if search:
        dates.reverse()
    client = _RecordingClient([_msg(i, date) for i, date in enumerate(dates)])
    patch_client(client)

    result = await messages.list_messages(
        chat_id=-1001, from_date=DAY, to_date=DAY, search_query=search, limit=1
    )

    assert [row["id"] for row in json.loads(result)["results"]] == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1])
@pytest.mark.parametrize("filters", [{"search_query": "x"}, {"from_date": DAY}, {"to_date": DAY}])
async def test_nonpositive_filtered_limit_is_refused(patch_client, limit, filters):
    client = _RecordingClient([_msg(1, MIDNIGHT)])
    patch_client(client)

    result = await messages.list_messages(chat_id=-1001, limit=limit, **filters)

    assert result == "Error: limit must be a positive integer."
    assert client.calls == [] and client.get_messages_calls == []
