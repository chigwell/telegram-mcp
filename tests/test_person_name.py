"""Users without a last name (or deleted accounts) must not show up as "Ivan None"."""

import json
from types import SimpleNamespace

import pytest
from telethon import types

from telegram_mcp.runtime import get_sender_name, person_name
from telegram_mcp.tools import contacts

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
