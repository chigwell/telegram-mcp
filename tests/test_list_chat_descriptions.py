"""Contract for optional descriptions in the list_chats tool."""

import json
from types import SimpleNamespace

import pytest
from telethon import functions, types

from telegram_mcp.tools import chats


@pytest.mark.asyncio
@pytest.mark.parametrize("with_about", [False, True])
async def test_list_chats_description_requests_and_failure(monkeypatch, with_about):
    entities = [
        types.Channel(id=1, title="Channel", photo=None, date=None, broadcast=True),
        types.Chat(id=2, title="Group", photo=None, participants_count=0, date=None, version=1),
        types.User(id=3, first_name="User"),
        types.User(id=4, first_name="Failure"),
    ]

    class Client:
        def __init__(self):
            self.requests = []

        async def get_dialogs(self, **kwargs):
            return [SimpleNamespace(entity=e, unread_count=0) for e in entities]

        async def __call__(self, request):
            self.requests.append(request)
            if len(self.requests) == 4:
                raise RuntimeError("description unavailable")
            value = SimpleNamespace(about=f"description {len(self.requests)}")
            return SimpleNamespace(full_chat=value, full_user=value)

    client = Client()

    async def connected(cl):
        pass

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "ensure_connected", connected)
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)
    monkeypatch.setattr(chats, "is_chat_blocklist_enabled", lambda: False)

    result = json.loads(await chats.list_chats(with_about=with_about))
    rows = result["results"] if isinstance(result, dict) else result
    assert len(rows) == 4
    if not with_about:
        assert client.requests == []
        assert all("about" not in row for row in rows)
        return
    assert [type(request) for request in client.requests] == [
        functions.channels.GetFullChannelRequest,
        functions.messages.GetFullChatRequest,
        functions.users.GetFullUserRequest,
        functions.users.GetFullUserRequest,
    ]
    assert [row["about"] for row in rows] == [
        "description 1",
        "description 2",
        "description 3",
        "<error fetching description>",
    ]
