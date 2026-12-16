"""get_chat's last_message text falls back to the rich page blocks.

A channel posting in block format leaves Message.message empty and keeps the
words in rich_message. The dialog preview read only .message, so a channel
whose newest post is rich reported "[empty]" while list_messages showed the
post text.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.tl import types

from telegram_mcp.tools import chats

DATE = datetime(2026, 12, 7, tzinfo=timezone.utc)


class _Client:
    async def get_input_entity(self, entity):
        return object()

    async def get_participants(self, entity, limit=0):
        return SimpleNamespace(total=3)

    async def __call__(self, request, *args, **kwargs):
        return SimpleNamespace(dialogs=[SimpleNamespace(unread_count=0, folder_id=0)])

    async def get_messages(self, entity, limit=1, **kwargs):
        msg = SimpleNamespace(
            id=11,
            date=DATE,
            message="",
            rich_message=SimpleNamespace(
                blocks=[types.PageBlockParagraph(text=types.TextPlain(text="hello rich"))]
            ),
            sender=SimpleNamespace(first_name="Ann", last_name=None, username=None),
        )
        return [msg]


@pytest.mark.asyncio
async def test_get_chat_reads_the_last_message_text_from_rich_blocks(monkeypatch):
    entity = SimpleNamespace(id=42, title="Channel", username=None, first_name=None, photo=None)

    async def _resolve(cid, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: _Client())
    monkeypatch.setattr(chats, "resolve_entity", _resolve)
    monkeypatch.setattr(chats, "get_marked_id", lambda e: 42)
    monkeypatch.setattr(chats, "get_entity_type", lambda e: "channel")
    monkeypatch.setattr(chats, "get_allowed_topics", lambda cid, e: None)
    monkeypatch.setattr(chats, "in_allowed_topics", lambda msg, topics: True)
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)
    monkeypatch.setattr(chats, "is_chat_blocklist_enabled", lambda: False)
    monkeypatch.setattr(chats, "is_chat_allowed", lambda cid, e: True)

    data = json.loads(await chats.get_chat(chat_id=42, account=None))
    record = data.get("metadata") or data

    assert record["last_message"]["text"] == "hello rich"
