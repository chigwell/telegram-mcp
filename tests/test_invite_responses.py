"""Both invite tools keep the same privacy-aware response messages."""

from types import SimpleNamespace

import pytest
from telethon.tl import functions, types

from telegram_mcp.tools import groups


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["join_chat_by_link", "import_chat_invite"])
@pytest.mark.parametrize(
    ("existing", "blocked", "has_chat", "expected"),
    [
        (True, False, True, "You are already a member of this chat: Visible"),
        (True, True, True, "Already a member of this chat."),
        (False, False, True, "Successfully joined chat: Visible"),
        (False, True, True, "Joined chat via invite hash."),
        (False, False, False, "Joined chat via invite hash."),
    ],
)
async def test_invite_response(monkeypatch, tool_name, existing, blocked, has_chat, expected):
    chat = types.Channel(id=42, title="Visible", photo=types.ChatPhotoEmpty(), date=None)
    requests = []

    class Client:
        async def __call__(self, request):
            requests.append(request)
            if isinstance(request, functions.messages.CheckChatInviteRequest):
                return SimpleNamespace(chat=chat if existing else None)
            return SimpleNamespace(chats=[chat] if has_chat else [])

    async def connected(client):
        pass

    monkeypatch.setattr(groups, "get_client", lambda account=None: Client())
    monkeypatch.setattr(groups, "ensure_connected", connected)
    monkeypatch.setattr(groups, "is_chat_blocked", lambda *args: blocked)
    kwargs = {"link": "+hash"} if tool_name == "join_chat_by_link" else {"hash": "hash"}
    assert await getattr(groups, tool_name)(**kwargs) == expected
    assert (
        any(isinstance(r, functions.messages.ImportChatInviteRequest) for r in requests)
        != existing
    )
