"""get_blocked_users must follow the chat access policies like the other contact lists."""

import json
from types import SimpleNamespace

import pytest
from telethon.tl.types import User

from telegram_mcp import folder_allowlist, runtime
from telegram_mcp.tools import contacts

USERS = [
    User(id=101, first_name="Alice", username="alice", phone="1111111"),
    User(id=202, first_name="Bob", username="bob", phone="2222222"),
    User(id=303, first_name="Carol", username="carol", phone="3333333"),
]


@pytest.fixture(autouse=True)
def blocked_users(monkeypatch):
    for name in (
        "TELEGRAM_ALLOWED_CHAT_IDS",
        "TELEGRAM_BLOCKED_CHAT_IDS",
        "TELEGRAM_ALLOWED_FOLDERS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", None)
    monkeypatch.setattr(folder_allowlist, "_members", {})
    folder_allowlist._parse_folder_ids.cache_clear()

    async def client(request):
        return SimpleNamespace(users=USERS)

    async def connected(cl):
        pass

    monkeypatch.setattr(contacts, "get_client", lambda account=None: client)
    monkeypatch.setattr(contacts, "ensure_connected", connected)


async def _listed_ids():
    return [user["id"] for user in json.loads(await contacts.get_blocked_users())]


@pytest.mark.asyncio
async def test_all_blocked_users_are_listed_without_a_policy():
    assert await _listed_ids() == [101, 202, 303]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variable", "value", "expected"),
    [
        ("TELEGRAM_ALLOWED_CHAT_IDS", "101,@carol", [101, 303]),
        ("TELEGRAM_BLOCKED_CHAT_IDS", "101,@CAROL", [202]),
        ("TELEGRAM_ALLOWED_CHAT_IDS", "999", []),
    ],
)
async def test_blocked_users_follow_the_chat_policy(monkeypatch, variable, value, expected):
    monkeypatch.setenv(variable, value)

    assert await _listed_ids() == expected


@pytest.mark.asyncio
async def test_blocked_users_follow_the_folder_allowlist(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "2")
    monkeypatch.setattr(folder_allowlist, "_members", {"default": frozenset({202})})

    assert await _listed_ids() == [202]
