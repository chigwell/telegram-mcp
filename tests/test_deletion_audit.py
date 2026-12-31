"""Tests for local audit logging of destructive message operations (Closes #321)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import telethon.errors.rpcerrorlist
from telethon.tl import types

from telegram_mcp import audit, runtime
from telegram_mcp.floodgate.flood_breaker import FloodCircuitBreaker
from telegram_mcp.floodgate.rate_limit_gate import TelegramRateLimitGate
from telegram_mcp.tools import messages


@pytest.fixture
def audit_log(tmp_path, monkeypatch):
    """Provide an isolated audit log path for tests."""
    log_file = tmp_path / "audit_test.jsonl"
    monkeypatch.setenv("TELEGRAM_AUDIT_LOG", str(log_file))
    return log_file


@pytest.fixture
def mock_telethon(monkeypatch):
    """Mock Telethon client and entity resolution."""
    cl = AsyncMock()
    monkeypatch.setattr(messages, "get_client", lambda account=None: cl)
    monkeypatch.setattr(
        messages, "resolve_entity", AsyncMock(return_value=types.InputPeerUser(42, 0))
    )
    monkeypatch.setattr(messages, "ensure_connected", AsyncMock())
    return cl


def test_record_audit_event_appends_jsonl(audit_log):
    """Directly recording an audit event appends valid JSONL."""
    audit.record_audit_event(
        tool="test_tool",
        chat_id=12345,
        outcome="tested",
        account="work_account",
        message_ids=[10, 20],
        revoke=True,
        extra={"reason": "unit_test"},
    )

    lines = audit_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])

    assert data["tool"] == "test_tool"
    assert data["chat_id"] == 12345
    assert data["account"] == "work_account"
    assert data["message_ids"] == [10, 20]
    assert data["revoke"] is True
    assert data["outcome"] == "tested"
    assert data["extra"] == {"reason": "unit_test"}
    assert "timestamp" in data
    # Guarantee no message text leaks into audit
    assert "text" not in data
    assert "message" not in data


def test_record_audit_event_catches_io_errors(monkeypatch):
    """Audit logging never crashes even if file writing fails."""
    monkeypatch.setattr(audit, "get_audit_log_path", lambda: "/non/existent/path/never_write.log")
    # Should complete cleanly without raising
    audit.record_audit_event(tool="tool", chat_id=1, outcome="fail_safe")


@pytest.mark.asyncio
async def test_delete_message_audit_logged_on_success(audit_log, mock_telethon, monkeypatch):
    """Successful delete_message writes a valid audit record."""
    monkeypatch.setattr(messages, "_ids_outside_chat", AsyncMock(return_value=[]))
    mock_telethon.delete_messages.return_value = [
        types.messages.AffectedMessages(pts=1, pts_count=1)
    ]

    res = await messages.delete_message(chat_id=1001, message_id=55, account="user1")
    assert "Message 55 deleted." in res

    lines = audit_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["tool"] == "delete_message"
    assert entry["chat_id"] == 1001
    assert entry["message_ids"] == [55]
    assert entry["account"] == "user1"
    assert entry["outcome"] == "deleted"


@pytest.mark.asyncio
async def test_delete_message_audit_logged_when_telegram_deletes_nothing(
    audit_log, mock_telethon, monkeypatch
):
    monkeypatch.setattr(messages, "_ids_outside_chat", AsyncMock(return_value=[]))
    mock_telethon.delete_messages.return_value = [
        types.messages.AffectedMessages(pts=1, pts_count=0)
    ]

    await messages.delete_message(chat_id=1001, message_id=55, account="user1")

    entry = json.loads(audit_log.read_text(encoding="utf-8"))
    assert entry["outcome"] == "nothing deleted"


@pytest.mark.asyncio
async def test_delete_message_audit_logged_on_foreign_refusal(
    audit_log, mock_telethon, monkeypatch
):
    """When message belongs to another chat, refusal is recorded in the audit log."""
    monkeypatch.setattr(messages, "_ids_outside_chat", AsyncMock(return_value=[999]))

    res = await messages.delete_message(chat_id=1001, message_id=999, account="user1")
    assert "nothing was deleted" in res

    lines = audit_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["tool"] == "delete_message"
    assert entry["outcome"] == "refused: foreign message ID"
    assert entry["message_ids"] == [999]


@pytest.mark.asyncio
async def test_delete_messages_bulk_audit(audit_log, mock_telethon, monkeypatch):
    """Bulk deletion writes audit records for both success and foreign ID refusals."""
    monkeypatch.setattr(messages, "_ids_outside_chat", AsyncMock(return_value=[]))
    mock_res = AsyncMock()
    mock_res.pts_count = 3
    mock_telethon.return_value = mock_res

    res = await messages.delete_messages_bulk(
        chat_id=2002, message_ids=[1, 2, 3], revoke=True, account="admin"
    )
    assert "Deleted 3 of 3 messages" in res

    lines = audit_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["tool"] == "delete_messages_bulk"
    assert entry["chat_id"] == 2002
    assert entry["message_ids"] == [1, 2, 3]
    assert entry["revoke"] is True
    assert entry["outcome"] == "deleted 3 of 3 messages"


@pytest.mark.asyncio
async def test_delete_messages_bulk_refused_audit(audit_log, mock_telethon, monkeypatch):
    """Bulk deletion foreign ID refusal is recorded in audit log."""
    monkeypatch.setattr(messages, "_ids_outside_chat", AsyncMock(return_value=[50]))

    res = await messages.delete_messages_bulk(chat_id=2002, message_ids=[49, 50])
    assert "nothing was deleted" in res

    lines = audit_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["tool"] == "delete_messages_bulk"
    assert "refused: foreign message IDs" in entry["outcome"]


@pytest.mark.asyncio
async def test_delete_chat_history_audit(audit_log, mock_telethon):
    """delete_chat_history writes audit records for success and admin refusal."""
    mock_res = AsyncMock()
    mock_res.pts_count = 100
    mock_res.offset = 0
    mock_telethon.return_value = mock_res

    res = await messages.delete_chat_history(chat_id=3003, max_id=0, revoke=True, account="userA")
    assert "1 request done, nothing remains (pts_count=100, offset=0)" in res

    lines = audit_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["tool"] == "delete_chat_history"
    assert entry["chat_id"] == 3003
    assert entry["revoke"] is True
    assert "cleared for both parties" in entry["outcome"]


@pytest.mark.asyncio
async def test_delete_chat_history_admin_refusal_audit(audit_log, mock_telethon):
    """Admin required refusal is recorded in audit log."""
    mock_telethon.side_effect = telethon.errors.rpcerrorlist.ChatAdminRequiredError(request=None)

    res = await messages.delete_chat_history(chat_id=3003, max_id=0)
    assert "admin privileges are required" in res

    lines = audit_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["tool"] == "delete_chat_history"
    assert entry["outcome"] == "refused: ChatAdminRequiredError"


def _affected(pts_count, offset):
    return SimpleNamespace(pts=1, pts_count=pts_count, offset=offset)


@pytest.mark.asyncio
async def test_delete_chat_history_repeats_until_nothing_is_left(audit_log, mock_telethon):
    """A positive AffectedHistory offset means the same request has to be sent again."""
    mock_telethon.side_effect = [_affected(100, 7), _affected(7, 0)]

    res = await messages.delete_chat_history(chat_id=3003, max_id=900, revoke=True)

    # pts_count counts Telegram's events, so it is not presented as a number of messages.
    assert res == (
        "Chat 3003 history cleared for both parties: 2 requests done, "
        "nothing remains (pts_count=107, offset=0)."
    )
    requests = [call.args[0] for call in mock_telethon.await_args_list]
    assert [(r.max_id, r.revoke) for r in requests] == [(900, True), (900, True)]
    entry = json.loads(audit_log.read_text(encoding="utf-8"))
    assert entry["outcome"] == "cleared for both parties (pts_count=107, offset=0)"


@pytest.mark.asyncio
async def test_delete_chat_history_stops_at_the_batch_cap(audit_log, mock_telethon, monkeypatch):
    """A history longer than the cap is reported as partly cleared, not as cleared."""
    monkeypatch.setattr(messages, "_DELETE_HISTORY_MAX_BATCHES", 2, raising=False)
    mock_telethon.return_value = _affected(100, 7)

    res = await messages.delete_chat_history(chat_id=3003)

    assert mock_telethon.await_count == 2
    assert "history partly cleared for you: 2 requests done, more remains" in res
    assert "(pts_count=200, offset=7)" in res
    assert "Call delete_chat_history again" in res
    entry = json.loads(audit_log.read_text(encoding="utf-8"))
    assert entry["outcome"].startswith("partly cleared for you")


@pytest.mark.asyncio
async def test_delete_chat_history_paces_batches_with_the_local_budget(
    audit_log, mock_telethon, monkeypatch
):
    """Each request takes one channel_lifecycle slot, and a spent budget stops the loop."""
    now = [0.0]
    gate = TelegramRateLimitGate(time_func=lambda: now[0], jitter_func=lambda low, high: 0.0)
    monkeypatch.setattr(runtime, "_floodgate_gate", gate)
    monkeypatch.setattr(runtime, "_floodgate_breaker", FloodCircuitBreaker())
    mock_telethon.return_value = _affected(100, 7)

    async def clear():
        return await messages.delete_chat_history(chat_id=3003, account="userA")

    first = await clear()
    assert mock_telethon.await_count == 3
    assert "partly cleared for you: 3 requests done, more remains" in first
    assert "local pacing requires waiting 5.0 minutes" in first
    assert json.loads(audit_log.read_text(encoding="utf-8"))["extra"]["batches"] == 3

    assert "FloodGate" in await clear()
    assert mock_telethon.await_count == 3

    now[0] = 301.0
    await clear()
    assert mock_telethon.await_count == 6

    # A history that needs one request still costs one slot.
    now[0] = 602.0
    mock_telethon.return_value = _affected(5, 0)
    replies = [await clear() for _ in range(4)]
    assert mock_telethon.await_count == 9
    assert "FloodGate" in replies[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ConnectionError(),
        asyncio.CancelledError(),
        telethon.errors.rpcerrorlist.ChatAdminRequiredError(request=None),
    ],
)
async def test_delete_chat_history_reports_a_failure_between_batches(
    audit_log, mock_telethon, error
):
    """Messages already deleted are reported when a later batch fails or is cancelled."""
    mock_telethon.side_effect = [_affected(100, 7), error]

    if isinstance(error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await messages.delete_chat_history(chat_id=3003)
    else:
        res = await messages.delete_chat_history(chat_id=3003)
        assert (
            "partly cleared for you: 1 request done before this, more remains (pts_count=100)"
        ) in res
        assert ("admin privileges are required" in res) == ("ChatAdmin" in type(error).__name__)

    entry = json.loads(audit_log.read_text(encoding="utf-8"))
    assert entry["outcome"] == f"partial: {type(error).__name__}"
    assert entry["extra"] == {"max_id": 0, "batches": 1, "pts_count": 100}
