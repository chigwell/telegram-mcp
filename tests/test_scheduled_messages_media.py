"""get_scheduled_messages must name the attachment of a scheduled message.

send_file and send_album can schedule a file without a caption. The list used to show such
a message as "Text: [empty]" and nothing else, so there was no way to tell what is due.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from telethon.tl import types

from telegram_mcp.tools import messages

DUE = datetime(2099, 5, 1, 12, 0, tzinfo=timezone.utc)


def _document(mime_type, *attributes):
    return types.MessageMediaDocument(
        document=types.Document(
            id=7,
            access_hash=1,
            file_reference=b"",
            date=DUE,
            mime_type=mime_type,
            size=10,
            dc_id=1,
            attributes=list(attributes),
        )
    )


PHOTO = types.MessageMediaPhoto(
    photo=types.Photo(id=5, access_hash=1, file_reference=b"", date=DUE, sizes=[], dc_id=1)
)
PDF = _document("application/pdf", types.DocumentAttributeFilename("plan.pdf"))
VOICE = _document("audio/ogg", types.DocumentAttributeAudio(duration=3, voice=True))
LINK_PREVIEW = types.MessageMediaWebPage(
    types.WebPage(id=1, url="https://example.com", display_url="example.com", hash=0)
)


async def _list(monkeypatch, text, media=None, rich_message=None):
    message = types.Message(
        id=7,
        peer_id=types.PeerUser(22),
        date=DUE,
        message=text,
        out=True,
        media=media,
        rich_message=rich_message,
    )
    client = AsyncMock(return_value=types.messages.Messages([message], [], [], []))
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "ensure_connected", AsyncMock())
    monkeypatch.setattr(
        messages, "resolve_entity", AsyncMock(return_value=types.InputPeerUser(22, 202))
    )
    result = await messages.get_scheduled_messages(22)
    assert client.await_count == 1
    return result.splitlines()[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, media, expected",
    [
        ("", PHOTO, "Text: [empty] | media: photo"),
        ("", PDF, "Text: [empty] | media: document: plan.pdf"),
        ("", VOICE, "Text: [empty] | media: voice"),
        ("The plan", PDF, "Text: The plan | media: document: plan.pdf"),
    ],
)
async def test_scheduled_attachment_is_named(monkeypatch, text, media, expected):
    line = await _list(monkeypatch, text, media)

    assert line == f"ID: 7 | Scheduled: {DUE.isoformat()} | {expected}"


@pytest.mark.asyncio
@pytest.mark.parametrize("media", [None, LINK_PREVIEW], ids=["text", "link"])
async def test_scheduled_text_line_does_not_change(monkeypatch, media):
    line = await _list(monkeypatch, "Hello", media)

    assert line == f"ID: 7 | Scheduled: {DUE.isoformat()} | Text: Hello"


@pytest.mark.asyncio
@pytest.mark.parametrize("text, expected", [("", "Hello rich"), ("Plain", "Plain")])
async def test_scheduled_preview_falls_back_to_rich_blocks(monkeypatch, text, expected):
    rich = types.RichMessage(
        blocks=[types.PageBlockParagraph(text=types.TextPlain(text="Hello rich"))],
        photos=[],
        documents=[],
    )
    line = await _list(monkeypatch, text, rich_message=rich)

    assert line == f"ID: 7 | Scheduled: {DUE.isoformat()} | Text: {expected}"
