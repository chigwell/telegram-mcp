"""get_chat's last_message text uses the message-body limit, not 4096.

The dialog listing exposes the last message as a preview inside a record. It is
still a message body, and it was the one body call site left on the generic
default.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from telegram_mcp.tools import chats

DATE = datetime(2026, 12, 7, tzinfo=timezone.utc)
BODY = "m" * 5000


class _Client:
    async def get_input_entity(self, entity):
        return object()

    async def __call__(self, request, *args, **kwargs):
        return SimpleNamespace(dialogs=[SimpleNamespace(unread_count=0, folder_id=0)])

    async def get_messages(self, entity, limit=1, **kwargs):
        msg = SimpleNamespace(
            id=11,
            date=DATE,
            message=BODY,
            sender=SimpleNamespace(first_name="Ann", last_name=None, username=None),
        )
        return [msg]


@pytest.mark.asyncio
async def test_get_chat_last_message_keeps_the_whole_body(monkeypatch):
    entity = SimpleNamespace(id=42, title="Chat", username=None, first_name=None)

    async def _connected(cl):
        return None

    async def _resolve(cid, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: _Client())
    monkeypatch.setattr(chats, "ensure_connected", _connected)
    monkeypatch.setattr(chats, "resolve_entity", _resolve)
    monkeypatch.setattr(chats, "get_marked_id", lambda e: 42)
    monkeypatch.setattr(chats, "get_entity_type", lambda e: "User")
    monkeypatch.setattr(chats, "get_allowed_topics", lambda cid, e: None)
    monkeypatch.setattr(chats, "in_allowed_topics", lambda msg, topics: True)
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)
    monkeypatch.setattr(chats, "is_chat_blocklist_enabled", lambda: False)
    monkeypatch.setattr(chats, "is_chat_allowed", lambda cid, e: True)

    import json

    data = json.loads(await chats.get_chat(chat_id=42, account=None))
    record = data.get("metadata") or data
    assert record["last_message"]["text"] == BODY
