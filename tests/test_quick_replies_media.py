"""get_quick_replies must name the attachment of a quick reply.

A quick reply can be a photo or a file without a caption. It used to be listed with the
text "[empty]" and nothing else, as if the shortcut had no content.
"""

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from telethon.tl import types

from telegram_mcp.tools import quick_replies

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _document(mime_type, *attributes):
    return types.MessageMediaDocument(
        document=types.Document(
            id=7,
            access_hash=1,
            file_reference=b"",
            date=NOW,
            mime_type=mime_type,
            size=10,
            dc_id=1,
            attributes=list(attributes),
        )
    )


PHOTO = types.MessageMediaPhoto(
    photo=types.Photo(id=5, access_hash=1, file_reference=b"", date=NOW, sizes=[], dc_id=1)
)
PDF = _document("application/pdf", types.DocumentAttributeFilename("prices.pdf"))
VOICE = _document("audio/ogg", types.DocumentAttributeAudio(duration=3, voice=True))
LINK_PREVIEW = types.MessageMediaWebPage(
    types.WebPage(id=1, url="https://example.com", display_url="example.com", hash=0)
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, media, expected",
    [
        ("", PHOTO, {"text": "[empty]", "media": "photo"}),
        ("Our prices", PDF, {"text": "Our prices", "media": "document: prices.pdf"}),
        ("", VOICE, {"text": "[empty]", "media": "voice"}),
        ("https://example.com", LINK_PREVIEW, {"text": "https://example.com"}),
        ("Hello", None, {"text": "Hello"}),
    ],
    ids=["photo", "captioned-file", "voice", "link-preview", "text"],
)
async def test_attachment_of_a_quick_reply_is_named(monkeypatch, text, media, expected):
    message = types.Message(
        id=3, peer_id=types.PeerUser(1), date=NOW, message=text, out=True, media=media
    )
    reply = types.QuickReply(shortcut_id=9, shortcut="price", top_message=3, count=1)
    client = AsyncMock(
        return_value=types.messages.QuickReplies(
            quick_replies=[reply], messages=[message], chats=[], users=[]
        )
    )
    monkeypatch.setattr(quick_replies, "get_client", lambda account=None: client)
    monkeypatch.setattr(quick_replies, "ensure_connected", AsyncMock())

    [record] = json.loads(await quick_replies.get_quick_replies())["results"]

    assert record == {
        "shortcut": "price",
        "shortcut_id": 9,
        "count": 1,
        "message_id": 3,
        **expected,
    }
    assert client.await_count == 1
