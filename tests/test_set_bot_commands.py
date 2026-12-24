"""set_bot_commands writes the default list of the signed-in bot, and only of that one."""

import pytest
from telethon import errors, functions, types

from telegram_mcp.tools import profile


class FakeBot:
    """Keeps command lists per language and falls back to the one without a language."""

    def __init__(self, lists=None, set_result=True, reset_result=True):
        self.lists = dict(lists or {})
        self.set_result = set_result
        self.reset_result = reset_result
        self.requests = []

    async def get_me(self):
        return types.User(id=1, first_name="Helper", bot=True)

    async def __call__(self, request):
        assert isinstance(request.scope, types.BotCommandScopeDefault)
        self.requests.append(type(request))
        if isinstance(request, functions.bots.SetBotCommandsRequest):
            if self.set_result:
                self.lists[request.lang_code] = [c.command for c in request.commands]
            return self.set_result
        assert isinstance(request, functions.bots.ResetBotCommandsRequest)
        if isinstance(self.reset_result, Exception):
            raise self.reset_result
        if self.reset_result:
            self.lists.pop(request.lang_code, None)
        return self.reset_result

    def commands_for(self, language):
        return self.lists.get(language, self.lists.get("", []))


async def _set_commands(monkeypatch, client, named=None):
    async def resolve(identifier, cl):
        return named or await cl.get_me()

    monkeypatch.setattr(profile, "get_client", lambda account=None: client)
    monkeypatch.setattr(profile, "resolve_entity", resolve)
    commands = [{"command": "start", "description": "Start"}]
    return await profile.set_bot_commands("helper_bot", commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["en", "de", ""])
async def test_commands_reach_every_language_without_a_list(monkeypatch, language):
    bot = FakeBot()

    result = await _set_commands(monkeypatch, bot)

    assert result.startswith("Default bot commands set for helper_bot.")
    assert bot.commands_for(language) == ["start"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "named",
    [
        types.User(id=2, first_name="Other", bot=True),
        types.Channel(id=1, title="News", photo=types.ChatPhotoEmpty(), date=None),
    ],
    ids=["another bot", "a channel with the ID of the bot"],
)
async def test_nothing_changes_when_the_username_is_not_the_signed_in_bot(monkeypatch, named):
    bot = FakeBot({"": ["old"], "en": ["old"]})

    result = await _set_commands(monkeypatch, bot, named=named)

    assert result.startswith("Error: helper_bot is not the bot that this account is signed in as.")
    assert bot.requests == []


@pytest.mark.asyncio
async def test_only_the_english_list_makes_way_for_the_default_one(monkeypatch):
    bot = FakeBot({"en": ["old"], "fr": ["commencer"]})

    result = await _set_commands(monkeypatch, bot)

    assert "Lists for languages other than English were not changed." in result
    assert bot.commands_for("en") == ["start"]
    assert bot.commands_for("fr") == ["commencer"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reset_result", "advice"),
    [
        (errors.FloodWaitError(None, capture=77), "again after waiting 77 seconds"),
        (errors.RPCError(None, "INTERNAL", 500), "Call set_bot_commands again."),
        (False, "Call set_bot_commands again."),
    ],
)
async def test_reports_that_the_english_list_was_not_removed(monkeypatch, reset_result, advice):
    bot = FakeBot({"en": ["old"]}, reset_result=reset_result)

    result = await _set_commands(monkeypatch, bot)

    assert result.startswith("Error: The default commands of helper_bot were set, but removing")
    assert advice in result
    assert bot.commands_for("de") == ["start"]
    assert bot.commands_for("en") == ["old"]


@pytest.mark.asyncio
async def test_keeps_the_english_list_when_the_default_one_is_not_set(monkeypatch):
    bot = FakeBot({"en": ["old"]}, set_result=False)

    result = await _set_commands(monkeypatch, bot)

    assert result == "Error: Telegram did not set the commands of helper_bot."
    assert bot.requests == [functions.bots.SetBotCommandsRequest]
    assert bot.commands_for("en") == ["old"]
