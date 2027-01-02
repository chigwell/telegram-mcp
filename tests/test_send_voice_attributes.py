"""send_voice states the length and waveform of the note, so it does not show as 0:00."""

import shutil
import subprocess

import pytest
from telethon import utils

from telegram_mcp import video
from telegram_mcp.tools import media


async def _sent_attributes(path, monkeypatch):
    sent = {}

    class Client:
        async def send_file(self, entity, file, **kwargs):
            sent.update(kwargs)

    async def readable(raw_path, ctx, tool_name):
        return path, None

    async def resolve(chat_id, client):
        return "entity"

    monkeypatch.setattr(media, "get_client", lambda account=None: Client())
    monkeypatch.setattr(media, "resolve_entity", resolve)
    monkeypatch.setattr(media, "_resolve_readable_file_path", readable)

    result = await media.send_voice(chat_id=101, file_path=str(path))

    assert result.startswith("Voice message sent to chat 101")
    assert sent["voice_note"] is True
    return sent["attributes"]


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg"
)
async def test_length_and_waveform_come_from_the_sound(tmp_path, monkeypatch):
    # Two silent seconds, then one second of tone.
    path = tmp_path / "note.ogg"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3"]
        + ["-af", "volume=0:enable='lt(t,2)'", str(path)],
        check=True,
    )

    [audio] = await _sent_attributes(path, monkeypatch)

    assert audio.voice is True
    assert audio.duration == 3
    bars = utils.decode_waveform(audio.waveform)
    assert max(bars[:60]) <= 1
    assert max(bars[70:95]) >= 25


@pytest.mark.asyncio
async def test_a_file_ffmpeg_cannot_read_is_still_sent(tmp_path, monkeypatch):
    path = tmp_path / "note.ogg"
    path.write_bytes(b"OggS")

    assert await _sent_attributes(path, monkeypatch) is None


@pytest.mark.asyncio
async def test_without_ffmpeg_the_note_is_still_sent(tmp_path, monkeypatch):
    path = tmp_path / "note.ogg"
    path.write_bytes(b"OggS")
    monkeypatch.setattr(video.shutil, "which", lambda name: None)

    assert await _sent_attributes(path, monkeypatch) is None
