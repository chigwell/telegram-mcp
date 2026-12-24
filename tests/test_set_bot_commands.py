"""set_bot_commands reaches the users of every language, not only English."""

import pytest
from telethon import functions, types

from telegram_mcp.tools import profile


class FakeBot:
    """Keeps command lists per language and falls back to the one without a language."""

    def __init__(self, lists=None):
        self.lists = dict(lists or {})

    async def get_me(self):
        return types.User(id=1, first_name="Helper", bot=True)

    async def __call__(self, request):
        assert isinstance(request.scope, types.BotCommandScopeDefault)
        if isinstance(request, functions.bots.SetBotCommandsRequest):
            self.lists[request.lang_code] = [c.command for c in request.commands]
        else:
            assert isinstance(request, functions.bots.ResetBotCommandsRequest)
            self.lists.pop(request.lang_code, None)
        return True

    def commands_for(self, language):
        return self.lists.get(language, self.lists.get("", []))


async def _set_commands(monkeypatch, client):
    async def resolve(identifier, cl):
        return await cl.get_me()

    monkeypatch.setattr(profile, "get_client", lambda account=None: client)
    monkeypatch.setattr(profile, "resolve_entity", resolve)
    commands = [{"command": "start", "description": "Start"}]
    result = await profile.set_bot_commands("helper_bot", commands)
    assert result == "Bot commands set for helper_bot."


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["en", "de", ""])
async def test_commands_are_set_for_every_language(monkeypatch, language):
    bot = FakeBot()

    await _set_commands(monkeypatch, bot)

    assert bot.commands_for(language) == ["start"]


@pytest.mark.asyncio
async def test_english_list_of_earlier_versions_does_not_hide_the_new_one(monkeypatch):
    bot = FakeBot({"en": ["old"], "fr": ["commencer"]})

    await _set_commands(monkeypatch, bot)

    assert bot.commands_for("en") == ["start"]
    assert bot.commands_for("fr") == ["commencer"]
