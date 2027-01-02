"""get_messages lines show quotes, blocks, buttons and link cards, not only the words.

The line held the plain text alone, so a post with two quotes read back as a post
without any, and a button was only counted.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.tl import types

from telegram_mcp.keyboards import keyboard_of
from telegram_mcp.tools import messages

DATE = datetime(2026, 12, 30, tzinfo=timezone.utc)


def _msg(text="", **fields):
    msg = types.Message(id=1, peer_id=types.PeerUser(42), date=DATE, message=text, **fields)
    msg._sender = SimpleNamespace(first_name="Ann", last_name=None, username=None)
    return msg


def _part(msg, name):
    line = messages.format_message_line(msg)
    assert line.count("\n") == 0
    _, found, rest = line.partition(f" | {name}: ")
    return json.JSONDecoder().raw_decode(rest)[0] if found else None


def _plain(text):
    return types.TextPlain(text=text)


def test_adjacent_quotes_stay_two_and_offsets_are_utf16():
    msg = _msg(
        "\U0001f600 one\ntwo",
        entities=[
            types.MessageEntityBlockquote(offset=3, length=3),
            types.MessageEntityBlockquote(offset=7, length=3, collapsed=True),
            types.MessageEntityBold(offset=7, length=3),
        ],
    )
    assert _part(msg, "formatting") == [
        {"type": "blockquote", "text": "one"},
        {"type": "blockquote", "text": "two", "collapsed": True},
        {"type": "bold", "text": "two"},
    ]


def test_long_formatted_text_is_shortened():
    msg = _msg("a" * 500, entities=[types.MessageEntityPre(offset=0, length=500, language="py")])
    (item,) = _part(msg, "formatting")
    assert item["type"] == "pre"
    assert len(item["text"]) < 70


def test_plain_message_and_links_add_no_formatting():
    assert _part(_msg("hello"), "formatting") is None
    link = types.MessageEntityTextUrl(offset=0, length=5, url="https://example.com")
    assert _part(_msg("hello", entities=[link]), "formatting") is None


def test_blocks_of_a_rich_post_are_listed_outer_first():
    button = types.PageButton(
        text=_plain("Open"), type=types.InlineButtonTypeUrl(url="https://example.com")
    )
    msg = _msg()
    msg.rich_message = types.RichMessage(
        blocks=[
            types.PageBlockBlockquote(
                text=types.TextBold(text=_plain("note")), caption=types.TextEmpty()
            ),
            types.PageBlockDivider(),
            types.PageBlockParagraph(text=_plain("words")),
            types.PageBlockButtonRow(buttons=[button]),
        ],
        photos=[],
        documents=[],
    )
    items = _part(msg, "formatting")
    assert items[:3] == [
        {"type": "blockquote", "text": "note"},
        {"type": "bold", "text": "note"},
        {"type": "divider"},
    ]
    assert items[-1] == {
        "type": "button",
        "text": "Open",
        "kind": "url",
        "url": "https://example.com",
    }
    assert messages.message_to_dict(msg)["rich_formatting"] == items


def test_an_unknown_button_in_a_rich_post_is_still_a_button():
    button = types.PageButton(text=_plain("New"), type=SimpleNamespace())
    msg = _msg()
    msg.rich_message = types.RichMessage(
        blocks=[types.PageBlockButtonRow(buttons=[button])], photos=[], documents=[]
    )
    assert _part(msg, "formatting")[-1] == {"type": "button", "text": "New", "kind": "unknown"}


def test_each_button_says_what_it_does():
    def button(text, button_type):
        return types.KeyboardInlineButton(text=text, type=button_type)

    markup = types.ReplyInlineMarkup(
        rows=[
            types.KeyboardInlineButtonRow(
                buttons=[
                    button("Site", types.InlineButtonTypeUrl(url="https://example.com")),
                    button("Copy", types.InlineButtonTypeCopy(copy_text="id-1")),
                ]
            ),
            types.KeyboardInlineButtonRow(
                buttons=[button("Go", types.InlineButtonTypeCallback(data=b"secret"))]
            ),
        ]
    )
    msg = _msg("menu", reply_markup=markup)
    assert _part(msg, "button_rows") == [
        [
            {"text": "Site", "kind": "url", "url": "https://example.com"},
            {"text": "Copy", "kind": "copy", "copy_text": "id-1"},
        ],
        [{"text": "Go", "kind": "callback"}],
    ]
    assert "secret" not in messages.format_message_line(msg)


def _card_and_button(url):
    page = types.WebPage(id=1, url=url, display_url="example.com", hash=0)
    button = types.KeyboardInlineButton(text="Site", type=types.InlineButtonTypeUrl(url=url))
    msg = _msg(
        "menu",
        media=types.MessageMediaWebPage(webpage=page),
        reply_markup=types.ReplyInlineMarkup(rows=[types.KeyboardInlineButtonRow([button])]),
    )
    record = messages.message_to_dict(msg)
    return [
        _part(msg, "web_preview"),
        _part(msg, "button_rows")[0][0],
        record["web_preview"],
        keyboard_of(msg).buttons[0].record(),
    ]


def test_a_long_signed_url_is_returned_exactly():
    url = "https://files.example.com/a.mp4?X-Signature=" + "0123456789abcdef" * 300 + "&end=1"
    for shown in _card_and_button(url):
        assert shown["url"] == url


@pytest.mark.parametrize(
    "url", ["https://example.com/\u202ea\u200b", "https://example.com/?s=" + "a" * 20000]
)
def test_a_url_that_cannot_be_returned_exactly_is_marked(url):
    for shown in _card_and_button(url):
        assert "url" not in shown
        assert shown["url_omitted"]


def test_link_card_says_whether_it_has_a_picture():
    def card(**fields):
        page = types.WebPage(
            id=1,
            url="https://example.com",
            display_url="example.com",
            hash=0,
            title="Hi",
            **fields,
        )
        return _msg(
            "https://example.com",
            media=types.MessageMediaWebPage(webpage=page, force_large_media=True),
            invert_media=True,
        )

    base = {
        "url": "https://example.com",
        "title": "Hi",
        "image_size": "large",
        "above_text": True,
    }
    assert _part(card(), "web_preview") == base
    assert _part(card(photo=types.PhotoEmpty(id=5)), "web_preview") == {**base, "image": "photo"}
