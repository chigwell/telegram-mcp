"""A refusal must name the chat as the caller did, not reveal the ID behind it."""

from types import SimpleNamespace

import pytest
from telethon.tl.types import PeerUser, User

from telegram_mcp import folder_allowlist, runtime
from telegram_mcp.tools import chats, contacts, messages, stats, stories

BOB = User(id=202, first_name="Bob", username="bobby")
HIDE_BOB = [
    ("TELEGRAM_BLOCKED_CHAT_IDS", "202"),
    ("TELEGRAM_BLOCKED_CHAT_IDS", "@bobby"),
    ("TELEGRAM_ALLOWED_CHAT_IDS", "101"),
    ("TELEGRAM_ALLOWED_CHAT_IDS", "101,@carol"),
]


class FakeClient:
    async def __call__(self, request):
        return SimpleNamespace(peer=PeerUser(user_id=202), users=[BOB], chats=[])

    async def get_entity(self, identifier):
        return BOB

    get_input_entity = get_entity

    async def get_dialogs(self):
        return [SimpleNamespace(name="Bob at work", entity=BOB)]


@pytest.fixture(autouse=True)
def setup(monkeypatch, tmp_path):
    for name in (
        "TELEGRAM_ALLOWED_CHAT_IDS",
        "TELEGRAM_BLOCKED_CHAT_IDS",
        "TELEGRAM_ALLOWED_FOLDERS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", None)
    monkeypatch.setattr(folder_allowlist, "_members", {})
    monkeypatch.setenv("TELEGRAM_ALIASES_FILE", str(tmp_path / "aliases.json"))
    runtime.save_aliases({"big boss": {"id": 202, "name": "Bob"}})

    async def connected(cl):
        pass

    monkeypatch.setattr(runtime, "clients", {"default": FakeClient()})
    for module in (runtime, chats, stats):
        monkeypatch.setattr(module, "ensure_connected", connected)


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["big boss", "Bob at work", "@bobby"])
@pytest.mark.parametrize(("variable", "value"), HIDE_BOB)
async def test_reading_a_hidden_chat_does_not_reveal_its_id(
    monkeypatch, variable, value, reference
):
    monkeypatch.setenv(variable, value)

    answer = await messages.get_messages(chat_id=reference)

    assert "restricted by" in answer
    assert "202" not in answer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "kwargs"),
    [
        (stats.get_channel_stats, {}),
        (stats.get_message_stats, {"message_id": 1}),
        (stories.list_stories, {}),
    ],
)
@pytest.mark.parametrize("reference", ["big boss", "Bob at work", "@bobby", "bobby"])
@pytest.mark.parametrize(("variable", "value"), HIDE_BOB)
async def test_refusal_found_while_resolving_does_not_reveal_the_id(
    monkeypatch, variable, value, reference, tool, kwargs
):
    monkeypatch.setenv(variable, value)

    answer = await tool(chat_id=reference, **kwargs)

    assert "restricted by" in answer
    assert "202" not in answer


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["big boss", "Bob at work"])
async def test_refusal_repeats_the_wording_of_the_caller(monkeypatch, reference):
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "101")

    assert await messages.send_message(chat_id=reference, message="hi") == (
        f"Access to chat '{reference}' is restricted by privacy policy "
        "(TELEGRAM_ALLOWED_CHAT_IDS)."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", [202, "202"])
async def test_id_given_by_the_caller_is_still_shown(monkeypatch, reference):
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "202")

    assert "chat '202'" in await messages.get_messages(chat_id=reference)


@pytest.mark.asyncio
@pytest.mark.parametrize(("variable", "value"), HIDE_BOB)
async def test_resolving_a_hidden_username_does_not_reveal_its_id(monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)

    answer = await chats.resolve_username(username="@bobby")

    assert "chat 'bobby' is restricted" in answer
    assert "202" not in answer


@pytest.mark.asyncio
async def test_saving_an_alias_for_a_hidden_contact_does_not_reveal_its_id(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "101")

    answer = await contacts.set_contact_alias(alias="new friend", chat_id="big boss")

    assert "chat 'big boss' is restricted" in answer
    assert "202" not in answer
