"""format_entity keeps the public @username of a channel/group, and its type.

search_public_chats returns format_entity records. A channel's username is the
handle the search was for, and without it the record cannot be turned back into
a link or a lookup, while user records already carry theirs. A supergroup is a
Channel object as well, but its type is "group", as in the list_chats filter.
"""

import json
from types import SimpleNamespace

import pytest
from telethon.tl import types

from telegram_mcp import runtime
from telegram_mcp.tools import chats


def _channel(**overrides):
    fields = dict(
        id=3,
        title="News",
        photo=None,
        date=None,
        creator=False,
        left=False,
        broadcast=True,
        verified=False,
        megagroup=False,
        restricted=False,
        signatures=False,
        min=False,
        scam=False,
        has_link=False,
        has_geo=False,
        slowmode_enabled=False,
        call_active=False,
        call_not_empty=False,
        fake=False,
        gigagroup=False,
        noforwards=False,
        join_to_send=False,
        join_request=False,
        forum=False,
        stories_hidden=False,
        stories_hidden_min=False,
        stories_unavailable=False,
        access_hash=1,
    )
    fields.update(overrides)
    return types.Channel(**fields)


def test_format_entity_keeps_a_channels_username():
    record = runtime.format_entity(_channel(username="news"))

    assert record["username"] == "news"
    assert record["type"] == "channel"


def test_format_entity_omits_a_missing_username():
    assert "username" not in runtime.format_entity(_channel())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "found, expected",
    [
        (_channel(), "channel"),
        (_channel(broadcast=False, megagroup=True), "group"),
        (_channel(broadcast=False, megagroup=True, forum=True), "group"),
        (_channel(broadcast=False, megagroup=True, gigagroup=True), "group"),
        (types.Chat(4, "Chat", types.ChatPhotoEmpty(), 3, None, 1), "group"),
        (types.ChannelForbidden(id=5, access_hash=1, title="Gone"), "channel"),
    ],
    ids=["channel", "supergroup", "forum", "gigagroup", "basic-group", "forbidden"],
)
async def test_public_search_tells_groups_from_channels(monkeypatch, found, expected):
    async def client(request):
        return SimpleNamespace(chats=[found], users=[])

    async def connected(cl=None):
        return None

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "ensure_connected", connected)

    [record] = json.loads(await chats.search_public_chats(query="news"))

    assert record["type"] == expected
