"""create_channel reports the new chat as a marked (-100...) channel ID."""

from types import SimpleNamespace

import pytest
from telethon import utils
from telethon.tl import functions, types

from telegram_mcp.tools import groups

CHANNEL_ID = 2045678901  # Telegram's positive Channel.id
CHANNEL_MARKED_ID = -1000000000000 - CHANNEL_ID


class FakeClient:
    def __init__(self, result):
        self.requests = []
        self.result = result

    async def __call__(self, request):
        self.requests.append(request)
        return self.result


def _channel(*, megagroup):
    return types.Channel(
        id=CHANNEL_ID,
        title="New Channel",
        photo=types.ChatPhotoEmpty(),
        date=None,
        megagroup=megagroup,
        broadcast=not megagroup,
        access_hash=67890,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("megagroup", [False, True])
async def test_create_channel_returns_marked_id(monkeypatch, megagroup):
    client = FakeClient(SimpleNamespace(chats=[_channel(megagroup=megagroup)]))

    async def fake_ensure_connected(cl):
        return None

    monkeypatch.setattr(groups, "get_client", lambda account=None: client)
    monkeypatch.setattr(groups, "ensure_connected", fake_ensure_connected)

    message = await groups.create_channel(title="New Channel", megagroup=megagroup)

    (request,) = client.requests
    assert isinstance(request, functions.channels.CreateChannelRequest)
    assert message == f"Channel 'New Channel' created with ID: {CHANNEL_MARKED_ID}"
    # Passed back to another tool, the reported ID must name the channel, not a user.
    reported = int(message.rsplit(" ", 1)[1])
    assert utils.resolve_id(reported) == (CHANNEL_ID, types.PeerChannel)
