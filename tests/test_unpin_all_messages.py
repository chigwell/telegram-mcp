"""unpin_all_messages must unpin every message, not just the first batch."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import telethon.errors.rpcerrorlist
from telethon.tl import types

from telegram_mcp import runtime
from telegram_mcp.floodgate.flood_breaker import FloodCircuitBreaker
from telegram_mcp.floodgate.rate_limit_gate import RateLimitSpec, TelegramRateLimitGate
from telegram_mcp.tools import messages


@pytest.fixture
def client(monkeypatch):
    cl = AsyncMock()
    monkeypatch.setattr(messages, "get_client", lambda account=None: cl)
    monkeypatch.setattr(
        messages, "resolve_entity", AsyncMock(return_value=types.InputPeerUser(42, 0))
    )
    monkeypatch.setattr(messages, "ensure_connected", AsyncMock())
    return cl


def _affected(offset):
    return SimpleNamespace(pts=1, pts_count=100, offset=offset)


@pytest.mark.asyncio
async def test_unpin_all_messages_repeats_until_nothing_is_left(client):
    """A positive AffectedHistory offset means the same request has to be sent again."""
    client.side_effect = [_affected(7), _affected(0)]

    res = await messages.unpin_all_messages(chat_id=3003)

    assert res == "All messages unpinned in chat 3003."
    assert client.await_count == 2


@pytest.mark.asyncio
async def test_unpin_all_messages_stops_at_the_batch_cap(client, monkeypatch):
    monkeypatch.setattr(messages, "_UNPIN_ALL_MAX_BATCHES", 2, raising=False)
    client.return_value = _affected(7)

    res = await messages.unpin_all_messages(chat_id=3003)

    assert client.await_count == 2
    assert res == (
        "Chat 3003 is only partly unpinned: 2 requests done, more messages are still pinned. "
        "Call unpin_all_messages again to continue."
    )


@pytest.mark.asyncio
async def test_unpin_all_messages_paces_batches_with_the_local_budget(client, monkeypatch):
    """Each request takes one send slot, and a spent budget stops the loop."""
    now = [0.0]
    gate = TelegramRateLimitGate(
        category_limits={"send": RateLimitSpec(max_calls=3, window_sec=60.0)},
        time_func=lambda: now[0],
        jitter_func=lambda low, high: 0.0,
    )
    monkeypatch.setattr(runtime, "_floodgate_gate", gate)
    monkeypatch.setattr(runtime, "_floodgate_breaker", FloodCircuitBreaker())
    client.return_value = _affected(7)

    async def unpin():
        return await messages.unpin_all_messages(chat_id=3003, account="userA")

    first = await unpin()
    assert client.await_count == 3
    assert "partly unpinned: 3 requests done" in first
    assert "local pacing requires waiting 60 seconds" in first

    assert "FloodGate" in await unpin()
    assert client.await_count == 3

    now[0] = 61.0
    client.return_value = _affected(0)
    assert await unpin() == "All messages unpinned in chat 3003."
    assert client.await_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [ConnectionError(), telethon.errors.rpcerrorlist.ChatAdminRequiredError(request=None)],
)
async def test_unpin_all_messages_reports_a_failure_between_batches(client, error):
    client.side_effect = [_affected(7), error]

    res = await messages.unpin_all_messages(chat_id=3003)

    assert "partly unpinned: 1 request done before this" in res
    assert ("admin privileges are required" in res) == ("ChatAdmin" in type(error).__name__)


@pytest.mark.asyncio
async def test_unpin_all_messages_stays_cancellable_between_batches(client):
    client.side_effect = [_affected(7), asyncio.CancelledError()]

    with pytest.raises(asyncio.CancelledError):
        await messages.unpin_all_messages(chat_id=3003)
