"""A malformed duration must not fail the listing that contains the message.

`voice_duration` reads `file.duration` off the already-fetched message and fed
it straight to `int()`. A non-numeric value raised out of `message_to_dict`, so
one bad voice message or video note failed the whole listing - the same blast
radius as the cache failure in #461.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

from telethon.tl import types

from telegram_mcp import transcription
from telegram_mcp.tools import messages

DATE = datetime(2026, 12, 7, tzinfo=timezone.utc)


def _with_duration(value):
    return SimpleNamespace(file=SimpleNamespace(duration=value))


def test_numeric_values_are_unchanged():
    assert transcription.voice_duration(_with_duration(12)) == 12
    assert transcription.voice_duration(_with_duration("12")) == 12
    assert transcription.voice_duration(_with_duration(3.7)) == 3
    assert transcription.voice_duration(_with_duration(0)) == 0


def test_missing_values_are_unknown():
    assert transcription.voice_duration(_with_duration(None)) is None
    assert transcription.voice_duration(SimpleNamespace()) is None


def test_malformed_values_are_unknown_not_fatal():
    assert transcription.voice_duration(_with_duration("abc")) is None
    assert transcription.voice_duration(_with_duration(float("nan"))) is None
    assert transcription.voice_duration(_with_duration(float("inf"))) is None


def test_a_malformed_duration_does_not_break_the_record():
    doc = types.Document(
        id=1,
        access_hash=0,
        file_reference=b"",
        date=DATE,
        mime_type="audio/ogg",
        size=1,
        dc_id=2,
        attributes=[types.DocumentAttributeAudio(duration="abc", voice=True)],
    )
    msg = types.Message(
        id=40,
        peer_id=types.PeerUser(42),
        date=DATE,
        message="",
        media=types.MessageMediaDocument(document=doc),
    )
    msg._sender = SimpleNamespace(first_name="Ann", last_name=None, username=None)

    record = messages.message_to_dict(msg)
    assert record["id"] == 40
    assert "duration" not in record
    assert "voice" in messages.format_message_line(msg)
