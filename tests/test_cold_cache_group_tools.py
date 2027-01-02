"""Group read tools find a chat by ID when the session has not cached it yet.

A StringSession starts with an empty entity cache, so the first lookup of a chat ID
fails until the dialogs have been read once.
"""

import asyncio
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
        self.entity_requests = 0

    async def get_input_entity(self, peer):
        if isinstance(peer, (types.Channel, types.InputPeerChannel)):
            return utils.get_input_peer(peer)
        if peer not in self.cache:
            raise ValueError(f"Could not find the input entity for {peer!r}")
        return utils.get_input_peer(self.cache[peer])

    async def get_entity(self, peer):
        self.entity_requests += 1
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
    monkeypatch.setattr(runtime, "_floodgate_gate", None)
    monkeypatch.setattr(runtime, "_floodgate_breaker", None)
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


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [groups.get_participants, groups.get_recent_actions])
async def test_cached_chat_needs_no_extra_request(client, tool):
    client.cache[CHAT_ID] = CHANNEL

    await tool(CHAT_ID)

    assert client.entity_requests == 0
    assert client.dialog_scans == 0


@pytest.mark.asyncio
async def test_concurrent_different_ids_share_one_dialog_scan(client, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    ids = [CHAT_ID, CHAT_ID - 1, CHAT_ID - 2]

    async def get_dialogs():
        client.dialog_scans += 1
        started.set()
        await release.wait()
        client.cache.update(dict.fromkeys(ids, CHANNEL))

    monkeypatch.setattr(client, "get_dialogs", get_dialogs)
    first = asyncio.create_task(groups.get_participants(ids[0]))
    await started.wait()
    others = [asyncio.create_task(groups.get_participants(chat_id)) for chat_id in ids[1:]]
    for _ in range(20):
        await asyncio.sleep(0)
    release.set()

    results = await asyncio.gather(first, *others)

    assert all('"name": "Ann"' in result for result in results)
    assert client.dialog_scans == 1


@pytest.mark.asyncio
async def test_dialog_scan_waits_for_the_dialogs_budget(client):
    gate, _ = runtime._floodgate()
    assert not gate.try_acquire("fixture", "dialogs")

    result = await groups.get_recent_actions(CHAT_ID)

    assert "Rate limit exceeded (FloodGate)" in result
    assert client.dialog_scans == 0

    gate.reset("fixture", "dialogs")
    result = await groups.get_recent_actions(CHAT_ID)

    assert [event["id"] for event in json.loads(result)] == [9]
    assert client.dialog_scans == 1
    assert gate.snapshot("fixture")["categories"]["dialogs"]["used"] == 1


@pytest.mark.asyncio
async def test_failed_dialog_scan_uses_the_budget(client, monkeypatch):
    async def get_dialogs():
        client.dialog_scans += 1
        raise RuntimeError("scan failed")

    monkeypatch.setattr(client, "get_dialogs", get_dialogs)

    await groups.get_recent_actions(CHAT_ID)
    result = await groups.get_recent_actions(CHAT_ID - 1)

    assert "Rate limit exceeded (FloodGate)" in result
    assert client.dialog_scans == 1


@pytest.mark.asyncio
async def test_deferred_scan_still_tries_marked_ids(client):
    client.cache[CHAT_ID] = CHANNEL
    gate, _ = runtime._floodgate()
    assert not gate.try_acquire("fixture", "dialogs")

    assert '"name": "Ann"' in await groups.get_participants(77)
    assert client.dialog_scans == 0
