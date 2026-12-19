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

_PAGE = contacts._COMMON_CHATS_PAGE_LIMIT


def _alice():
    return User(id=999, first_name="Alice", last_name="Smith", username="alice_smith")


def _group(index: int):
    return Channel(id=index, title=f"Group {index}", photo=None, date=None, access_hash=index)


class FakeClient:
    """Telethon-shaped stub: dialogs plus the raw common-chats request.

    Pages like Telegram does: ``max_id`` is an upper bound, so a page only
    carries chats whose ID is lower than the previous page's last chat ID.
    """

    def __init__(self, chats, page_size=_PAGE, total=None, fail_on_request=None):
        self.chats = sorted(chats, key=lambda chat: chat.id, reverse=True)
        self.page_size = page_size
        self.total = total
        self.fail_on_request = fail_on_request
        self.requests = []

    async def get_dialogs(self, **kwargs):
        return [SimpleNamespace(entity=_alice(), unread_count=0)]

    async def __call__(self, request):
        assert isinstance(request, functions.messages.GetCommonChatsRequest)
        self.requests.append(request)
        if self.fail_on_request is not None and len(self.requests) >= self.fail_on_request:
            raise RuntimeError("common chats unavailable")
        if request.max_id:
            remaining = [chat for chat in self.chats if chat.id < request.max_id]
        else:
            remaining = list(self.chats)
        page = remaining[: self.page_size]
        if self.total is not None:
            return messages_types.ChatsSlice(count=self.total, chats=page)
        return messages_types.Chats(chats=page)


def _patch(monkeypatch, client):
    monkeypatch.setattr(contacts, "get_client", lambda account=None: client)

    async def fake_resolve(contact_id, cl):
        return _alice()

    monkeypatch.setattr(contacts, "resolve_entity", fake_resolve)


def _titles(records):
    return [record["title"] for record in records[1:]]


@pytest.mark.asyncio
async def test_shared_groups_are_returned_with_the_direct_chat(monkeypatch):
    client = FakeClient([_group(1)])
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
    # 150 shared chats, served 100 at a time in descending ID order.
    client = FakeClient([_group(i) for i in range(1, 151)])
    _patch(monkeypatch, client)

    result = await contacts.get_contact_chats(contact_id=999)
    records = json.loads(result)["results"]

    assert len(records) == 151  # the direct chat plus every shared group
    assert _titles(records) == [f"Group {i}" for i in range(150, 0, -1)]
    assert [request.max_id for request in client.requests] == [0, 51]


@pytest.mark.asyncio
async def test_short_page_keeps_reading_while_the_slice_reports_more(monkeypatch):
    # The server can answer with fewer than the requested 100 chats while
    # messages.chatsSlice.count still reports that more are waiting.
    client = FakeClient([_group(i) for i in range(1, 121)], page_size=99, total=120)
    _patch(monkeypatch, client)

    result = await contacts.get_contact_chats(contact_id=999)
    records = json.loads(result)["results"]

    assert len(records) == 121
    assert _titles(records) == [f"Group {i}" for i in range(120, 0, -1)]
    assert [request.max_id for request in client.requests] == [0, 22]


@pytest.mark.asyncio
async def test_late_page_failure_keeps_fetched_chats_and_marks_result_incomplete(monkeypatch):
    client = FakeClient([_group(i) for i in range(1, 251)], fail_on_request=2)
    _patch(monkeypatch, client)

    result = await contacts.get_contact_chats(contact_id=999)
    payload = json.loads(result)

    assert payload["incomplete"] is True
    assert payload["reason"] == "common_chats_unavailable"
    assert len(payload["results"]) == 101  # the direct chat plus the first page
    assert payload["results"][-1]["title"] == "Group 151"


@pytest.mark.asyncio
async def test_failure_before_the_first_page_still_flags_the_result_incomplete(monkeypatch):
    client = FakeClient([_group(1)], fail_on_request=1)
    _patch(monkeypatch, client)

    result = await contacts.get_contact_chats(contact_id=999)
    payload = json.loads(result)

    assert payload["incomplete"] is True
    assert len(payload["results"]) == 1  # only the direct chat
