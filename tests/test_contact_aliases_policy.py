"""list_contact_aliases must follow the chat access policies like search_contacts."""

import json

import pytest
from telethon import functions, types
from telethon.errors import FloodWaitError
from telethon.sessions import MemorySession

from telegram_mcp import folder_allowlist, runtime
from telegram_mcp.tools import contacts

USERNAMES = {101: "alice", 202: "bob", 303: "carol"}


class FakeClient:
    """Knows the contacts in USERNAMES, except the IDs in ``unknown``, and ``channels``."""

    def __init__(self):
        self.unknown = set()
        self.channels = []
        self.requests = []
        self.looked_up = []
        self.flood_after = None
        self.session = MemorySession()

    async def __call__(self, request):
        self.requests.append(request)
        if self.flood_after is not None and len(self.requests) > self.flood_after:
            raise FloodWaitError(request=request, capture=600)
        if isinstance(request, functions.channels.GetChannelsRequest):
            return types.messages.Chats(chats=self.channels)
        assert isinstance(request, functions.users.GetUsersRequest)
        ids = [user.user_id for user in request.id]
        self.looked_up += ids
        return [
            (
                types.UserEmpty(id=user_id)
                if user_id in self.unknown or user_id not in USERNAMES
                else types.User(id=user_id, username=USERNAMES[user_id])
            )
            for user_id in ids
        ]


@pytest.fixture(autouse=True)
def client(monkeypatch, tmp_path):
    """The one account, with three saved contacts, one of them with two aliases."""
    for name in (
        "TELEGRAM_ALLOWED_CHAT_IDS",
        "TELEGRAM_BLOCKED_CHAT_IDS",
        "TELEGRAM_ALLOWED_FOLDERS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", None)
    monkeypatch.setattr(folder_allowlist, "_members", {})
    folder_allowlist._parse_folder_ids.cache_clear()
    monkeypatch.setenv("TELEGRAM_ALIASES_FILE", str(tmp_path / "aliases.json"))
    runtime.save_aliases(
        {
            "ally": {"id": 101, "name": "Alice", "account": "default"},
            "sis": {"id": 101, "name": "Alice", "account": "default"},
            "boss": {"id": 202, "name": "Bob", "account": "default"},
            "dentist": {"id": 303, "name": "Carol", "account": "default"},
        }
    )
    fake = FakeClient()

    async def connected(cl):
        pass

    monkeypatch.setattr(runtime, "clients", {"default": fake})
    monkeypatch.setattr(runtime, "ensure_connected", connected)
    return fake


async def _listed():
    rows = json.loads(await contacts.list_contact_aliases())["results"]
    return {row["id"]: row["aliases"] for row in rows}


@pytest.mark.asyncio
async def test_all_aliases_are_listed_without_a_policy(client):
    assert await _listed() == {101: ["ally", "sis"], 202: ["boss"], 303: ["dentist"]}
    assert client.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variable", "value", "expected", "looked_up"),
    [
        ("TELEGRAM_ALLOWED_CHAT_IDS", "101", {101: ["ally", "sis"]}, []),
        ("TELEGRAM_BLOCKED_CHAT_IDS", "101,303", {202: ["boss"]}, []),
        # Aliases store no username, so contacts the IDs do not decide about are looked up.
        (
            "TELEGRAM_ALLOWED_CHAT_IDS",
            "101,@Carol",
            {101: ["ally", "sis"], 303: ["dentist"]},
            [202, 303],
        ),
        (
            "TELEGRAM_BLOCKED_CHAT_IDS",
            "@Bob",
            {101: ["ally", "sis"], 303: ["dentist"]},
            [101, 202, 303],
        ),
    ],
)
async def test_aliases_follow_the_chat_policy(
    monkeypatch, client, variable, value, expected, looked_up
):
    monkeypatch.setenv(variable, value)

    assert await _listed() == expected
    assert client.looked_up == looked_up


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allowed", "blocked", "expected"),
    [
        # Bob may be the contact that cannot be looked up, so he must not be listed.
        ("", "@Bob", {303: ["dentist"]}),
        ("101,303", "@Bob", {303: ["dentist"]}),
        # Nothing is blocked by username: contacts allowed by ID stay.
        ("101,@Carol", "", {101: ["ally", "sis"], 303: ["dentist"]}),
        ("101,@Bob", "", {101: ["ally", "sis"]}),
        ("", "202", {101: ["ally", "sis"], 303: ["dentist"]}),
    ],
)
async def test_contacts_that_cannot_be_looked_up(monkeypatch, client, allowed, blocked, expected):
    client.unknown = {101, 202}
    if allowed:
        monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", allowed)
    if blocked:
        monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", blocked)

    assert await _listed() == expected


@pytest.mark.asyncio
async def test_other_account_does_not_list_a_contact_it_cannot_look_up(monkeypatch):
    # The aliases file is shared, and without an account every account lists it.
    work, personal = FakeClient(), FakeClient()
    personal.unknown = set(USERNAMES)
    monkeypatch.setattr(runtime, "clients", {"work": work, "personal": personal})
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "@bob")

    result = await contacts.list_contact_aliases()

    assert "[work]" in result and "[personal]" in result
    assert "Alice" in result
    assert "Bob" not in result and "boss" not in result


@pytest.mark.asyncio
async def test_aliases_follow_the_folder_allowlist(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "2")
    monkeypatch.setattr(folder_allowlist, "_members", {"default": frozenset({202})})

    assert await _listed() == {202: ["boss"]}


@pytest.mark.asyncio
async def test_no_alias_is_reported_when_all_are_hidden(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "999")

    assert await contacts.list_contact_aliases() == "No aliases saved."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variable", "value", "listed"),
    [
        ("TELEGRAM_BLOCKED_CHAT_IDS", "@team", {202: ["the person"]}),
        ("TELEGRAM_BLOCKED_CHAT_IDS", "@bob", {-1000000000202: ["the team"]}),
        ("TELEGRAM_ALLOWED_CHAT_IDS", "@team", {-1000000000202: ["the team"]}),
        ("TELEGRAM_ALLOWED_CHAT_IDS", "@bob", {202: ["the person"]}),
    ],
)
async def test_user_and_channel_with_the_same_bare_id_are_told_apart(
    monkeypatch, client, variable, value, listed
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

    assert await _listed() == listed


def _save_friends(monkeypatch, count):
    runtime.save_aliases({f"friend {n:04}": {"id": 1000 + n} for n in range(count)})
    for n in range(count):
        monkeypatch.setitem(USERNAMES, 1000 + n, f"friend{n}")


@pytest.mark.asyncio
async def test_a_large_list_is_looked_up_in_batches(monkeypatch, client):
    _save_friends(monkeypatch, 1000)
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "@friend3")

    listed = await _listed()

    assert len(listed) == 999
    assert 1003 not in listed
    assert len(client.requests) == 10


@pytest.mark.asyncio
async def test_a_flood_wait_stops_the_lookups_and_is_reported(monkeypatch, client):
    _save_friends(monkeypatch, 1000)
    client.flood_after = 1
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "@friend3")

    result = await contacts.list_contact_aliases()

    assert "FloodWait" in result and "600 seconds" in result
    assert "friend" not in result
    assert len(client.requests) == 2


@pytest.mark.asyncio
async def test_a_spent_budget_stops_the_lookups_and_is_reported(monkeypatch, client):
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "@bob")
    monkeypatch.setattr(runtime, "try_floodgate_budget_admission", lambda *args: 30.0)

    result = await contacts.list_contact_aliases()

    assert "FloodGate" in result and "30 seconds" in result
    assert client.requests == []
