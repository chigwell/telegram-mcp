"""The line format joins fields with " | ", so a tab in the text breaks it.

`format_message_line` already escaped `\\n`; `\\t` survived, so a message that
contains a tab produced a line whose field layout no longer matches the format.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

from telethon.tl import types

from telegram_mcp.tools import messages

DATE = datetime(2026, 12, 7, tzinfo=timezone.utc)


def _msg(text):
    msg = types.Message(id=30, peer_id=types.PeerUser(42), date=DATE, message=text)
    msg._sender = SimpleNamespace(first_name="Ann", last_name=None, username=None)
    return msg


def test_a_tab_in_the_body_is_escaped():
    line = messages.format_message_line(_msg("field1\tfield2"))
    assert "\t" not in line
    assert line.endswith("Message: field1\\tfield2")


def test_a_newline_in_the_body_is_still_escaped():
    line = messages.format_message_line(_msg("line1\nline2"))
    assert "\n" not in line
    assert line.endswith("Message: line1\\nline2")


def test_both_controls_in_one_message():
    line = messages.format_message_line(_msg("a\tb\nc"))
    assert "\t" not in line and "\n" not in line
    assert line.endswith("Message: a\\tb\\nc")


def test_quote_preview_keeps_the_message_on_one_line():
    msg = _msg("reply")
    msg.reply_to = types.MessageReplyHeader(quote=True, quote_text="first\tsecond\nthird")

    line = messages.format_message_line(msg)
    assert "\t" not in line and "\n" not in line
    assert 'quoting "first second third"' in line


def test_cached_transcript_keeps_the_message_on_one_line(monkeypatch):
    monkeypatch.setattr(
        messages.transcription,
        "voice_attachment_info",
        lambda *_: {
            "duration": 5,
            "transcript_status": "ready",
            "transcript_source": "whisper",
            "transcript": "first\tsecond\nthird",
        },
    )

    line = messages.format_message_line(_msg(""))
    assert "\t" not in line and "\n" not in line
    assert line.endswith(r"first\tsecond\nthird")
