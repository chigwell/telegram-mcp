"""A message_id of 0 or less must not reach Telethon, where it can mean something else.

Telethon unpins every message for pin_message/unpin_message with such an ID, and
returns a list instead of one message for get_messages(ids=0).
"""

import pytest
from telethon import TelegramClient, functions, types
from telethon.sessions import StringSession

from telegram_mcp import runtime
from telegram_mcp.tools import messages

REFUSAL = "Error: message_id must be a positive integer."
CHANNEL = types.Channel(
    id=1777, title="Team", photo=types.ChatPhotoEmpty(), date=None, megagroup=True, access_hash=42
)


class RecordingServer(TelegramClient):
    """A real Telethon client that records the requests it would send."""

    def __init__(self):
        super().__init__(StringSession(), 12345, "dummy_hash")
        self.sent = []

    async def get_input_entity(self, peer):
        return types.InputPeerChannel(CHANNEL.id, CHANNEL.access_hash)

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        self.sent.append(type(request).__name__)
        if isinstance(request, functions.channels.GetMessagesRequest):
            empty = [types.MessageEmpty(id=i, peer_id=None) for i in request.id]
            return types.messages.Messages(messages=empty, topics=[], chats=[], users=[])
        if isinstance(request, functions.messages.GetPeerDialogsRequest):
            dialog = types.Dialog(
                peer=types.PeerChannel(CHANNEL.id),
                top_message=90,
                read_inbox_max_id=90,
                read_outbox_max_id=90,
                unread_count=0,
                unread_mentions_count=0,
                unread_reactions_count=0,
                unread_poll_votes_count=0,
                notify_settings=types.PeerNotifySettings(),
            )
            state = types.updates.State(pts=1, qts=1, date=None, seq=1, unread_count=0)
            return types.messages.PeerDialogs(
                dialogs=[dialog], messages=[], chats=[CHANNEL], users=[], state=state
            )
        if isinstance(request, functions.users.GetUsersRequest):
            return [types.User(id=1, is_self=True, premium=True, access_hash=1)]
        return types.Updates(updates=[], users=[], chats=[], date=None, seq=0)


@pytest.fixture
def client(monkeypatch):
    server = RecordingServer()

    async def resolve(chat_id, cl=None):
        return CHANNEL

    async def resolve_input(chat_id, cl=None):
        return types.InputPeerChannel(CHANNEL.id, CHANNEL.access_hash)

    async def connected(cl=None):
        return None

    monkeypatch.setenv("TELEGRAM_FLOODGATE", "0")
    monkeypatch.setattr(messages, "get_client", lambda account=None: server)
    monkeypatch.setattr(messages, "resolve_entity", resolve)
    monkeypatch.setattr(messages, "resolve_input_entity", resolve_input)
    monkeypatch.setattr(messages, "ensure_connected", connected)
    return server


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["pin_message", "unpin_message"])
@pytest.mark.parametrize("message_id", [0, -5])
async def test_a_bad_id_does_not_unpin_every_message(client, tool, message_id):
    reply = await getattr(messages, tool)(chat_id=1777, message_id=message_id)

    assert client.sent == []
    assert reply == f"{REFUSAL} Nothing was changed."


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["pin_message", "unpin_message"])
async def test_a_zero_sent_as_a_string_is_refused_too(client, tool):
    result = await runtime.mcp.call_tool(
        tool, {"chat_id": 1777, "message_id": "0", "account": "default"}
    )

    assert client.sent == []
    block = result[0] if isinstance(result, tuple) else result
    assert block[0].text == f"{REFUSAL} Nothing was changed."


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["pin_message", "unpin_message"])
async def test_a_positive_id_still_changes_that_message(client, tool):
    await getattr(messages, tool)(chat_id=1777, message_id=7)

    assert client.sent == ["UpdatePinnedMessageRequest"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"text": "yes"},
        {"text": "yes", "parse_mode": "rich"},
        {"text": "13/09", "format_date": "13/09"},
    ],
)
async def test_reply_to_message_zero_sends_nothing(client, arguments):
    reply = await messages.reply_to_message(chat_id=1777, message_id=0, **arguments)

    assert client.sent == []
    assert reply == f"{REFUSAL} Nothing was sent."


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["get_read_status", "get_message_reactions"])
async def test_message_zero_is_not_reported_as_a_message(client, tool):
    reply = await getattr(messages, tool)(chat_id=1777, message_id=0)

    assert reply == REFUSAL
    assert client.sent == []
