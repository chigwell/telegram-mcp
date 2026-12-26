"""get_pinned_messages must return every pinned message, not just the newest one."""

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient, functions, types
from telethon.sessions import StringSession

from telegram_mcp.tools import contacts, messages

NOW = datetime(2026, 10, 16, 9, 0, tzinfo=timezone.utc)
CHANNEL = types.Channel(
    id=1777000000,
    title="Team",
    photo=types.ChatPhotoEmpty(),
    date=NOW,
    megagroup=True,
    access_hash=42,
)
ALICE = types.User(id=501, first_name="Alice", access_hash=1)


class PinnedServer(TelegramClient):
    """A real Telethon client whose chat has three pinned messages."""

    def __init__(self):
        super().__init__(StringSession(), 12345, "dummy_hash")
        self.limits = []
        self.pinned = [
            types.Message(
                id=i,
                peer_id=types.PeerChannel(CHANNEL.id),
                from_id=types.PeerUser(ALICE.id),
                date=NOW,
                message=text,
                pinned=True,
            )
            for i, text in [(30, "Rules"), (20, "Deadline"), (10, "Docs")]
        ]

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        assert isinstance(request, functions.messages.SearchRequest)
        self.limits.append(request.limit)
        found = self.pinned[: request.limit]
        return types.messages.ChannelMessages(
            pts=1,
            count=len(self.pinned),
            messages=found,
            topics=[],
            chats=[CHANNEL],
            users=[ALICE],
        )


@pytest.mark.asyncio
async def test_get_pinned_messages_returns_all_pinned_messages(monkeypatch):
    client = PinnedServer()

    async def resolve(chat_id, cl=None):
        return CHANNEL

    async def connected(cl=None):
        return None

    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", resolve)
    monkeypatch.setattr(messages, "ensure_connected", connected)

    result = json.loads(await messages.get_pinned_messages(chat_id=-1001777000000))

    assert [m["id"] for m in result["results"]] == [30, 20, 10]
    assert client.limits == [100]


def _document(file_name):
    return types.MessageMediaDocument(
        document=types.Document(
            id=7,
            access_hash=1,
            file_reference=b"",
            date=NOW,
            mime_type="application/pdf",
            size=10,
            dc_id=1,
            attributes=[types.DocumentAttributeFilename(file_name)],
        )
    )


@pytest.mark.asyncio
async def test_a_pinned_file_without_a_caption_is_not_an_empty_message(monkeypatch):
    client = PinnedServer()
    client.pinned[0].message = ""
    client.pinned[0].media = _document("plan.pdf")
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", AsyncMock(return_value=CHANNEL))

    result = json.loads(await messages.get_pinned_messages(chat_id=-1001777000000))

    assert [m.get("media") for m in result["results"]] == ["document: plan.pdf", None, None]


@pytest.mark.asyncio
@pytest.mark.parametrize("structured", [False, True])
async def test_pinned_document_keeps_media_and_opt_in_caption_formatting(monkeypatch, structured):
    client = PinnedServer()
    client.pinned[0].message = "a\u200bb"
    client.pinned[0].entities = [types.MessageEntityItalic(0, 3)]
    client.pinned[0].media = _document("plan.pdf")
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    if structured:
        monkeypatch.setenv("TELEGRAM_STRUCTURED_FORMATTING", "1")
    else:
        monkeypatch.delenv("TELEGRAM_STRUCTURED_FORMATTING", raising=False)
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", AsyncMock(return_value=CHANNEL))

    result = json.loads(await messages.get_pinned_messages(chat_id=-1001777000000))
    record = result["results"][0]
    assert record["media"] == "document: plan.pdf"
    assert record["text"] == "ab"
    if structured:
        assert record["caption_entities"] == [{"type": "italic", "offset": 0, "length": 2}]
        assert record["formatting_incomplete"] is True
        assert "entity_partially_sanitized" in record["formatting_incomplete_reasons"]
    else:
        assert "caption_entities" not in record
        assert "formatting_incomplete" not in record


@pytest.mark.asyncio
async def test_last_interaction_names_the_media(monkeypatch):
    user = types.PeerUser(ALICE.id)
    client = AsyncMock()
    client.get_messages.return_value = [
        types.Message(id=2, peer_id=user, date=NOW, message="", media=_document("cv.pdf")),
        types.Message(id=1, peer_id=user, date=NOW, message="hi"),
    ]
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.setattr(contacts, "get_client", lambda account=None: client)
    monkeypatch.setattr(contacts, "resolve_entity", AsyncMock(return_value=ALICE))

    result = json.loads(await contacts.get_last_interaction(ALICE.id, account="default"))

    assert [m.get("media") for m in result["results"]] == ["document: cv.pdf", None]
