"""The question about an unknown contact must not name people the chat policies hide."""

import json
from types import SimpleNamespace

import pytest
from telethon import functions, types
from telethon.errors import FloodWaitError
from telethon.sessions import MemorySession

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
    """Knows the contacts in USERNAMES, except the IDs in ``unknown``, and ``channels``."""

    def __init__(self):
        self.unknown = set()
        self.channels = []
        self.lookups = []
        self.requests = []
        self.flood = None
        self.sent = []
        self.session = MemorySession()

    async def get_entity(self, identifier):
        if identifier not in USERNAMES or identifier in self.unknown:
            raise ValueError("not found")
        return types.User(id=identifier, first_name="X", username=USERNAMES[identifier])

    get_input_entity = get_entity

    async def __call__(self, request):
        self.requests.append(request)
        if self.flood and len(self.requests) >= 2:
            raise self.flood
        if isinstance(request, functions.channels.GetChannelsRequest):
            return types.messages.Chats(chats=self.channels)
        assert isinstance(request, functions.users.GetUsersRequest)
        self.lookups += [user.user_id for user in request.id]
        return [
            (
                types.UserEmpty(id=user.user_id)
                if user.user_id in self.unknown or user.user_id not in USERNAMES
                else await self.get_entity(user.user_id)
            )
            for user in request.id
        ]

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


def _save_friends(monkeypatch, count):
    runtime.save_aliases({f"friend {n:04}": {"id": 1000 + n} for n in range(count)})
    for n in range(count):
        monkeypatch.setitem(USERNAMES, 1000 + n, f"friend{n}")


@pytest.mark.asyncio
async def test_lookups_stop_once_the_answer_is_full(monkeypatch, client):
    _save_friends(monkeypatch, 1000)
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "@friend3")

    answer = await _send("somebody new")

    assert len(answer["known_aliases"]) == 20
    assert "friend 0003" not in answer["known_aliases"]
    assert len(client.requests) == 1
    assert len(client.lookups) == 100


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["somebody new", "friend"])
async def test_lookups_are_bounded_in_a_large_hidden_list(monkeypatch, client, name):
    _save_friends(monkeypatch, 1000)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "@friend999")

    answer = await _send(name)

    assert answer["candidates"] == answer["known_aliases"] == []
    assert len(client.requests) == 5
    assert len(client.lookups) == len(set(client.lookups)) == 500


@pytest.mark.asyncio
async def test_a_large_hidden_list_without_a_username_rule_is_searched_to_the_end(
    monkeypatch, client
):
    _save_friends(monkeypatch, 1000)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "1999")

    assert (await _send("somebody new"))["known_aliases"] == ["friend 0999"]
    assert client.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [messages.send_message, messages.get_messages])
async def test_flood_wait_stops_the_lookups_and_is_reported(monkeypatch, client, tool):
    _save_friends(monkeypatch, 1000)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "@friend999")
    client.flood = FloodWaitError(request=None, capture=600)
    arguments = {"message": "hi"} if tool is messages.send_message else {}

    answer = await tool(chat_id="somebody new", **arguments)

    assert "FloodWait" in answer and "600 seconds" in answer
    assert "friend" not in answer
    assert len(client.requests) == 2


@pytest.mark.asyncio
async def test_spent_budget_stops_the_lookups_and_is_reported(monkeypatch, client):
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "@bob")
    monkeypatch.setattr(runtime, "try_floodgate_budget_admission", lambda *args: 30.0)

    answer = await messages.send_message(chat_id="boss", message="hi")

    assert "FloodGate" in answer and "30 seconds" in answer
    assert client.requests == []


@pytest.mark.asyncio
async def test_flood_wait_for_a_stale_alias_reaches_the_tool(monkeypatch, client):
    client.unknown = {303}
    client.flood = FloodWaitError(request=None, capture=600)
    client.requests = [None]
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "@bob")

    with pytest.raises(FloodWaitError):
        await runtime.resolve_entity(runtime.AliasID(303, "my dentist"), client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variable", "value", "named"),
    [
        ("TELEGRAM_BLOCKED_CHAT_IDS", "@team", "the person"),
        ("TELEGRAM_BLOCKED_CHAT_IDS", "@bob", "the team"),
        ("TELEGRAM_ALLOWED_CHAT_IDS", "@team", "the team"),
        ("TELEGRAM_ALLOWED_CHAT_IDS", "@bob", "the person"),
    ],
)
async def test_user_and_channel_with_the_same_bare_id_are_told_apart(
    monkeypatch, client, variable, value, named
):
    channel = types.Channel(
        id=202,
        title="Team",
        photo=types.ChatPhotoEmpty(),
        date=None,
        access_hash=1,
        username="team",
    )
    client.channels = [channel]
    client.session.process_entities([channel])
    runtime.save_aliases({"the person": {"id": 202}, "the team": {"id": -1000000000202}})
    monkeypatch.setenv(variable, value)

    assert (await _send("somebody new"))["known_aliases"] == [named]
