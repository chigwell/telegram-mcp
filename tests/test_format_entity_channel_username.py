"""format_entity keeps the public @username of a channel/group.

search_public_chats returns format_entity records. A channel's username is the
handle the search was for, and without it the record cannot be turned back into
a link or a lookup, while user records already carry theirs.
"""

from telethon.tl import types

from telegram_mcp import runtime


def _channel(**overrides):
    fields = dict(
        id=3,
        title="News",
        photo=None,
        date=None,
        creator=False,
        left=False,
        broadcast=True,
        verified=False,
        megagroup=False,
        restricted=False,
        signatures=False,
        min=False,
        scam=False,
        has_link=False,
        has_geo=False,
        slowmode_enabled=False,
        call_active=False,
        call_not_empty=False,
        fake=False,
        gigagroup=False,
        noforwards=False,
        join_to_send=False,
        join_request=False,
        forum=False,
        stories_hidden=False,
        stories_hidden_min=False,
        stories_unavailable=False,
        access_hash=1,
    )
    fields.update(overrides)
    return types.Channel(**fields)


def test_format_entity_keeps_a_channels_username():
    record = runtime.format_entity(_channel(username="news"))

    assert record["username"] == "news"
    assert record["type"] == "channel"


def test_format_entity_omits_a_missing_username():
    assert "username" not in runtime.format_entity(_channel())
