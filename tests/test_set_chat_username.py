"""Tests for set_chat_username."""

from types import SimpleNamespace

import pytest
from telethon.errors import rpcerrorlist
from telethon.tl import functions, types

from telegram_mcp.tools import groups

CHANNEL_ID = 5776760261


class FakeClient:
    def __init__(self, fail=None):
        self.requests = []
        self.fail = fail

    async def __call__(self, request):
        self.requests.append(request)
        if self.fail:
            raise self.fail
        return SimpleNamespace()


def _channel(usernames=None):
    return types.Channel(
        id=CHANNEL_ID,
        title="Channel",
        photo=types.ChatPhotoEmpty(),
        date=None,
        broadcast=True,
        access_hash=67890,
        usernames=usernames,
    )


def _basic_group():
    return types.Chat(
        id=CHANNEL_ID,
        title="Basic Group",
        photo=types.ChatPhotoEmpty(),
        participants_count=3,
        date=None,
        version=1,
    )


def _patch(monkeypatch, client, entity):
    async def fake_resolve(identifier, cl):
        return entity

    async def fake_connected(cl):
        return None

    monkeypatch.setattr(groups, "get_client", lambda account=None: client)
    monkeypatch.setattr(groups, "resolve_entity", fake_resolve)
    monkeypatch.setattr(groups, "ensure_connected", fake_connected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "username",
    ["new_name", "@new_name", " @new_name ", "t.me/new_name", "https://t.me/new_name"],
)
async def test_sets_public_username(monkeypatch, username):
    client = FakeClient()
    channel = _channel()
    _patch(monkeypatch, client, channel)

    result = await groups.set_chat_username(chat_id=-100, username=username, account=None)

    (request,) = client.requests
    assert isinstance(request, functions.channels.UpdateUsernameRequest)
    assert request.channel is channel
    assert request.username == "new_name"
    assert "t.me/new_name" in result


@pytest.mark.asyncio
async def test_empty_username_makes_chat_private(monkeypatch):
    client = FakeClient()
    _patch(monkeypatch, client, _channel())

    result = await groups.set_chat_username(chat_id=-100, username="", account=None)

    (request,) = client.requests
    assert request.username == ""
    assert "private" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("username", ["@", "@@@", " @@ ", "https://t.me/"])
async def test_username_of_only_at_signs_is_rejected_without_request(monkeypatch, username):
    client = FakeClient()
    _patch(monkeypatch, client, _channel())

    result = await groups.set_chat_username(chat_id=-100, username=username, account=None)

    assert client.requests == []
    assert result.startswith("Error: the username is empty")


@pytest.mark.asyncio
async def test_removal_reports_active_collectible_username(monkeypatch):
    client = FakeClient()
    usernames = [
        types.Username(username="old_name", editable=True, active=True),
        types.Username(username="collect", editable=False, active=True),
        types.Username(username="inactive", editable=False, active=False),
    ]
    _patch(monkeypatch, client, _channel(usernames))

    result = await groups.set_chat_username(chat_id=-100, username="", account=None)

    (request,) = client.requests
    assert request.username == ""
    assert "still public at t.me/collect" in result
    assert "inactive" not in result
    assert "now private" not in result


@pytest.mark.asyncio
async def test_basic_group_is_rejected_without_request(monkeypatch):
    client = FakeClient()
    _patch(monkeypatch, client, _basic_group())

    result = await groups.set_chat_username(chat_id=-100, username="new_name", account=None)

    assert client.requests == []
    assert result.startswith("Error: only channels and supergroups")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, expected",
    [
        (rpcerrorlist.UsernameOccupiedError(request=None), "already taken"),
        (rpcerrorlist.UsernameInvalidError(request=None), "invalid"),
        (rpcerrorlist.UsernamePurchaseAvailableError(request=None), "Fragment"),
        (rpcerrorlist.ChannelsAdminPublicTooMuchError(request=None), "maximum number"),
        (rpcerrorlist.ChatAdminRequiredError(request=None), "only the owner"),
        (rpcerrorlist.UsernameNotModifiedError(request=None), "already has this username"),
    ],
)
async def test_telegram_errors_are_explained(monkeypatch, error, expected):
    _patch(monkeypatch, FakeClient(fail=error), _channel())

    result = await groups.set_chat_username(chat_id=-100, username="new_name", account=None)

    assert expected in result
