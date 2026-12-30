"""Regression tests for optional proactive Telegram recovery."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from telegram_mcp import runner, runtime


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, 0.0),
        ("", 0.0),
        ("0", 0.0),
        ("-1", 0.0),
        ("invalid", 0.0),
        ("nan", 0.0),
        ("inf", 0.0),
        ("1", 30.0),
        ("60", 60.0),
        ("120", 120.0),
    ],
)
def test_connection_check_interval(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("TELEGRAM_CONNECTION_CHECK_INTERVAL", raising=False)
    else:
        monkeypatch.setenv("TELEGRAM_CONNECTION_CHECK_INTERVAL", raw)

    assert runner._connection_check_interval() == expected


@pytest.mark.asyncio
async def test_proactive_check_reconnects_without_tool_call(monkeypatch):
    monkeypatch.setattr(runtime, "_conn_locks", {})
    monkeypatch.setattr(runtime, "_last_conn_verified", {})
    monkeypatch.setattr(runtime, "_last_reconnect_failure", {})

    cl = MagicMock()
    cl.is_connected.return_value = False
    cl.disconnect = AsyncMock()
    cl.connect = AsyncMock()
    cl.is_user_authorized = AsyncMock(return_value=True)
    cl.catch_up = AsyncMock()

    sleeps = 0

    async def sleep(_delay):
        nonlocal sleeps
        sleeps += 1
        if sleeps > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(
        runner,
        "asyncio",
        SimpleNamespace(
            sleep=sleep,
            wait_for=asyncio.wait_for,
            CancelledError=asyncio.CancelledError,
        ),
    )

    with pytest.raises(asyncio.CancelledError):
        await runner._periodic_connection_check("test", cl, 60)

    cl.disconnect.assert_awaited_once()
    cl.connect.assert_awaited_once()
    cl.is_user_authorized.assert_awaited_once()
    cl.catch_up.assert_awaited_once()

    assert id(cl) in runtime._last_conn_verified


@pytest.mark.asyncio
async def test_connection_backoff_and_recovery(monkeypatch, capsys):
    delays = []

    async def sleep(delay):
        delays.append(delay)

        if len(delays) > 6:
            raise asyncio.CancelledError

    monkeypatch.setattr(
        runner,
        "asyncio",
        SimpleNamespace(
            sleep=sleep,
            wait_for=asyncio.wait_for,
            CancelledError=asyncio.CancelledError,
        ),
    )

    check = AsyncMock(
        side_effect=[
            ConnectionError(),
            ConnectionError(),
            ConnectionError(),
            ConnectionError(),
            None,
            None,
        ]
    )

    monkeypatch.setattr(runner, "ensure_connected", check)

    with pytest.raises(asyncio.CancelledError):
        await runner._periodic_connection_check("test", MagicMock(), 60)

    assert delays == [60, 120, 240, 300, 300, 60, 60]

    output = capsys.readouterr().err

    assert output.count("connection check failed") == 1
    assert output.count("connection recovered") == 1


@pytest.mark.asyncio
async def test_proactive_check_timeout(monkeypatch, capsys):
    delays = []

    async def sleep(delay):
        delays.append(delay)
        if len(delays) > 1:
            raise asyncio.CancelledError

    async def hanging_check(_client):
        await asyncio.Event().wait()

    monkeypatch.setattr(
        runner,
        "asyncio",
        SimpleNamespace(
            sleep=sleep,
            wait_for=asyncio.wait_for,
            CancelledError=asyncio.CancelledError,
        ),
    )

    monkeypatch.setattr(runner, "_CONNECTION_CHECK_TIMEOUT", 0.01)

    monkeypatch.setattr(runner, "ensure_connected", hanging_check)

    with pytest.raises(asyncio.CancelledError):
        await runner._periodic_connection_check("test", MagicMock(), 60)

    assert delays == [60, 120]
    assert "TimeoutError" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_failed_reconnect_invalidates_cached_health(monkeypatch):
    cl = MagicMock()

    cl.disconnect = AsyncMock()
    cl.connect = AsyncMock()
    cl.is_user_authorized = AsyncMock(return_value=True)
    cl.catch_up = AsyncMock(side_effect=ConnectionError())

    monkeypatch.setattr(runtime, "_last_conn_verified", {id(cl): 123.0})

    with pytest.raises(ConnectionError):
        await runtime._force_reconnect(cl)

    assert id(cl) not in runtime._last_conn_verified


@pytest.mark.asyncio
async def test_background_check_stops_before_disconnect(monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    cl = MagicMock()
    cl.get_dialogs = AsyncMock()

    async def disconnect():
        assert cancelled.is_set()

    cl.disconnect = AsyncMock(side_effect=disconnect)

    async def periodic(*args):
        started.set()

        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def serve(_transport):
        await asyncio.wait_for(started.wait(), timeout=2)

    monkeypatch.setattr(runner, "clients", {"test": cl})
    monkeypatch.setattr(runner, "_session_locks", {})
    monkeypatch.setattr(runner, "_connect_or_skip", AsyncMock())
    monkeypatch.setattr(runner, "_serve", serve)
    monkeypatch.setattr(runner, "_periodic_connection_check", periodic)
    monkeypatch.setattr(runner, "_catch_up_interval", lambda: 0)
    monkeypatch.setenv("TELEGRAM_CONNECTION_CHECK_INTERVAL", "60")
    monkeypatch.setenv("MCP_TRANSPORT", "stdio")

    await runner._main()

    assert cancelled.is_set()
    cl.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_unusable_session_stops_background_retries(monkeypatch, capsys):
    monkeypatch.setattr(runtime, "_conn_locks", {})
    monkeypatch.setattr(runtime, "_last_conn_verified", {})
    monkeypatch.setattr(runtime, "_last_reconnect_failure", {})

    cl = MagicMock()
    cl.is_connected.return_value = False
    cl.disconnect = AsyncMock()
    cl.connect = AsyncMock()
    cl.is_user_authorized = AsyncMock(return_value=False)
    cl.catch_up = AsyncMock()

    cl.connect.side_effect = runtime.AuthKeyDuplicatedError(request=None)

    sleeps = []

    async def sleep(delay):
        sleeps.append(delay)
        assert len(sleeps) == 1, "Unexpected retry"

    monkeypatch.setattr(
        runner,
        "asyncio",
        SimpleNamespace(
            sleep=sleep,
            wait_for=asyncio.wait_for,
            CancelledError=asyncio.CancelledError,
        ),
    )

    await runner._periodic_connection_check("test", cl, 60)

    cl.connect.assert_awaited_once()
    cl.catch_up.assert_not_awaited()

    assert sleeps == [60]
    assert id(cl) not in runtime._last_conn_verified
    assert "requires manual re-authorization" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_cancellation_during_reconnect_releases_lock(monkeypatch):
    monkeypatch.setattr(runtime, "_conn_locks", {})
    monkeypatch.setattr(runtime, "_last_conn_verified", {})
    monkeypatch.setattr(runtime, "_last_reconnect_failure", {})

    started = asyncio.Event()
    cancelled = asyncio.Event()

    cl = MagicMock()
    cl.is_connected.return_value = False
    cl.disconnect = AsyncMock()
    cl.is_user_authorized = AsyncMock(return_value=True)
    cl.catch_up = AsyncMock()

    async def connect():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    cl.connect = AsyncMock(side_effect=connect)

    runtime._last_conn_verified[id(cl)] = 123.0

    task = asyncio.create_task(runtime.ensure_connected(cl))

    try:
        await asyncio.wait_for(started.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert cancelled.is_set()
    assert not runtime._conn_locks[id(cl)].locked()
    assert id(cl) not in runtime._last_conn_verified

    cl.catch_up.assert_not_awaited()


@pytest.mark.asyncio
async def test_ambiguous_authorization_failure_is_retried(monkeypatch, capsys):
    monkeypatch.setattr(runtime, "_conn_locks", {})
    monkeypatch.setattr(runtime, "_last_conn_verified", {})
    monkeypatch.setattr(runtime, "_last_reconnect_failure", {})
    monkeypatch.setattr(runtime, "_RECONNECT_FAILURE_TTL", 0)

    cl = MagicMock()
    cl.is_connected.return_value = False
    cl.disconnect = AsyncMock()
    cl.connect = AsyncMock()
    cl.is_user_authorized = AsyncMock(side_effect=[False, True])
    cl.catch_up = AsyncMock()

    delays = []

    async def sleep(delay):
        delays.append(delay)
        if len(delays) > 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(
        runner,
        "asyncio",
        SimpleNamespace(
            sleep=sleep,
            wait_for=asyncio.wait_for,
            CancelledError=asyncio.CancelledError,
        ),
    )

    with pytest.raises(asyncio.CancelledError):
        await runner._periodic_connection_check("test", cl, 60)

    assert delays == [60, 120, 60]
    assert cl.connect.await_count == 2
    cl.catch_up.assert_awaited_once()

    output = capsys.readouterr().err

    assert "connection check failed" in output
    assert "connection recovered" in output
    assert "checks stopped" not in output


@pytest.mark.asyncio
async def test_shielded_disconnect_keeps_reconnect_lock(monkeypatch):
    monkeypatch.setattr(runtime, "_conn_locks", {})
    monkeypatch.setattr(runtime, "_last_conn_verified", {})
    monkeypatch.setattr(runtime, "_last_reconnect_failure", {})

    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def disconnect():
        started.set()
        await release.wait()
        finished.set()

    cl = MagicMock()
    cl.is_connected.return_value = False

    # Model Telethon's actual shielded disconnect behavior.
    cl.disconnect = MagicMock(
        side_effect=lambda: asyncio.shield(asyncio.create_task(disconnect()))
    )

    cl.connect = AsyncMock()
    cl.is_user_authorized = AsyncMock(return_value=True)
    cl.catch_up = AsyncMock()

    task = asyncio.create_task(runtime.ensure_connected(cl))

    await asyncio.wait_for(started.wait(), timeout=2)

    task.cancel()

    try:
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert not task.done()
        assert runtime._conn_locks[id(cl)].locked()
        assert not finished.is_set()

        cl.connect.assert_not_awaited()
    finally:
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)

    assert finished.is_set()
    assert not runtime._conn_locks[id(cl)].locked()

    cl.connect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("readonly", [True, False])
async def test_reconnect_in_a_tool_keeps_the_blocklist_for_later_updates(monkeypatch, readonly):
    # An action tool may act on a blocked chat, so its own checks skip the blocklist.
    monkeypatch.setattr(runtime, "_conn_locks", {})
    monkeypatch.setattr(runtime, "_last_conn_verified", {})
    monkeypatch.setattr(runtime, "_last_reconnect_failure", {})
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", None)
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "@hidden")
    updates = asyncio.Queue()
    loops = []

    async def update_loop():
        return runtime.is_chat_allowed(42, await updates.get())

    async def connect():
        loops.append(asyncio.create_task(update_loop()))  # Telethon starts its own here.

    cl = MagicMock()
    cl.is_connected.return_value = False
    cl.disconnect = AsyncMock()
    cl.connect = connect
    cl.is_user_authorized = AsyncMock(return_value=True)
    cl.catch_up = AsyncMock()
    monkeypatch.setattr(runtime, "clients", {"default": cl})

    @runtime.with_account(readonly=readonly)
    async def tool(account=None):
        await runtime.ensure_connected(cl)
        return runtime.is_chat_allowed(42, SimpleNamespace(username="hidden"))

    assert await tool() is not readonly
    updates.put_nowait(SimpleNamespace(username="hidden"))
    assert await loops[0] is False
