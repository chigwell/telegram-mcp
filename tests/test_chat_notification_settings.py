"""Muting and unmuting a chat share one notification-settings request."""

import pytest
from telethon.tl import functions, types

from telegram_mcp.tools import chats


class _NotifyClient:
    """Fake Telegram client that records notification-settings requests."""

    def __init__(self, fail_first_call: bool = False):
        self.fail_first_call = fail_first_call
        self.requests = []

    async def __call__(self, request):
        if self.fail_first_call:
            self.fail_first_call = False
            raise AttributeError("notification settings unavailable")
        self.requests.append(request)
        return None


def _patch_client(monkeypatch, client):
    monkeypatch.setattr(chats, "get_client", lambda account=None: client)

    async def resolve_entity(chat_id, cl):
        return types.InputPeerChat(chat_id=int(chat_id))

    async def resolve_input_entity(chat_id, cl):
        return types.InputPeerChat(chat_id=int(chat_id))

    monkeypatch.setattr(chats, "resolve_entity", resolve_entity)
    monkeypatch.setattr(chats, "resolve_input_entity", resolve_input_entity)


@pytest.mark.asyncio
async def test_mute_chat_sends_far_future_mute_until(monkeypatch):
    client = _NotifyClient()
    _patch_client(monkeypatch, client)

    result = await chats.mute_chat(chat_id=42, account=None)

    assert result == "Chat 42 muted."
    request = client.requests[0]
    assert isinstance(request, functions.account.UpdateNotifySettingsRequest)
    assert request.settings.mute_until == 2**31 - 1


@pytest.mark.asyncio
async def test_unmute_chat_sends_zero_mute_until(monkeypatch):
    client = _NotifyClient()
    _patch_client(monkeypatch, client)

    result = await chats.unmute_chat(chat_id=42, account=None)

    assert result == "Chat 42 unmuted."
    request = client.requests[0]
    assert isinstance(request, functions.account.UpdateNotifySettingsRequest)
    assert request.settings.mute_until == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "expected_mute_until", "expected_previews", "expected_silent"),
    [
        ("mute_chat", 2**31 - 1, False, True),
        ("unmute_chat", 0, True, False),
    ],
)
async def test_notification_settings_fall_back_to_raw_values(
    monkeypatch, tool, expected_mute_until, expected_previews, expected_silent
):
    client = _NotifyClient(fail_first_call=True)
    _patch_client(monkeypatch, client)

    result = await getattr(chats, tool)(chat_id=42, account=None)

    assert (
        result
        == f"Chat 42 {'muted' if tool == 'mute_chat' else 'unmuted'} (using alternative method)."
    )
    request = client.requests[0]
    assert isinstance(request, functions.account.UpdateNotifySettingsRequest)
    assert request.settings == {
        "mute_until": expected_mute_until,
        "show_previews": expected_previews,
        "silent": expected_silent,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["mute_chat", "unmute_chat"])
@pytest.mark.parametrize("fallback", [False, True])
async def test_request_errors_are_reported_for_the_original_tool(monkeypatch, tool, fallback):
    events = []
    client = _NotifyClient()
    _patch_client(monkeypatch, client)

    async def resolve_entity(chat_id, cl):
        events.append("resolve")
        if fallback:
            raise AttributeError("use fallback")
        raise ValueError("primary failure")

    async def resolve_input_entity(chat_id, cl):
        events.append("resolve_input")
        raise ValueError("fallback failure")

    def format_error(name, error, **kwargs):
        events.append((name, str(error), kwargs))
        return "reported error"

    monkeypatch.setattr(chats, "resolve_entity", resolve_entity)
    monkeypatch.setattr(chats, "resolve_input_entity", resolve_input_entity)
    monkeypatch.setattr(chats, "log_and_format_error", format_error)

    assert await getattr(chats, tool)(chat_id=42, account=None) == "reported error"
    expected = ["resolve"]
    if fallback:
        expected.append("resolve_input")
    expected.append((tool, "fallback failure" if fallback else "primary failure", {"chat_id": 42}))
    assert events == expected
    assert client.requests == []
