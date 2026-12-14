"""Dialog change detection must not fetch histories or expose message text."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.tl.types import User

from telegram_mcp.tools import chats


@pytest.fixture(autouse=True)
def local_metadata(monkeypatch):
    monkeypatch.setenv("TELEGRAM_DIALOG_METADATA", "1")


@pytest.mark.asyncio
@pytest.mark.parametrize("out", [False, True])
@pytest.mark.parametrize("edited", [False, True])
async def test_dialog_head_without_history_calls(monkeypatch, out, edited):
    date = datetime(2026, 10, 28, tzinfo=timezone.utc)
    edit_date = datetime(2026, 10, 28, 0, 1, tzinfo=timezone.utc) if edited else None
    message = SimpleNamespace(
        id=42,
        date=date,
        edit_date=edit_date,
        out=out,
        sender_id=7,
        message="Private message body must not be returned",
    )
    dialog = SimpleNamespace(
        entity=User(id=7, first_name="Customer", bot=False),
        message=message,
        unread_count=0,
        archived=True,
        dialog=SimpleNamespace(pinned=True),
    )
    client = SimpleNamespace(get_dialogs=AsyncMock(return_value=[dialog]))
    monkeypatch.setattr(chats, "get_client", lambda account: client)
    monkeypatch.setattr(chats, "ensure_connected", AsyncMock())
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)

    payload = json.loads(await chats.list_chats(account="support", limit=30))
    record = payload["results"][0]

    assert record["last_message"] == {
        "id": 42,
        "date": date.isoformat(),
        "edit_date": edit_date.isoformat() if edit_date else None,
        "out": out,
        "sender_id": 7,
    }
    assert record["unread"] == 0
    assert record["archived"] is True
    assert record["pinned"] is True
    assert record["is_bot"] is False
    assert "Private message" not in json.dumps(payload)
    client.get_dialogs.assert_awaited_once_with(limit=30, archived=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [None, SimpleNamespace(id=1)])
async def test_missing_dialog_message_fields(monkeypatch, message):
    dialog = SimpleNamespace(entity=User(id=7, first_name="Bot", bot=True), message=message)
    client = SimpleNamespace(get_dialogs=AsyncMock(return_value=[dialog]))
    monkeypatch.setattr(chats, "get_client", lambda account: client)
    monkeypatch.setattr(chats, "ensure_connected", AsyncMock())
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)

    record = json.loads(await chats.list_chats(account="support"))["results"][0]

    assert record["pinned"] is False
    assert record["is_bot"] is True
    assert record["last_message"] == (
        None
        if message is None
        else {"id": 1, "date": None, "edit_date": None, "out": False, "sender_id": None}
    )


@pytest.mark.asyncio
async def test_local_metadata_respects_opt_out_and_restricted_topics(monkeypatch):
    user = User(id=7, first_name="Customer")
    message = SimpleNamespace(id=42, date=datetime(2026, 1, 1, tzinfo=timezone.utc), out=True)
    dialog = SimpleNamespace(entity=user, message=message)
    client = SimpleNamespace(get_dialogs=AsyncMock(return_value=[dialog]))
    monkeypatch.setattr(chats, "get_client", lambda account: client)
    monkeypatch.setattr(chats, "ensure_connected", AsyncMock())
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)

    async def record(**kwargs):
        return json.loads(await chats.list_chats(account="sample", **kwargs))["results"][0]

    assert "last_message" not in await record(include_last_message=False)
    assert (await record(include_last_message=True))["last_message"] == {
        "id": 42,
        "date": "2026-01-01T00:00:00Z",
        "out": True,
    }
    monkeypatch.setattr(chats, "get_allowed_topics", lambda *args: {99})
    assert "last_message" not in await record()
    assert "last_message" not in await record(include_last_message=True)
