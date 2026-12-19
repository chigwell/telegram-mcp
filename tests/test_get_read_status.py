"""Check get_read_status against Telethon request objects."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient, functions, types, utils
from telethon.errors import RPCError
from telethon.sessions import StringSession

from telegram_mcp.tools import messages

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
READ_AT = datetime(2026, 1, 1, 12, 30, tzinfo=timezone.utc)
PHOTO = types.ChatPhotoEmpty()


class StatusServer(TelegramClient):
    def __init__(self, chat, history, read_inbox=0, read_outbox=0):
        super().__init__(StringSession(), 12345, "dummy_hash")
        self.chat = chat
        self.chat_id = utils.get_peer_id(chat)
        self.peer = utils.get_peer(chat)
        self.history = history
        self.read_inbox = read_inbox
        self.read_outbox = read_outbox
        self.read_date_error = None
        self.requests = []

    async def get_messages(self, entity, ids=None, **kwargs):
        out = self.history.get(ids)
        if out is None:
            return None
        return types.Message(id=ids, peer_id=self.peer, date=NOW, message="example", out=out)

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        self.requests.append(request)
        if isinstance(request, functions.messages.GetPeerDialogsRequest):
            assert utils.get_peer_id(request.peers[0].peer) == self.chat_id
            dialog = types.Dialog(
                peer=self.peer,
                top_message=max(self.history),
                read_inbox_max_id=self.read_inbox,
                read_outbox_max_id=self.read_outbox,
                unread_count=0,
                unread_mentions_count=0,
                unread_reactions_count=0,
                unread_poll_votes_count=0,
                notify_settings=types.PeerNotifySettings(),
            )
            return SimpleNamespace(dialogs=[dialog])
        if isinstance(request, functions.messages.GetOutboxReadDateRequest):
            assert utils.get_peer_id(request.peer) == self.chat_id
            if self.read_date_error:
                raise self.read_date_error
            return types.OutboxReadDate(date=READ_AT)
        raise AssertionError(f"unexpected request {type(request).__name__}")

    def read_date_calls(self):
        return [
            r for r in self.requests if isinstance(r, functions.messages.GetOutboxReadDateRequest)
        ]


def user():
    return types.User(id=77, access_hash=99, first_name="Ann")


def group():
    return types.Chat(id=10, title="Team", photo=PHOTO, participants_count=3, date=NOW, version=1)


def channel(**flags):
    return types.Channel(id=20, title="News", photo=PHOTO, date=NOW, access_hash=42, **flags)


@pytest.fixture
def serve(monkeypatch):
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS", raising=False)

    def install(server):
        async def resolve(chat_id, client):
            return server.chat

        monkeypatch.setattr(messages, "get_client", lambda account=None: server)
        monkeypatch.setattr(messages, "resolve_entity", resolve)
        monkeypatch.setattr(messages, "ensure_connected", AsyncMock())
        return server

    return install


async def status(server, message_id):
    response = await messages.get_read_status(chat_id=server.chat_id, message_id=message_id)
    try:
        return json.loads(response)
    except json.JSONDecodeError:
        return response


@pytest.mark.asyncio
async def test_private_outgoing_read_reports_read_date(serve):
    server = serve(StatusServer(user(), {5: True, 6: True}, read_outbox=6))

    result = await status(server, 5)

    assert result == {
        "chat_id": server.chat_id,
        "message_id": 5,
        "chat_type": "private",
        "direction": "outgoing",
        "read": True,
        "read_max_id": 6,
        "read_at": READ_AT.isoformat(),
    }
    assert server.read_date_calls()[0].msg_id == 5


@pytest.mark.asyncio
async def test_private_outgoing_unread_skips_read_date(serve):
    server = serve(StatusServer(user(), {5: True, 6: True}, read_outbox=5))

    result = await status(server, 6)

    assert result["read"] is False
    assert result["read_max_id"] == 5
    assert "read_at" not in result
    assert server.read_date_calls() == []


@pytest.mark.asyncio
async def test_hidden_read_date_keeps_read_flag(serve):
    server = serve(StatusServer(user(), {5: True}, read_outbox=5))
    server.read_date_error = RPCError(request=None, message="YOUR_PRIVACY_RESTRICTED", code=403)

    result = await status(server, 5)

    assert result["read"] is True
    assert result["read_at"] is None
    assert "YOUR_PRIVACY_RESTRICTED" in result["read_at_unavailable"]


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [group(), channel(megagroup=True)])
async def test_group_outgoing_read_means_any_member(serve, chat):
    server = serve(StatusServer(chat, {8: True}, read_outbox=8))

    result = await status(server, 8)

    assert result["chat_type"] == "group"
    assert result["read"] is True
    assert "get_message_read_by" in result["note"]
    assert server.read_date_calls() == []


@pytest.mark.asyncio
async def test_incoming_message_reports_own_read_marker(serve):
    server = serve(StatusServer(user(), {3: False, 4: False}, read_inbox=3))

    assert (await status(server, 3))["read"] is True
    result = await status(server, 4)
    assert result["direction"] == "incoming"
    assert result["read"] is False
    assert result["read_max_id"] == 3


@pytest.mark.asyncio
async def test_missing_message(serve):
    server = serve(StatusServer(user(), {5: True}))

    result = await status(server, 404)

    assert "not found" in result
    assert server.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chat, reason",
    [(channel(broadcast=True), "views"), (channel(megagroup=True, forum=True), "forum")],
)
async def test_unsupported_chats(serve, chat, reason):
    server = serve(StatusServer(chat, {1: True}))

    result = await status(server, 1)

    assert reason in result
    assert server.requests == []


def test_tool_is_read_only():
    tool = messages.mcp._tool_manager.get_tool("get_read_status")
    assert tool.annotations.readOnlyHint is True
