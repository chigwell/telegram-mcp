"""get_contact_chats lists the groups and channels shared with a contact.

The tool asked the client for ``get_common_chats``, which Telethon does not
provide; the AttributeError was swallowed and the shared-chat section of the
answer was always empty, so a contact with common groups looked like a contact
with none.
"""

import json
from types import SimpleNamespace

import pytest
from telethon.tl import functions
from telethon.tl.types import Channel, User
from telethon.tl.types import messages as messages_types

from telegram_mcp.tools import contacts


def _alice():
    return User(id=999, first_name="Alice", last_name="Smith", username="alice_smith")


def _group(index: int):
    return Channel(id=index, title=f"Group {index}", photo=None, date=None, access_hash=index)


class FakeClient:
    """Telethon-shaped stub: dialogs plus the raw common-chats request."""

    def __init__(self, pages):
        self.pages = list(pages)
        self.requests = []

    async def get_dialogs(self, **kwargs):
        return [SimpleNamespace(entity=_alice(), unread_count=0)]

    async def __call__(self, request):
        assert isinstance(request, functions.messages.GetCommonChatsRequest)
        self.requests.append(request)
        page = self.pages.pop(0)
        return messages_types.Chats(chats=page)


def _patch(monkeypatch, client):
    monkeypatch.setattr(contacts, "get_client", lambda account=None: client)

    async def fake_resolve(contact_id, cl):
        return _alice()

    monkeypatch.setattr(contacts, "resolve_entity", fake_resolve)


@pytest.mark.asyncio
async def test_shared_groups_are_returned_with_the_direct_chat(monkeypatch):
    client = FakeClient([[_group(1)]])
    _patch(monkeypatch, client)

    result = await contacts.get_contact_chats(contact_id="@alice_smith")
    records = json.loads(result)["results"]

    assert records[1] == {
        "chat_id": -1000000000001,
        "title": "Group 1",
        "type": "Group",
    }
    assert len(client.requests) == 1
    assert client.requests[0].user_id is not None
    assert client.requests[0].max_id == 0


@pytest.mark.asyncio
async def test_every_page_of_common_chats_is_read(monkeypatch):
    # Telegram serves at most 100 common chats per request.
    client = FakeClient([[_group(i) for i in range(1, 101)], [_group(101)]])
    _patch(monkeypatch, client)

    result = await contacts.get_contact_chats(contact_id=999)
    records = json.loads(result)["results"]

    assert len(records) == 102  # the direct chat plus every shared group
    assert [request.max_id for request in client.requests] == [0, 100]
