"""Group read tools find a chat by ID when the session has not cached it yet.

A StringSession starts with an empty entity cache, so the first lookup of a chat ID
fails until the dialogs have been read once.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon import utils
from telethon.tl import functions, types

from telegram_mcp import runtime
from telegram_mcp.tools import groups

CHAT_ID = -1000000000077
CHANNEL = types.Channel(
    id=77, title="Team", photo=types.ChatPhotoEmpty(), date=None, access_hash=7
)


class ColdClient:
    """Resolves peers the way Telethon does: a chat ID needs an entry in the cache."""

    def __init__(self):
        self.cache = {}
        self.dialog_scans = 0

    async def get_input_entity(self, peer):
        if isinstance(peer, types.Channel):
            return utils.get_input_peer(peer)
        if peer not in self.cache:
            raise ValueError(f"Could not find the input entity for {peer!r}")
        return utils.get_input_peer(self.cache[peer])

    async def get_entity(self, peer):
        await self.get_input_entity(peer)
        return self.cache[peer]

    async def get_dialogs(self):
        self.dialog_scans += 1
        self.cache[CHAT_ID] = CHANNEL
        return []

    async def iter_participants(self, entity, *, limit):
        await self.get_input_entity(entity)
        yield SimpleNamespace(id=5, first_name="Ann", last_name="", username=None)

    async def __call__(self, request):
        assert isinstance(request, functions.channels.GetAdminLogRequest)
        await request.resolve(self, utils)
        assert request.channel == types.InputChannel(channel_id=77, access_hash=7)
        event = types.ChannelAdminLogEvent(
            id=9,
            date=datetime(2026, 1, 2, tzinfo=timezone.utc),
            user_id=5,
            action=types.ChannelAdminLogEventActionParticipantJoin(),
        )
        return SimpleNamespace(events=[event])


@pytest.fixture
def client(monkeypatch):
    client = ColdClient()

    async def connected(selected=None):
        return None

    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "")
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "")
    monkeypatch.setattr(runtime, "clients", {"fixture": client})
    monkeypatch.setattr(groups, "ensure_connected", connected)
    monkeypatch.setattr(runtime, "ensure_connected", connected)
    return client


@pytest.mark.asyncio
async def test_get_participants_warms_a_cold_cache(client):
    result = await groups.get_participants(CHAT_ID)

    assert '"name": "Ann"' in result
    assert client.dialog_scans == 1


@pytest.mark.asyncio
async def test_get_recent_actions_warms_a_cold_cache(client):
    result = await groups.get_recent_actions(CHAT_ID)

    assert [event["id"] for event in json.loads(result)] == [9]
    assert client.dialog_scans == 1
