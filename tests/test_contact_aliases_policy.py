"""list_contact_aliases must follow the chat access policies like search_contacts."""

import json

import pytest
from telethon.tl.types import User

from telegram_mcp import folder_allowlist, runtime
from telegram_mcp.tools import contacts

USERNAMES = {101: "alice", 202: "bob", 303: "carol"}


@pytest.fixture(autouse=True)
def lookups(monkeypatch, tmp_path):
    """Three saved contacts, one with two aliases. Returns the IDs looked up on Telegram."""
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
    looked_up = []

    async def resolve(identifier, cl):
        looked_up.append(identifier)
        return User(id=identifier, username=USERNAMES[identifier])

    monkeypatch.setattr(contacts, "get_client", lambda account=None: object())
    monkeypatch.setattr(contacts, "resolve_entity", resolve)
    return looked_up


async def _listed():
    rows = json.loads(await contacts.list_contact_aliases())["results"]
    return {row["id"]: row["aliases"] for row in rows}


@pytest.mark.asyncio
async def test_all_aliases_are_listed_without_a_policy(lookups):
    assert await _listed() == {101: ["ally", "sis"], 202: ["boss"], 303: ["dentist"]}
    assert lookups == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variable", "value", "expected", "looked_up"),
    [
        ("TELEGRAM_ALLOWED_CHAT_IDS", "101", {101: ["ally", "sis"]}, []),
        ("TELEGRAM_BLOCKED_CHAT_IDS", "101,303", {202: ["boss"]}, []),
        # Aliases store no username, so these need one lookup per contact.
        (
            "TELEGRAM_ALLOWED_CHAT_IDS",
            "101,@Carol",
            {101: ["ally", "sis"], 303: ["dentist"]},
            [101, 202, 303],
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
    monkeypatch, lookups, variable, value, expected, looked_up
):
    monkeypatch.setenv(variable, value)

    assert await _listed() == expected
    assert sorted(lookups) == looked_up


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
async def test_contacts_that_cannot_be_looked_up(monkeypatch, allowed, blocked, expected):
    async def resolve(identifier, cl):
        if identifier != 303:
            raise ValueError("unknown to this account")
        return User(id=identifier, username=USERNAMES[identifier])

    monkeypatch.setattr(contacts, "resolve_entity", resolve)
    if allowed:
        monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", allowed)
    if blocked:
        monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", blocked)

    assert await _listed() == expected


@pytest.mark.asyncio
async def test_other_account_does_not_list_a_contact_it_cannot_look_up(monkeypatch):
    # The aliases file is shared, and without an account every account lists it.
    async def resolve(identifier, cl):
        if cl == "personal":
            raise ValueError("unknown to this account")
        return User(id=identifier, username=USERNAMES[identifier])

    monkeypatch.setattr(runtime, "clients", {"work": "work", "personal": "personal"})
    monkeypatch.setattr(contacts, "get_client", lambda account=None: account)
    monkeypatch.setattr(contacts, "resolve_entity", resolve)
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
