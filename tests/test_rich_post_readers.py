"""Rich (block-format) posts in get_last_interaction, get_quick_replies and wait_for_chat_message.

Such a post leaves Message.message empty and keeps its words in rich_message, so
a reader that only looks at .message reports the whole post as "[empty]".
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.tl import types

from telegram_mcp.tools import contacts, events, quick_replies

NOW = datetime(2026, 12, 31, tzinfo=timezone.utc)
ALICE = types.User(id=501, first_name="Alice", access_hash=1)
# Longer than the generic 4096 limit of the sanitizer.
LONG = "word " * 1200


def _message(text="", paragraphs=()):
    rich = None
    if paragraphs:
        blocks = [types.PageBlockParagraph(text=types.TextPlain(text=p)) for p in paragraphs]
        rich = types.RichMessage(blocks=blocks, photos=[], documents=[])
    return types.Message(
        id=7, peer_id=types.PeerUser(ALICE.id), date=NOW, message=text, rich_message=rich
    )


async def _last_interaction(monkeypatch, message):
    client = AsyncMock()
    client.get_messages.return_value = [message]
    monkeypatch.setattr(contacts, "get_client", lambda account=None: client)
    monkeypatch.setattr(contacts, "resolve_entity", AsyncMock(return_value=ALICE))

    result = json.loads(await contacts.get_last_interaction(ALICE.id, account="default"))

    return result["results"][0]["text"]


async def _quick_reply(monkeypatch, message):
    reply = types.QuickReply(shortcut_id=9, shortcut="notes", top_message=message.id, count=1)
    client = AsyncMock(
        return_value=types.messages.QuickReplies(
            quick_replies=[reply], messages=[message], chats=[], users=[]
        )
    )
    monkeypatch.setattr(quick_replies, "get_client", lambda account=None: client)
    monkeypatch.setattr(quick_replies, "ensure_connected", AsyncMock())

    result = json.loads(await quick_replies.get_quick_replies(account="default"))

    return result["results"][0]["text"]


async def _chat_message(monkeypatch, message):
    client = object()
    monkeypatch.setattr(events, "_pending_group_msgs", {})
    monkeypatch.setattr(events, "_activity_event", None)
    monkeypatch.setattr(events, "clients", {"default": client})
    monkeypatch.setattr(events, "get_client", lambda account=None: client)
    monkeypatch.setattr(events, "_wait_target", AsyncMock(return_value=-100))
    event = SimpleNamespace(
        is_private=False,
        chat_id=-100,
        message=message,
        get_sender=AsyncMock(return_value=ALICE),
    )
    await events._on_new_incoming(event, "default")

    hit = json.loads(await events.wait_for_chat_message(-100, timeout=0, account="default"))

    return hit["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_last_interaction, _quick_reply, _chat_message])
@pytest.mark.parametrize(
    "text, paragraphs, expected",
    [
        ("", ["Release notes", "Ship it."], "Release notes\n\nShip it."),
        ("Plain", ["Release notes"], "Plain"),
        ("", [], "[empty]"),
    ],
    ids=["rich", "plain-wins", "nothing"],
)
async def test_text_of_a_rich_post(monkeypatch, read, text, paragraphs, expected):
    assert await read(monkeypatch, _message(text, paragraphs)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_last_interaction, _quick_reply])
async def test_long_rich_post_is_not_cut(monkeypatch, read):
    assert await read(monkeypatch, _message(paragraphs=[LONG])) == LONG.strip()
