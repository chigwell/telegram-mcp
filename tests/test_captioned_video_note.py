"""A captioned video note keeps its duration in the record (issue: message_to_dict).

`message_to_dict` only built the voice snapshot when the message had no text, so a
video note with a caption lost `duration` - the one piece of voice metadata that is
already on the fetched message and costs nothing.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

from telethon.tl import types

from telegram_mcp import transcription
from telegram_mcp.tools import messages

DATE = datetime(2026, 12, 7, tzinfo=timezone.utc)


def _video_note(caption="", duration=9, *, round_message=True):
    doc = types.Document(
        id=1,
        access_hash=0,
        file_reference=b"",
        date=DATE,
        mime_type="video/mp4",
        size=1,
        dc_id=2,
        attributes=[
            types.DocumentAttributeVideo(
                duration=duration, w=384, h=384, round_message=round_message
            )
        ],
    )
    msg = types.Message(
        id=7,
        peer_id=types.PeerUser(42),
        date=DATE,
        message=caption,
        media=types.MessageMediaDocument(document=doc),
    )
    msg._sender = SimpleNamespace(first_name="Ann", last_name=None, username=None)
    return msg


def test_captioned_video_note_keeps_its_duration():
    record = messages.message_to_dict(_video_note("look at this"))
    assert record["text"] == "look at this"
    assert record["duration"] == 9


def test_video_note_without_a_caption_still_reports_its_duration():
    record = messages.message_to_dict(_video_note(""))
    assert record["duration"] == 9
    assert "text" not in record


def test_a_text_message_has_no_duration():
    msg = types.Message(id=8, peer_id=types.PeerUser(42), date=DATE, message="hello")
    msg._sender = SimpleNamespace(first_name="Ann", last_name=None, username=None)
    assert "duration" not in messages.message_to_dict(msg)


def test_a_captioned_note_does_not_open_the_transcript_cache(monkeypatch):
    """The caption path must stay free: no SQLite connection per listed message."""

    def boom(*args, **kwargs):
        raise AssertionError("caption path opened the transcript cache")

    monkeypatch.setattr(transcription, "get_cached_transcript", boom)
    record = messages.message_to_dict(_video_note("look at this"), chat_id=42)
    assert record["duration"] == 9


def test_a_captioned_standard_video_has_no_voice_duration():
    record = messages.message_to_dict(_video_note("look at this", round_message=False))
    assert record["media"] == "video"
    assert "duration" not in record
