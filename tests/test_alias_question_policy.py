"""The question about an unknown contact must not name people the chat policies hide."""

import json
from types import SimpleNamespace

import pytest
from telethon.tl.types import User

from telegram_mcp import folder_allowlist, runtime
from telegram_mcp.tools import messages

USERNAMES = {101: "alice", 202: "bob", 303: "carol"}
HIDE_BOB = [
    ("TELEGRAM_BLOCKED_CHAT_IDS", "202"),
    ("TELEGRAM_BLOCKED_CHAT_IDS", "@Bob"),
    ("TELEGRAM_ALLOWED_CHAT_IDS", "101,303"),
    ("TELEGRAM_ALLOWED_CHAT_IDS", "101,@Carol"),
]


class FakeClient:
    """Knows the three contacts, except the IDs in ``unknown``."""

    def __init__(self):
        self.unknown = set()
        self.lookups = []
        self.sent = []

    async def get_entity(self, identifier):
        self.lookups.append(identifier)
        if identifier not in USERNAMES or identifier in self.unknown:
            raise ValueError("not found")
        return User(id=identifier, first_name="X", username=USERNAMES[identifier])

    get_input_entity = get_entity

    async def get_dialogs(self):
        return []

    async def send_message(self, entity, message, **kwargs):
        self.sent.append((entity.id, message))
        return SimpleNamespace(id=5)


@pytest.fixture(autouse=True)
def client(monkeypatch, tmp_path):
    for name in (
        "TELEGRAM_ALLOWED_CHAT_IDS",
        "TELEGRAM_BLOCKED_CHAT_IDS",
        "TELEGRAM_ALLOWED_FOLDERS",
        "TELEGRAM_CONTACT_FUZZY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", None)
    monkeypatch.setattr(folder_allowlist, "_members", {})
    folder_allowlist._parse_folder_ids.cache_clear()
    monkeypatch.setenv("TELEGRAM_ALIASES_FILE", str(tmp_path / "aliases.json"))
    runtime.save_aliases(
        {
            "big boss": {"id": 202, "name": "Bob"},
            "my dentist": {"id": 303, "name": "Carol"},
            "sister ally": {"id": 101, "name": "Alice"},
        }
    )
    fake = FakeClient()

    async def connected(cl):
        pass

    monkeypatch.setattr(runtime, "clients", {"default": fake})
    monkeypatch.setattr(runtime, "ensure_connected", connected)
    return fake


async def _send(chat_id):
    """An action tool: the blocklist lets it act, but must still hide who is blocked."""
    return json.loads(await messages.send_message(chat_id=chat_id, message="hi"))


async def _read(chat_id):
    return json.loads(await messages.get_messages(chat_id=chat_id))


@pytest.mark.asyncio
async def test_question_is_unchanged_without_a_policy(client):
    answer = await _send("boss")

    assert answer["error"] == "confirm_contact"
    assert answer["candidates"] == [{"alias": "big boss", "id": 202, "name": "Bob"}]
    assert answer["known_aliases"] == ["big boss", "my dentist", "sister ally"]
    assert client.lookups == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [_send, _read])
@pytest.mark.parametrize(("variable", "value"), HIDE_BOB)
async def test_hidden_contact_is_not_named(monkeypatch, tool, variable, value):
    monkeypatch.setenv(variable, value)

    answer = await tool("boss")

    # The same answer as for a name that resembles nothing.
    assert answer == {
        key: text.replace("no one", "boss") if isinstance(text, str) else text
        for key, text in (await tool("no one")).items()
    }
    assert answer["error"] == "unknown_contact"
    assert answer["candidates"] == []
    assert answer["known_aliases"] == ["my dentist", "sister ally"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [_send, _read])
@pytest.mark.parametrize(("variable", "value"), HIDE_BOB)
async def test_other_contacts_are_still_suggested(monkeypatch, tool, variable, value):
    monkeypatch.setenv(variable, value)

    answer = await tool("dentist my")

    assert answer["error"] == "confirm_contact"
    assert answer["candidates"] == [{"alias": "my dentist", "id": 303, "name": "Carol"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["202", "@Bob"])
async def test_blocked_contact_can_still_be_written_to(monkeypatch, client, value):
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", value)

    assert "omitted" in await messages.send_message(chat_id="big boss", message="hi")
    assert client.sent == [(202, "hi")]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["202", "@Bob"])
async def test_answer_for_another_contact_is_not_omitted(monkeypatch, client, value):
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", value)

    assert "message_id=5" in await messages.send_message(chat_id="my dentist", message="hi")
    assert client.sent == [(303, "hi")]


@pytest.mark.asyncio
async def test_question_follows_the_folder_allowlist(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "2")
    monkeypatch.setattr(folder_allowlist, "_members", {"default": frozenset({303})})

    assert (await _send("boss"))["known_aliases"] == ["my dentist"]


@pytest.mark.asyncio
async def test_contact_that_cannot_be_looked_up_is_not_named(monkeypatch, client):
    client.unknown = {202}
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "@bob")

    answer = await _send("boss")

    assert answer["candidates"] == []
    assert answer["known_aliases"] == ["my dentist", "sister ally"]


@pytest.mark.asyncio
async def test_stale_alias_of_a_hidden_contact_is_reported_as_unknown(monkeypatch, client):
    client.unknown = {202, 303}
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "202")

    with pytest.raises(runtime.AliasNeedsUser) as hidden:
        await runtime.resolve_entity(runtime.AliasID(202, "big boss"), client)
    with pytest.raises(runtime.AliasNeedsUser) as shown:
        await runtime.resolve_entity(runtime.AliasID(303, "my dentist"), client)

    assert json.loads(hidden.value.payload)["error"] == "unknown_contact"
    assert "202" not in hidden.value.payload
    assert json.loads(shown.value.payload)["error"] == "stale_contact"


@pytest.mark.asyncio
async def test_no_more_contacts_are_looked_up_than_the_answer_lists(monkeypatch, client):
    runtime.save_aliases({f"friend {n:02}": {"id": 1000 + n} for n in range(50)})
    for n in range(50):
        monkeypatch.setitem(USERNAMES, 1000 + n, f"friend{n}")
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "@friend3")

    answer = await _send("somebody new")

    assert len(answer["known_aliases"]) == 20
    assert "friend 03" not in answer["known_aliases"]
    assert len(client.lookups) == 21
