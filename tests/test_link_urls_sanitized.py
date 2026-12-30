"""`link_urls` carried the raw targets while `links` carried sanitized ones.

`links` comes from `get_link_metadata`, which sanitizes each URL. `link_urls` adds
the targets of block-format posts that entities never reach, and copied every value
verbatim, so one record held the same URL clean in one field and with invisible
characters in the other. Both sources now go through the same sanitizer.
"""

from types import SimpleNamespace

from telegram_mcp import runtime
from telegram_mcp.tools import messages

types = runtime.types
DIRTY = "https://x.example/​p‮"
CLEAN = "https://x.example/p"


def _msg(entities=None, rich_message=None):
    return SimpleNamespace(
        id=1,
        sender=None,
        sender_id=42,
        date="2026-12-10",
        message="see here",
        reply_to=None,
        entities=entities,
        rich_message=rich_message,
    )


def _rich_link(url):
    anchor = types.TextUrl(text=types.TextPlain(text="here"), url=url, webpage_id=0)
    return types.RichMessage(
        blocks=[types.PageBlockParagraph(text=anchor)], photos=[], documents=[]
    )


def test_an_entity_url_is_sanitized():
    msg = _msg(entities=[types.MessageEntityTextUrl(offset=0, length=3, url=DIRTY)])
    assert messages._link_urls(msg) == [CLEAN]


def test_a_rich_block_url_is_sanitized():
    assert messages._link_urls(_msg(rich_message=_rich_link(DIRTY))) == [CLEAN]


def test_a_dirty_and_a_clean_copy_of_one_url_are_reported_once():
    msg = _msg(
        entities=[types.MessageEntityTextUrl(offset=0, length=3, url=CLEAN)],
        rich_message=_rich_link(DIRTY),
    )
    assert messages._link_urls(msg) == [CLEAN]


def test_a_plain_url_is_untouched():
    msg = _msg(entities=[types.MessageEntityTextUrl(offset=0, length=3, url=CLEAN)])
    assert messages._link_urls(msg) == [CLEAN]


def test_a_long_signed_url_is_returned_whole():
    url = "https://files.example.com/a.mp4?X-Signature=" + "0123456789abcdef" * 300 + "&end=1"
    msg = _msg(entities=[types.MessageEntityTextUrl(offset=0, length=3, url=url)])
    assert runtime.get_link_metadata(msg) == {"links": [{"text": "see", "url": url}]}
    assert messages._link_urls(msg) == [url]
    assert messages._link_urls(_msg(rich_message=_rich_link(url))) == [url]
