"""get_common_chats takes the chat ID it printed last as the cursor of the next page."""

import pytest
from telethon import types

from telegram_mcp.tools import chats

SUPERGROUP = types.Channel(id=1111111111, title="Team", photo=None, date=None, megagroup=True)
BASIC_GROUP = types.Chat(
    id=555, title="Trip", photo=None, participants_count=2, date=None, version=1
)


@pytest.fixture
def client(monkeypatch):
    class FakeClient:
        """Returns the shared chats below max_id, newest first, as Telegram does."""

        def __init__(self):
            self.requests = []

        async def __call__(self, request):
            self.requests.append(request)
            shared = [SUPERGROUP, BASIC_GROUP]
            if request.max_id:
                shared = [chat for chat in shared if chat.id < request.max_id]
            return types.messages.Chats(chats=shared[: request.limit])

    async def resolve(user_id, cl):
        return types.User(id=user_id, first_name="Ivan")

    async def connected(cl):
        return None

    fake = FakeClient()
    monkeypatch.setattr(chats, "get_client", lambda account=None: fake)
    monkeypatch.setattr(chats, "resolve_entity", resolve)
    monkeypatch.setattr(chats, "ensure_connected", connected)
    return fake


@pytest.mark.asyncio
async def test_printed_chat_id_leads_to_the_next_page(client):
    first = await chats.get_common_chats(user_id=101, limit=1)
    assert first.startswith("Chat ID: -1001111111111, Title: Team")

    second = await chats.get_common_chats(user_id=101, limit=1, max_id=-1001111111111)
    assert second.startswith("Chat ID: -555, Title: Trip")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("max_id", "cursor"),
    [(0, 0), (1111111111, 1111111111), (-1001111111111, 1111111111), (-555, 555)],
)
async def test_cursor_sent_to_telegram(client, max_id, cursor):
    await chats.get_common_chats(user_id=101, max_id=max_id)

    assert [request.max_id for request in client.requests] == [cursor]
