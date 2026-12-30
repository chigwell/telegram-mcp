"""get_blocked_users must read past Telegram's 100-entry page of blocked peers."""

import json

import pytest
from telethon.tl import functions, types

from telegram_mcp.tools import contacts

PAGE = 100


def _user(user_id):
    return types.User(id=user_id, first_name=f"User{user_id}", access_hash=user_id)


class BlockedServer:
    """A real Blocked result per page, as contacts.getBlocked answers it."""

    def __init__(self, users):
        self.users = users
        self.requests = []

    async def __call__(self, request):
        assert isinstance(request, functions.contacts.GetBlockedRequest)
        self.requests.append(request)
        page = self.users[request.offset : request.offset + request.limit]
        return types.contacts.Blocked(
            blocked=[
                types.PeerBlocked(peer_id=types.PeerUser(user_id=user.id), date=None)
                for user in page
            ],
            chats=[],
            users=page,
        )


@pytest.fixture
def server(monkeypatch):
    blocked = BlockedServer([_user(1000 + index) for index in range(103)])

    async def connected(cl=None):
        return None

    monkeypatch.setattr(contacts, "get_client", lambda account=None: blocked)
    monkeypatch.setattr(contacts, "ensure_connected", connected)
    return blocked


@pytest.mark.asyncio
async def test_blocked_users_are_read_across_pages(server):
    result = json.loads(await contacts.get_blocked_users())

    assert [entry["id"] for entry in result] == [1000 + index for index in range(103)]
    assert [request.offset for request in server.requests] == [0, PAGE]
