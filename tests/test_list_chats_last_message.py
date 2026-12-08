"""list_chats can return the same dialog snapshot get_chats does.

get_chats gained an opt-in text-free last-message snapshot (#453). list_chats,
the other dialog listing, did not expose it, so a caller using it had to fall
back to one get_chat per chat.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.tl import functions, types
from telethon.tl.types import User

from telegram_mcp.tools import chats

DATE = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _Client:
    def __init__(self, dialogs):
        self._dialogs = dialogs

    async def get_dialogs(self, **kwargs):
        return list(self._dialogs)


def _dialog(msg_id=7, out=True):
    entity = User(id=42, first_name="Alice", access_hash=42, phone=None, username=None)
    msg = SimpleNamespace(id=msg_id, date=DATE, out=out, message="secret text")
    return SimpleNamespace(
        entity=entity,
        message=msg,
        unread_count=0,
        dialog=None,
        archived=False,
        unread_mentions_count=0,
    )


async def _connected(cl=None):
    return None


@pytest.fixture
def client(monkeypatch):
    fake = _Client([_dialog()])
    monkeypatch.setattr(chats, "get_client", lambda account=None: fake)
    monkeypatch.setattr(chats, "ensure_connected", _connected)
    monkeypatch.setattr(chats, "is_chat_blocklist_enabled", lambda: False)
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)
    return fake


@pytest.mark.asyncio
async def test_opt_in_adds_the_snapshot_without_message_text(client):
    data = json.loads(await chats.list_chats(include_last_message=True))
    record = data["results"][0]
    assert record["last_message"] == {
        "id": 7,
        "date": "2026-01-01T00:00:00Z",
        "out": True,
    }
    assert "secret text" not in json.dumps(record)


@pytest.mark.asyncio
async def test_opt_out_keeps_the_legacy_shape(client):
    data = json.loads(await chats.list_chats())
    assert "last_message" not in data["results"][0]


@pytest.mark.asyncio
async def test_positional_account_keeps_its_original_slot(client, monkeypatch):
    accounts = []

    def get_client(account=None):
        accounts.append(account)
        return client

    monkeypatch.setattr(chats, "get_client", get_client)
    data = json.loads(await chats.list_chats(None, 20, False, False, None, False, "work"))
    assert accounts == ["work"]
    assert "last_message" not in data["results"][0]


@pytest.mark.asyncio
async def test_list_chats_keeps_a_valid_allowed_top_when_another_is_empty(client, monkeypatch):
    entity = types.Channel(
        id=42, title="Forum", photo=types.ChatPhotoEmpty(), date=DATE, forum=True, megagroup=True
    )
    dialog = client._dialogs[0]
    dialog.entity = entity
    dialog.message.id = 999
    top = types.Message(
        id=70,
        peer_id=types.PeerChannel(42),
        date=DATE,
        reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=7),
        message="allowed topic text",
    )

    class ForumClient(_Client):
        async def __call__(self, request):
            assert isinstance(request, functions.messages.GetForumTopicsByIDRequest)
            assert request.topics == [1, 7]
            return SimpleNamespace(
                topics=[
                    SimpleNamespace(id=1, top_message=60),
                    SimpleNamespace(id=7, top_message=70),
                ],
                messages=[types.MessageEmpty(id=60, peer_id=types.PeerChannel(42)), top],
            )

    monkeypatch.setattr(chats, "get_client", lambda account=None: ForumClient([dialog]))
    monkeypatch.setenv(
        "TELEGRAM_ALLOWED_CHAT_IDS",
        f"{chats.get_marked_id(entity)}:1," f"{chats.get_marked_id(entity)}:7",
    )

    data = json.loads(await chats.list_chats(include_last_message=True))
    assert data["results"][0]["last_message"]["id"] == 70
    assert "allowed topic text" not in json.dumps(data)
