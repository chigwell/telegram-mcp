"""list_chats can return the same dialog snapshot get_chats does.

get_chats gained an opt-in text-free last-message snapshot (#453). list_chats,
the other dialog listing, did not expose it, so a caller using it had to fall
back to one get_chat per chat.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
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
