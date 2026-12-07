"""A transcript cache that cannot be opened must not fail a listing (issue #402).

In a read-only container the cache directory cannot be created, and every
listing that happened to include a voice message or a video note failed as a
whole with the tool's generic error. The cache is optional metadata: when it is
unusable the record should still come back, with the transcript marked pending.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.tl import types

from telegram_mcp import transcription
from telegram_mcp.tools import messages

DATE = datetime(2026, 12, 7, tzinfo=timezone.utc)


def _voice_message():
    doc = types.Document(
        id=1,
        access_hash=0,
        file_reference=b"",
        date=DATE,
        mime_type="audio/ogg",
        size=1,
        dc_id=2,
        attributes=[types.DocumentAttributeAudio(duration=13, voice=True)],
    )
    msg = types.Message(
        id=1,
        peer_id=types.PeerUser(42),
        date=DATE,
        message="",
        media=types.MessageMediaDocument(document=doc),
    )
    msg._sender = SimpleNamespace(first_name="Ann", last_name=None, username=None)
    return msg


@pytest.fixture
def read_only_cache(monkeypatch):
    """Every attempt to open the cache fails the way a read-only mount does."""

    def boom():
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(transcription, "cache_dir", boom)
    monkeypatch.setattr(transcription, "_CACHE_WARNED", False)
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "on-demand")
    return boom


def test_voice_attachment_info_survives_an_unusable_cache(read_only_cache):
    with pytest.warns(RuntimeWarning, match="transcript cache is not usable"):
        info = transcription.voice_attachment_info(_voice_message(), 42)
    assert info is not None
    assert info["duration"] == 13
    assert info["transcript"] is None
    assert info["transcript_status"] == "pending"


def test_message_to_dict_still_returns_a_voice_record(read_only_cache):
    record = messages.message_to_dict(_voice_message(), chat_id=42)
    assert record["id"] == 1
    assert record["duration"] == 13
    assert record["transcript_status"] == "pending"


def test_cache_warning_is_emitted_once_per_process(read_only_cache, recwarn):
    transcription.voice_attachment_info(_voice_message(), 42)
    transcription.voice_attachment_info(_voice_message(), 42)
    cache_warnings = [w for w in recwarn if "transcript cache is not usable" in str(w.message)]
    assert len(cache_warnings) == 1
