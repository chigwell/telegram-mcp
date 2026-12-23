"""Offline tests for how get_direct_chat_by_contact matches its query."""

import json
from types import SimpleNamespace

import pytest
from telethon.tl.types import User

from telegram_mcp.tools import contacts

ALICE = User(
    id=101, first_name="Alice", last_name="Smith", username="alice_smith", phone="442079460958"
)
BOB = User(id=202, first_name="Bob", last_name="Jones", username="bob_j", phone="79991234567")
CAROL = User(id=303, first_name="Carol")


class FakeClient:
    async def __call__(self, request):
        return SimpleNamespace(users=[ALICE, BOB, CAROL])

    async def get_dialogs(self, **kwargs):
        return [SimpleNamespace(entity=user, unread_count=0) for user in (ALICE, BOB, CAROL)]


@pytest.fixture(autouse=True)
def fake_client(monkeypatch):
    async def connected(cl):
        return None

    monkeypatch.setattr(contacts, "get_client", lambda account=None: FakeClient())
    monkeypatch.setattr(contacts, "ensure_connected", connected)


@pytest.mark.parametrize(
    "query",
    [
        "alice",
        "alice_smith",
        "@alice_smith",
        "@Alice_Smith",
        "442079460958",
        "+442079460958",
        "+44 20 7946 0958",
        "+44 (20) 7946-0958",
        "7946 0958",
    ],
)
@pytest.mark.asyncio
async def test_finds_contact_by_name_username_or_phone(query):
    result = json.loads(await contacts.get_direct_chat_by_contact(contact_query=query))

    assert [record["chat_id"] for record in result["results"]] == [101]


@pytest.mark.parametrize("query", ["@", "+", "-", "+4", "(4)", "@nobody", "+1 555 0100"])
@pytest.mark.asyncio
async def test_query_without_a_match_finds_nobody(query):
    result = await contacts.get_direct_chat_by_contact(contact_query=query)

    assert result == f"No contacts found matching '{query}'."
