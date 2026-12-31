"""Users without a last name (or deleted accounts) must not show up as "Ivan None"."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon import functions, types

from telegram_mcp.runtime import format_entity, get_sender_name, person_name
from telegram_mcp.tools import contacts, folders, messages

IVAN = types.User(id=101, first_name="Иван", access_hash=1, phone="79990000001")
MARIA = types.User(id=102, first_name="Мария", last_name="Смирнова", access_hash=2)
DELETED = types.User(id=104, deleted=True, access_hash=4)


@pytest.mark.parametrize(
    "user, expected",
    [(IVAN, "Иван"), (MARIA, "Мария Смирнова"), (DELETED, "Deleted Account")],
)
def test_person_name_skips_missing_parts(user, expected):
    assert person_name(user) == expected
    assert get_sender_name(SimpleNamespace(sender=user)) == expected
    assert format_entity(user)["name"] == expected


@pytest.mark.asyncio
async def test_list_contacts_has_no_none_names(monkeypatch):
    async def client(request):
        return types.contacts.Contacts(contacts=[], saved_count=0, users=[IVAN, MARIA, DELETED])

    async def connected(cl=None):
        return None

    monkeypatch.setattr(contacts, "get_client", lambda account=None: client)
    monkeypatch.setattr(contacts, "ensure_connected", connected)

    result = json.loads(await contacts.list_contacts())

    assert [r["name"] for r in result["results"]] == ["Иван", "Мария Смирнова", "Deleted Account"]


@pytest.mark.asyncio
async def test_contact_list_and_search_preserve_records_and_alias_order(monkeypatch):
    users = [
        types.User(id=101, first_name="Иван", username="ivan", phone="123"),
        types.User(id=102, first_name="Мария"),
        types.User(id=103, first_name="Hidden", username="hidden"),
    ]

    async def client(request):
        return SimpleNamespace(users=users)

    async def connected(cl=None):
        return None

    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "103")
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.setattr(contacts, "get_client", lambda account=None: client)
    monkeypatch.setattr(contacts, "ensure_connected", connected)
    monkeypatch.setattr(
        contacts, "match_aliases", lambda query: [("ivan", {"id": 101, "name": "Иван"})]
    )

    listed = json.loads(await contacts.list_contacts())["results"]
    searched = json.loads(await contacts.search_contacts("ivan"))["results"]

    assert listed == [
        {"id": 101, "name": "Иван", "username": "ivan", "phone": "123"},
        {"id": 102, "name": "Мария"},
    ]
    assert searched == [
        {"alias": "ivan", "id": 101, "name": "Иван", "favorite": True, "match": "exact"},
        *listed,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user, expected",
    [(IVAN, "Иван"), (MARIA, "Мария Смирнова"), (DELETED, "Deleted Account")],
)
async def test_folder_and_global_search_name_a_private_chat(monkeypatch, user, expected):
    folder = types.DialogFilter(
        id=2,
        title=types.TextWithEntities(text="Friends", entities=[]),
        pinned_peers=[],
        include_peers=[types.InputPeerUser(user.id, user.access_hash)],
        exclude_peers=[],
    )
    found = SimpleNamespace(
        id=1,
        peer_id=types.PeerUser(user.id),
        date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        message="hi",
        sender=None,
        _finish_init=lambda *args: None,
    )

    async def client(request):
        if isinstance(request, functions.messages.SearchGlobalRequest):
            return SimpleNamespace(messages=[found], users=[user], chats=[])
        return SimpleNamespace(filters=[folder])

    async def resolve(chat_id, cl=None):
        return user

    async def connected(cl=None):
        return None

    for module in (folders, messages):
        monkeypatch.setattr(module, "get_client", lambda account=None: client)
        monkeypatch.setattr(module, "ensure_connected", connected)
    monkeypatch.setattr(folders, "resolve_entity", resolve)

    in_folder = json.loads(await folders.get_folder(folder_id=2))["included_chats"][0]
    search = json.loads(await messages.search_global(query="hi"))["results"][0]

    assert {"get_folder": in_folder["name"], "search_global": search["chat_name"]} == {
        "get_folder": expected,
        "search_global": expected,
    }
