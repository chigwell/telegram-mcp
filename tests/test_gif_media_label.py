"""Telegram stores a GIF as an MP4 with both a video and an animated attribute.

Telethon therefore sets msg.video for it as well as msg.gif, and the media label of
every GIF was "video".
"""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.tl import types

from telegram_mcp.tools import messages


def _msg(*attributes, mime_type="video/mp4"):
    document = types.Document(
        id=1234,
        access_hash=1,
        file_reference=b"",
        date=None,
        mime_type=mime_type,
        size=10,
        dc_id=1,
        attributes=list(attributes),
    )
    msg = types.Message(
        id=1,
        peer_id=types.PeerUser(42),
        date=datetime(2026, 12, 10, tzinfo=timezone.utc),
        message="",
        media=types.MessageMediaDocument(document=document),
    )
    msg._sender = SimpleNamespace(first_name="Ann", last_name=None, username=None)
    return msg


def _video(**kwargs):
    return types.DocumentAttributeVideo(duration=3, w=320, h=240, **kwargs)


ANIMATED = types.DocumentAttributeAnimated()


@pytest.mark.parametrize(
    ("msg", "label"),
    [
        (_msg(_video(nosound=True), ANIMATED), "gif"),
        (_msg(ANIMATED, mime_type="image/gif"), "gif"),
        (_msg(_video()), "video"),
        (_msg(_video(nosound=True)), "video"),
        (_msg(_video(round_message=True)), "video_note"),
    ],
    ids=["gif", "gif-file", "video", "silent-video", "video-note"],
)
def test_media_label_of_gifs_and_videos(msg, label):
    assert messages.get_media_label(msg) == label
    assert messages.message_to_dict(msg)["media"] == label
    assert f"📎 {label}" in messages.format_message_line(msg)
