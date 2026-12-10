"""rich_message_media resolves a PageBlockDocument attachment.

A block-format post can attach a document (PageBlockDocument.document_id), and
rich_message_media is what message_to_dict and get_media_label read. The block was
not matched, so the post was reported as having no media at all.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

from telethon.tl import types

from telegram_mcp import runtime
from telegram_mcp.tools import messages


def _document(document_id):
    return types.Document(
        id=document_id,
        access_hash=1,
        file_reference=b"",
        date=None,
        mime_type="application/pdf",
        size=12,
        dc_id=2,
        attributes=[],
    )


def _message_with_document():
    document = _document(7001)
    rich = types.RichMessage(
        blocks=[
            types.PageBlockDocument(
                document_id=7001,
                caption=types.PageCaption(text=types.TextEmpty(), credit=types.TextEmpty()),
            )
        ],
        photos=[],
        documents=[document],
    )
    message = types.Message(
        id=1,
        peer_id=types.PeerUser(42),
        date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        message="",
        rich_message=rich,
    )
    message._sender = SimpleNamespace(first_name="Ann", last_name=None, username=None)
    return document, message


def test_rich_message_document_block_is_reported_as_media():
    document, message = _message_with_document()

    assert runtime.rich_message_media(message) == [
        {"type": "document", "id": 7001, "media": document}
    ]
    assert messages.message_to_dict(message)["media"] == "document"
