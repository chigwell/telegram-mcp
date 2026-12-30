"""get_chat's last_message must name an attachment or a service action.

A photo, voice message or file sent without a caption, and a service message such as
"joined the group", have no text. get_chat showed them as "[empty]" and nothing else.
"""

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from telethon.tl import types

from telegram_mcp.tools import chats

DATE = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


def _photo():
    return types.Photo(id=5, access_hash=1, file_reference=b"", date=DATE, sizes=[], dc_id=1)


def _document(mime_type, *attributes):
    return types.MessageMediaDocument(
        document=types.Document(
            id=7,
            access_hash=1,
            file_reference=b"",
            date=DATE,
            mime_type=mime_type,
            size=10,
            dc_id=1,
            attributes=list(attributes),
        )
    )


def _message(text="", media=None):
    return types.Message(id=11, peer_id=types.PeerUser(22), date=DATE, message=text, media=media)


def _service(action):
    return types.MessageService(id=11, peer_id=types.PeerChat(22), date=DATE, action=action)


PHOTO = types.MessageMediaPhoto(photo=_photo())
PDF = _document("application/pdf", types.DocumentAttributeFilename("plan.pdf"))
VOICE = _document("audio/ogg", types.DocumentAttributeAudio(duration=3, voice=True))
LINK_PREVIEW = types.MessageMediaWebPage(
    types.WebPage(id=1, url="https://example.com", display_url="example.com", hash=0)
)


async def _last_message(monkeypatch, message):
    entity = types.User(id=22, access_hash=2, first_name="Ann")
    client = AsyncMock()
    client.return_value.dialogs = []
    client.get_messages.return_value = [message]
    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", AsyncMock(return_value=entity))

    record = json.loads(await chats.get_chat(chat_id=22))["last_message"]
    assert record.pop("sender") == "Unknown"
    assert record.pop("date") == DATE.isoformat()
    return record


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message, expected",
    [
        (_message(media=PHOTO), {"text": "[empty]", "media": "photo"}),
        (_message(media=VOICE), {"text": "[empty]", "media": "voice"}),
        (_message("The plan", PDF), {"text": "The plan", "media": "document: plan.pdf"}),
        (
            _service(types.MessageActionChatAddUser(users=[33])),
            {"text": "[empty]", "action": "MessageActionChatAddUser"},
        ),
        # Telethon exposes the new avatar as the message's photo; the action says so.
        (
            _service(types.MessageActionChatEditPhoto(photo=_photo())),
            {"text": "[empty]", "media": "photo", "action": "MessageActionChatEditPhoto"},
        ),
    ],
)
async def test_get_chat_says_what_a_last_message_without_text_is(monkeypatch, message, expected):
    assert await _last_message(monkeypatch, message) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("media", [None, LINK_PREVIEW])
async def test_get_chat_adds_nothing_to_a_text_message(monkeypatch, media):
    assert await _last_message(monkeypatch, _message("hello", media)) == {"text": "hello"}
