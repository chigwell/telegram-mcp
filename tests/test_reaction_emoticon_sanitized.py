"""The emoticon of a reaction was the one Telegram string in get_message_reactions
that skipped the sanitizer.

Telegram limits which emoticons it accepts, so this is defence in depth: the value
now goes through the same call as a custom emoji alt, which strips controls and
invisible characters and keeps a composite emoji whole.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.tl import functions
from telethon.tl.types import PeerUser, ReactionEmoji

from telegram_mcp.tools import messages


class _Client:
    def __init__(self, emoticon):
        self.message = SimpleNamespace(
            reactions=SimpleNamespace(results=[SimpleNamespace(count=1)])
        )
        self.reactions = [
            SimpleNamespace(
                peer_id=PeerUser(user_id=7),
                reaction=ReactionEmoji(emoticon=emoticon),
                date=datetime(2026, 12, 10, tzinfo=timezone.utc),
            )
        ]

    async def get_messages(self, peer, ids):
        return self.message

    async def __call__(self, request):
        if isinstance(request, functions.messages.GetMessageReactionsListRequest):
            return SimpleNamespace(reactions=self.reactions)
        return SimpleNamespace()


async def _emoji(monkeypatch, emoticon):
    fake = _Client(emoticon)
    monkeypatch.setattr(messages, "get_client", lambda account=None: fake)

    async def resolve(chat_id, selected_client):
        return "chat"

    monkeypatch.setattr(messages, "resolve_input_entity", resolve)
    result = json.loads(await messages.get_message_reactions(-1004358797279, 880))
    return result["reactions"][0]["emoji"]


@pytest.mark.asyncio
async def test_controls_and_invisible_characters_are_removed(monkeypatch):
    assert await _emoji(monkeypatch, "\U0001f44d​‮\x07") == "\U0001f44d"


@pytest.mark.asyncio
async def test_a_composite_emoji_is_unchanged(monkeypatch):
    family = "\U0001f468‍\U0001f469‍\U0001f467"
    assert await _emoji(monkeypatch, family) == family


@pytest.mark.asyncio
async def test_a_plain_emoji_is_unchanged(monkeypatch):
    assert await _emoji(monkeypatch, "\U0001f44d") == "\U0001f44d"
