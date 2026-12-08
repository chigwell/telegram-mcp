"""A captioned video note keeps its duration in the line format.

`format_message_line` used the text when there was one, so a video note with a
caption showed only the caption and lost the `voice 0:09` label that the same
message shows without a caption.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

from telethon.tl import types

from telegram_mcp.tools import messages

DATE = datetime(2026, 12, 7, tzinfo=timezone.utc)


def _video_note(caption="", duration=9):
    doc = types.Document(
        id=1,
        access_hash=0,
        file_reference=b"",
        date=DATE,
        mime_type="video/mp4",
        size=1,
        dc_id=2,
        attributes=[
            types.DocumentAttributeVideo(duration=duration, w=384, h=384, round_message=True)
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


def test_captioned_video_note_line_keeps_the_voice_label():
    line = messages.format_message_line(_video_note("look at this"))
    assert "look at this" in line
    assert "voice 0:09" in line


def test_uncaptioned_video_note_line_is_unchanged():
    line = messages.format_message_line(_video_note(""))
    assert line.endswith("Message: voice 0:09")


def test_a_text_message_line_has_no_voice_label():
    msg = types.Message(id=8, peer_id=types.PeerUser(42), date=DATE, message="hello")
    msg._sender = SimpleNamespace(first_name="Ann", last_name=None, username=None)
    assert "voice " not in messages.format_message_line(msg)


def test_captioned_note_line_uses_message_metadata_without_opening_cache(monkeypatch):
    from telegram_mcp import transcription

    def unexpected_lookup(*args, **kwargs):
        raise AssertionError("Rendering a caption must not read the transcript cache")

    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    monkeypatch.setattr(transcription, "get_cached_transcript", unexpected_lookup)

    line = messages.format_message_line(_video_note("look at this"), chat_id=42)
    assert "voice 0:09" in line
    assert line.endswith("Message: look at this")
