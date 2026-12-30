"""Collectible usernames: Telegram leaves `username` empty and fills `usernames`.

See https://core.telegram.org/api/fragment. The names and t.me links that tools
show must come from there, or a public channel looks like a private one.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import errors, functions, types

from telegram_mcp import runtime
from telegram_mcp.tools import chats, contacts, events, folders, groups, messages, profile

NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)
NAMES = [
    types.Username("parked", active=False),
    types.Username("main_name", active=True),
    types.Username("second_name", active=True),
]
CHANNEL = types.Channel(
    id=1555000000,
    title="News",
    photo=types.ChatPhotoEmpty(),
    date=NOW,
    broadcast=True,
    access_hash=5,
    usernames=NAMES,
)
CHANNEL_ID = -1001555000000
USER = types.User(id=7, first_name="Alice", access_hash=1, usernames=NAMES)


@pytest.fixture
def connect(monkeypatch):
    def connect(module, client, entity=CHANNEL):
        for variable in ("TELEGRAM_ALLOWED_CHAT_IDS", "TELEGRAM_BLOCKED_CHAT_IDS"):
            monkeypatch.delenv(variable, raising=False)
        monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", None)
        monkeypatch.setattr(module, "get_client", lambda account=None: client)
        monkeypatch.setattr(module, "ensure_connected", AsyncMock())
        monkeypatch.setattr(module, "resolve_entity", AsyncMock(return_value=entity))

    return connect


@pytest.mark.parametrize(
    "entity, expected",
    [
        (CHANNEL, "main_name"),
        (types.User(id=1, username="regular"), "regular"),
        (types.User(id=1, usernames=[types.Username("parked", active=False)]), None),
        (SimpleNamespace(usernames=[SimpleNamespace(username="no_active_flag")]), None),
        (types.User(id=1), None),
        (types.Chat(4, "Chat", types.ChatPhotoEmpty(), 3, None, 1), None),
        (None, None),
    ],
)
def test_public_username(entity, expected):
    assert runtime.public_username(entity) == expected


def test_records_show_the_collectible_username():
    message = SimpleNamespace(sender=USER, sender_id=7)

    assert runtime.format_entity(CHANNEL)["username"] == "main_name"
    assert runtime.format_entity(USER)["username"] == "main_name"
    assert runtime.get_sender_info(message) == "Alice (@main_name) [id=7]"
    assert groups._participant_record(USER)["username"] == "main_name"
    assert contacts._contact_records([USER])[0]["username"] == "main_name"
    assert "| @main_name |" in folders._chatlist_entity_line(CHANNEL, CHANNEL_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("is_private", [True, False], ids=["private", "group"])
async def test_wait_tools_get_the_collectible_username(monkeypatch, is_private):
    for variable in ("TELEGRAM_ALLOWED_CHAT_IDS", "TELEGRAM_BLOCKED_CHAT_IDS"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", None)
    monkeypatch.setattr(events, "_maybe_autostart_feed", lambda: None)
    monkeypatch.setattr(events, "_pending_msgs", {})
    monkeypatch.setattr(events, "_pending_group_msgs", {})
    chat_id = 7 if is_private else CHANNEL_ID
    message = types.Message(id=1, peer_id=types.PeerUser(7), date=NOW, message="hi")

    await events._on_new_incoming(
        SimpleNamespace(
            get_sender=AsyncMock(return_value=USER),
            message=message,
            chat_id=chat_id,
            is_private=is_private,
        )
    )

    if is_private:
        record = events._pending_msgs[chat_id]
    else:
        [record] = events._pending_group_msgs[(None, chat_id)]
    assert record["username"] == "main_name"


def test_forward_from_a_public_channel_gets_its_public_link():
    message = types.Message(id=1, peer_id=types.PeerUser(7), date=NOW, message="hi")
    message.fwd_from = types.MessageFwdHeader(
        date=NOW, from_id=types.PeerChannel(CHANNEL.id), channel_post=62
    )
    message._forward = SimpleNamespace(chat=CHANNEL, chat_id=CHANNEL_ID, sender=None)

    forwarded = messages.message_to_dict(message)["forwarded"]

    assert forwarded["from_username"] == "main_name"
    assert forwarded["post_link"] == "https://t.me/main_name/62"


@pytest.mark.asyncio
async def test_public_post_search_links_the_post(connect):
    flood = types.SearchPostsFlood(total_daily=10, remains=10, stars_amount=10, query_is_free=True)
    post = types.Message(id=9, peer_id=types.PeerChannel(CHANNEL.id), date=NOW, message="hi")

    async def client(request):
        if isinstance(request, functions.channels.CheckSearchPostsFloodRequest):
            return flood
        return types.messages.Messages(messages=[post], topics=[], chats=[CHANNEL], users=[])

    connect(messages, client)

    [record] = json.loads(await messages.search_public_posts("hi"))["results"]

    assert record["channel_username"] == "main_name"
    assert record["link"] == "https://t.me/main_name/9"


@pytest.mark.asyncio
async def test_invite_link_falls_back_to_the_public_link(connect):
    client = AsyncMock(side_effect=errors.ChatAdminRequiredError(None))
    connect(groups, client)

    assert await groups.get_invite_link(CHANNEL_ID) == "https://t.me/main_name"
    client.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("found, expected", [([CHANNEL], "main_name"), ([], None)])
async def test_full_chat_shows_the_collectible_username(connect, found, expected):
    full = SimpleNamespace(chats=found, full_chat=SimpleNamespace(about="", participants_count=3))
    connect(chats, AsyncMock(return_value=full))

    assert json.loads(await chats.get_full_chat(CHANNEL_ID))["username"] == expected


@pytest.mark.asyncio
async def test_bot_info_shows_the_collectible_username(connect):
    full = SimpleNamespace(full_user=SimpleNamespace(about=""))
    connect(profile, AsyncMock(return_value=full), USER)

    info = json.loads(await profile.get_bot_info("main_name"))["bot_info"]

    assert info["username"] == "main_name"


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["@main_name", "second_name", "Alice"])
async def test_contact_is_found_by_any_of_its_usernames(connect, query):
    client = AsyncMock(return_value=SimpleNamespace(users=[USER]))
    client.get_dialogs.return_value = [SimpleNamespace(entity=USER, unread_count=0)]
    connect(contacts, client)

    [record] = json.loads(await contacts.get_direct_chat_by_contact(query))["results"]

    assert record == {"chat_id": 7, "contact": "Alice", "username": "main_name"}


@pytest.mark.asyncio
async def test_chat_tools_show_the_collectible_username(connect):
    dialog = SimpleNamespace(entity=CHANNEL, unread_count=0, archived=False)

    async def iter_dialogs(*args, **kwargs):
        yield dialog

    client = SimpleNamespace(
        get_dialogs=AsyncMock(return_value=[dialog]),
        iter_dialogs=iter_dialogs,
        get_participants=AsyncMock(return_value=SimpleNamespace(total=3)),
        get_messages=AsyncMock(return_value=[]),
    )
    connect(chats, client)

    listed = json.loads(await chats.list_chats())["results"][0]
    single = await chats.get_chat(CHANNEL_ID)

    assert listed["username"] == "main_name"
    assert '"username": "main_name"' in single
