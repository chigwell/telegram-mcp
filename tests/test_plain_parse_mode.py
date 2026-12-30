"""parse_mode='plain' sends the text as written.

send_file, send_scheduled_message and save_draft take 'plain'. send_message,
reply_to_message, edit_message and set_quick_reply passed the word on to Telethon,
which has no such mode, so nothing was sent.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl import functions, types

from telegram_mcp import runtime
from telegram_mcp.tools import messages, quick_replies

TEXT = "keep __init__, **stars** and <b>tags</b>"
DATE = datetime(2026, 12, 30, tzinfo=timezone.utc)
CALLS = {
    "send_message": {"chat_id": 22, "message": TEXT},
    "reply_to_message": {"chat_id": 22, "message_id": 3, "text": TEXT},
    "edit_message": {"chat_id": 22, "message_id": 3, "new_text": TEXT},
    "set_quick_reply": {"shortcut": "hi", "message": TEXT},
}


class _Client(TelegramClient):
    """Real Telethon parsing and request building; only the network is replaced."""

    def __init__(self):
        super().__init__(StringSession(), 1, "0" * 32)
        self.sent = []

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        if isinstance(request, functions.messages.GetQuickRepliesRequest):
            return types.messages.QuickReplies(quick_replies=[], messages=[], chats=[], users=[])
        self.sent.append((request.message, list(request.entities or [])))
        return types.Updates(updates=[], users=[], chats=[], date=DATE, seq=0)


@pytest.fixture
def client(monkeypatch):
    cl = _Client()
    monkeypatch.setattr(runtime, "clients", {"default": cl})
    for module in (messages, quick_replies):
        monkeypatch.setattr(module, "get_client", lambda account=None: cl)
    peer = types.InputPeerUser(22, 1)
    monkeypatch.setattr(messages, "resolve_entity", AsyncMock(return_value=peer))
    monkeypatch.setattr(quick_replies, "ensure_connected", AsyncMock())
    return cl


async def _call(tool, **extra):
    result = await runtime.mcp.call_tool(tool, {"account": "default", **CALLS[tool], **extra})
    (block,) = result[0] if isinstance(result, tuple) else result
    return block.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["plain", "PLAIN"])
@pytest.mark.parametrize("tool", CALLS)
async def test_plain_sends_the_text_as_written(client, tool, mode):
    answer = await _call(tool, parse_mode=mode)

    assert "error occurred" not in answer
    assert client.sent == [(TEXT, [])]


@pytest.mark.asyncio
async def test_edit_without_parse_mode_is_still_markdown(client):
    await _call("edit_message")

    ((text, entities),) = client.sent
    assert text == "keep init, stars and <b>tags</b>"
    assert [type(entity) for entity in entities] == [
        types.MessageEntityItalic,
        types.MessageEntityBold,
    ]
