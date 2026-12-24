"""create_group reports the new group's ID and the users Telegram did not add."""

from types import SimpleNamespace

import pytest
from telethon.tl import functions, types

from telegram_mcp.tools import groups

GROUP = types.Chat(
    id=555,
    title="Trip",
    photo=types.ChatPhotoEmpty(),
    participants_count=2,
    date=None,
    version=1,
)


class FakeClient:
    """Answers messages.createChat as Telegram does, with messages.InvitedUsers."""

    def __init__(self, missing=()):
        self.requests = []
        self.missing = missing

    async def __call__(self, request):
        self.requests.append(request)
        return types.messages.InvitedUsers(
            updates=types.Updates(updates=[], users=[], chats=[GROUP], date=None, seq=0),
            missing_invitees=[types.MissingInvitee(user_id=user_id) for user_id in self.missing],
        )

    async def get_dialogs(self, **kwargs):
        # Pinned chats come first, so the new group is not among the latest dialogs.
        return [SimpleNamespace(title=f"Pinned {i}", entity=None) for i in range(5)]


async def _create_group(monkeypatch, client):
    async def resolve(user_id, cl):
        return SimpleNamespace(id=user_id)

    monkeypatch.setattr(groups, "get_client", lambda account=None: client)
    monkeypatch.setattr(groups, "resolve_entity", resolve)

    message = await groups.create_group(title="Trip", user_ids=[41, 42, 43])

    (request,) = client.requests
    assert isinstance(request, functions.messages.CreateChatRequest)
    return message


@pytest.mark.asyncio
async def test_reports_the_marked_group_id(monkeypatch):
    message = await _create_group(monkeypatch, FakeClient())

    assert message == "Group created with ID: -555"


@pytest.mark.asyncio
async def test_lists_users_telegram_did_not_add(monkeypatch):
    message = await _create_group(monkeypatch, FakeClient(missing=[42, 43]))

    assert message == "Group created with ID: -555 (not added: 42, 43)"
