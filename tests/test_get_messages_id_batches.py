"""Exercise exact-ID reads through Telethon with an in-memory Telegram server."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient, functions, requestiter, types
from telethon.sessions import StringSession

from telegram_mcp import runtime
from telegram_mcp.tools import messages

DATE = datetime(2026, 12, 8, tzinfo=timezone.utc)
PEER = types.User(id=42, first_name="Reader", access_hash=1)
MISSING_ID = 203


class TelegramStub(TelegramClient):
    def __init__(self):
        super().__init__(StringSession(), 12345, "dummy_hash")
        self.requests = []

    async def __call__(self, request, **kwargs):
        assert isinstance(request, functions.messages.GetMessagesRequest)
        ids = [item.id if isinstance(item, types.InputMessageID) else item for item in request.id]
        self.requests.append(ids)
        return types.messages.Messages(
            messages=[
                (
                    types.MessageEmpty(id=message_id, peer_id=types.PeerUser(PEER.id))
                    if message_id == MISSING_ID
                    else types.Message(
                        id=message_id,
                        peer_id=types.PeerUser(PEER.id),
                        date=DATE,
                        message="message",
                    )
                )
                for message_id in reversed(ids)
            ],
            chats=[],
            users=[PEER],
            topics=[],
        )


@pytest.mark.asyncio
async def test_exact_reads_keep_telethon_batching_pacing_and_caller_order(monkeypatch):
    client = TelegramStub()
    sleep = AsyncMock()
    monkeypatch.setattr(requestiter, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(requestiter, "time", SimpleNamespace(time=lambda: 5000))
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", AsyncMock(return_value=PEER))
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "off")
    ids = list(range(1, 302))

    result = await messages.get_messages(PEER.id, message_ids=ids)

    assert client.requests == [ids[:100], ids[100:200], ids[200:300], ids[300:]]
    assert [call.args[0] for call in sleep.await_args_list if call.args[0] > 0] == [10, 10, 10]
    rows = result.splitlines()
    assert [int(line.split(" | ")[0].removeprefix("ID: ")) for line in rows[:-1]] == [
        message_id for message_id in ids if message_id != MISSING_ID
    ]
    assert rows[-1] == f"Not found: [{MISSING_ID}]"
