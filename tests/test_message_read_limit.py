"""Long message bodies survive every read path (issue #452).

`sanitize_user_content` defaults to 4096 characters, which is right for names,
titles and button labels but silently cut the end of long posts: `search_global`,
`list_messages`, `get_history`, `get_pinned_messages` and `format_message` all
used that default for the message body.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

from telethon.tl import types

from sanitize import MESSAGE_BODY_MAX_LENGTH, sanitize_user_content
from telegram_mcp import runtime
from telegram_mcp.tools import messages

DATE = datetime(2026, 12, 7, tzinfo=timezone.utc)
BODY = "a" * 5000


def _msg(text):
    msg = types.Message(id=1, peer_id=types.PeerUser(42), date=DATE, message=text)
    msg._sender = SimpleNamespace(first_name="Ann", last_name=None, username=None)
    return msg


def test_body_limit_is_above_the_generic_default():
    assert MESSAGE_BODY_MAX_LENGTH > 4096


def test_sanitize_still_truncates_at_the_generic_default():
    out = sanitize_user_content("a" * 5000)
    assert out.endswith("... [truncated]")
    assert len(out) == 4096 + len("... [truncated]")


def test_sanitize_keeps_the_whole_body_at_the_body_limit():
    out = sanitize_user_content("a" * 5000, max_length=MESSAGE_BODY_MAX_LENGTH)
    assert out == "a" * 5000


def test_message_to_dict_keeps_the_whole_body():
    text = messages.message_to_dict(_msg(BODY))["text"]
    assert text == BODY


def test_message_line_keeps_the_whole_body():
    line = messages.format_message_line(_msg(BODY))
    assert line.endswith(BODY)


def test_format_message_keeps_the_whole_body():
    assert runtime.format_message(_msg(BODY))["text"] == BODY


def test_a_reply_quote_keeps_the_whole_quoted_body():
    msg = types.Message(
        id=2,
        peer_id=types.PeerUser(42),
        date=DATE,
        message="see above",
        reply_to=types.MessageReplyHeader(
            reply_to_msg_id=1, quote=True, quote_text=BODY
        ),
    )
    msg._sender = SimpleNamespace(first_name="Ann", last_name=None, username=None)
    quote = messages.message_to_dict(msg)["reply_quote"]
    assert quote["text"] == BODY


def test_a_poll_keeps_the_whole_question_and_answers():
    poll = types.MessageMediaPoll(
        poll=types.Poll(
            id=1,
            question=types.TextWithEntities(text=BODY, entities=[]),
            answers=[
                types.PollAnswer(
                    text=types.TextWithEntities(text=BODY, entities=[]), option=b"0"
                )
            ],
            closed=False,
            public_voters=False,
            multiple_choice=False,
            quiz=False,
            hash=0,
        ),
        results=types.PollResults(results=[]),
    )
    msg = types.Message(
        id=3, peer_id=types.PeerUser(42), date=DATE, message="", media=poll
    )
    msg._sender = SimpleNamespace(first_name="Ann", last_name=None, username=None)
    record = messages.message_to_dict(msg)["poll"]
    assert record["question"] == BODY
    assert record["answers"][0] == BODY
