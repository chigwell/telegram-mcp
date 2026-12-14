import asyncio
import hashlib
import json
import time
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request
from telethon import TelegramClient, errors, functions, types
from telethon.sessions import MemorySession

from telegram_mcp.tools import local_document as doc


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    file = tmp_path / "sample.mp4"
    file.write_bytes(b"mp4-data")
    digest = hashlib.sha256(file.read_bytes()).hexdigest()
    grant = tmp_path / "grant.json"
    grant.write_text(
        json.dumps(
            dict(
                action="send_document",
                path=str(file),
                account="sample",
                chat_id=101,
                sha256=digest,
                expires=int(time.time()) + 600,
                size=file.stat().st_size,
            )
        )
    )
    grant.chmod(0o600)
    monkeypatch.setenv("TELEGRAM_LOCAL_STREAM_GRANT", str(grant))
    request = Request(
        dict(
            type="http",
            scheme="http",
            client=("127.0.0.1", 123),
            path="/mcp",
            headers=[(b"host", b"127.0.0.1:8779")],
        )
    )
    ctx = Obj(request_context=Obj(request=request), report_progress=AsyncMock())
    message = Obj(
        id=99,
        out=True,
        chat_id=101,
        file=Obj(name=file.name),
        video=None,
        message="",
        document=Obj(id=77, size=8),
    )
    client = AsyncMock(return_value=True)
    client._sender = Obj(send=client)
    client._flood_waited_requests = {}
    client._call = lambda sender, request: sender.send(request)
    client.send_file.return_value = message
    client.get_messages.return_value = message
    monkeypatch.setattr(doc.runtime, "get_client", lambda account: client)
    monkeypatch.setattr(doc.runtime, "resolve_entity", AsyncMock(return_value=types.User(id=101)))
    monkeypatch.setattr(doc.runtime, "is_chat_blocked", lambda *args: False)
    return Obj(file=file, grant=grant, client=client, ctx=ctx, sha=digest)


async def send(d, peer=101, account="sample"):
    return await doc.send_local_document(chat_id=peer, sha256=d.sha, account=account, ctx=d.ctx)


@pytest.mark.asyncio
async def test_shared_directory_cannot_authorize_an_upload(delivery, monkeypatch):
    monkeypatch.setattr(doc.runtime, "SERVER_ALLOWED_ROOTS", [delivery.grant.parent])
    with pytest.raises(doc.ToolError):
        await send(delivery)
    assert delivery.grant.exists()
    delivery.client.assert_not_awaited()
    delivery.client.send_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejected_recipient_is_reported_before_dispatch(delivery, monkeypatch):
    monkeypatch.setattr(doc.runtime.mcp, "get_context", lambda: delivery.ctx)
    monkeypatch.setattr(doc.runtime, "is_chat_allowlist_enabled", lambda: True)
    monkeypatch.setattr(doc.runtime, "is_chat_allowed", lambda *args: False)
    monkeypatch.setattr(doc.runtime, "check_chat_access", lambda *args: "private rejection")
    result = await doc.runtime.mcp.call_tool(
        "send_local_document", {"chat_id": 101, "account": "sample", "sha256": delivery.sha}
    )
    assert result.isError and result.meta["telegram_mcp/delivery"] == "not_sent"
    assert "private rejection" not in result.model_dump_json()
    delivery.client.send_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["gate", "upload"])
async def test_mcp_marks_only_proven_pre_send_refusals(delivery, monkeypatch, stage):
    monkeypatch.setattr(doc.runtime.mcp, "get_context", lambda: delivery.ctx)
    if stage == "gate":
        doc.runtime._record_account_flood("send_local_document", "sample", 90)
    else:
        delivery.client.side_effect = errors.FloodPremiumWaitError(request=None, capture=30)
    result = await doc.runtime.mcp.call_tool(
        "send_local_document", {"chat_id": 101, "account": "sample", "sha256": delivery.sha}
    )
    assert result.isError and result.meta["telegram_mcp/delivery"] == "not_sent"
    assert "Rate limit exceeded" in result.content[0].text
    expected = 300 if stage == "gate" else 30
    assert f"waiting {expected} seconds" in result.content[0].text
    delivery.client.send_file.assert_not_awaited()
    assert delivery.grant.exists() == (stage == "gate")


@pytest.mark.asyncio
async def test_mcp_never_echoes_a_transport_error_before_dispatch(delivery, monkeypatch):
    monkeypatch.setattr(doc.runtime.mcp, "get_context", lambda: delivery.ctx)
    delivery.client.side_effect = doc.ToolError("private transport details")
    result = await doc.runtime.mcp.call_tool(
        "send_local_document", {"chat_id": 101, "account": "sample", "sha256": delivery.sha}
    )
    assert result.isError and result.meta["telegram_mcp/delivery"] == "not_sent"
    assert "private transport details" not in result.model_dump_json()
    delivery.client.send_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["send", "verify"])
async def test_mcp_never_confirms_non_delivery_after_dispatch(delivery, monkeypatch, stage):
    monkeypatch.setattr(doc.runtime.mcp, "get_context", lambda: delivery.ctx)
    rpc = delivery.client.send_file if stage == "send" else delivery.client.get_messages
    rpc.side_effect = errors.FloodWaitError(request=None, capture=90)
    with pytest.raises(doc.ToolError, match="Do not retry"):
        await doc.runtime.mcp.call_tool(
            "send_local_document", {"chat_id": 101, "account": "sample", "sha256": delivery.sha}
        )
    delivery.client.send_file.assert_awaited_once()


@pytest.mark.asyncio
async def test_exact_document_once_and_read_back(delivery):
    d = delivery
    assert json.loads(await send(d))["message_id"] == 99
    assert d.client.send_file.await_args.kwargs["force_document"] is True
    assert "caption" not in d.client.send_file.await_args.kwargs
    assert d.client.get_messages.await_args.kwargs["ids"] == 99
    with pytest.raises(doc.ToolError):
        await send(d)
    d.client.send_file.assert_awaited_once()


@pytest.mark.asyncio
async def test_wrong_recipient_account_and_changed_bytes_cannot_upload(delivery):
    d = delivery
    with pytest.raises(doc.ToolError):
        await send(d, peer=202)
    with pytest.raises(doc.ToolError):
        await send(d, account="other")
    d.file.write_bytes(b"bad-data")
    with pytest.raises(doc.ToolError):
        await send(d)
    d.client.assert_not_awaited()
    d.client.send_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejected_part_stops_before_message(delivery):
    delivery.client.return_value = False
    with pytest.raises(doc.ToolError):
        await send(delivery)
    delivery.client.send_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnected", [False, True])
async def test_lost_receipt_is_not_retried(delivery, disconnected):
    delivery.client.get_messages.return_value = None
    if disconnected:
        delivery.client.get_messages.side_effect = ConnectionError("private transport details")
    with pytest.raises(doc.ToolError, match="Delivery uncertain") as failure:
        await send(delivery)
    assert "private transport details" not in str(failure.value)
    assert "Do not retry" in str(failure.value)
    with pytest.raises(doc.ToolError):
        await send(delivery)
    delivery.client.send_file.assert_awaited_once()


@pytest.mark.asyncio
async def test_lost_drive_does_not_expose_the_source_path(delivery):
    async def resolve(chat_id, client):
        delivery.file.unlink()
        return types.User(id=chat_id)

    doc.runtime.resolve_entity.side_effect = resolve
    with pytest.raises(doc.ToolError) as failure:
        await send(delivery)
    assert str(delivery.file) not in str(failure.value)
    delivery.client.assert_not_awaited()
    delivery.client.send_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_replacing_grant_during_preflight_cannot_send_or_consume_the_new_grant(delivery):
    d = delivery
    replacement = d.grant.with_suffix(".new")
    replacement.write_text(d.grant.read_text())
    replacement.chmod(0o600)

    async def resolve(chat_id, client):
        replacement.replace(d.grant)
        return types.User(id=chat_id)

    doc.runtime.resolve_entity.side_effect = resolve
    with pytest.raises(doc.ToolError, match="changed"):
        await send(d)
    assert d.grant.exists()
    d.client.assert_not_awaited()
    d.client.send_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["upload", "send", "verify"])
@pytest.mark.parametrize("wait", [errors.FloodWaitError, errors.FloodPremiumWaitError])
async def test_flood_wait_never_repeats_a_document(delivery, stage, wait):
    client = delivery.client
    rpc = {"upload": client, "send": client.send_file, "verify": client.get_messages}[stage]
    rpc.side_effect = wait(request=None, capture=90)
    # After dispatch the wait is for checking the chat, never for repeating the send.
    expected = 300 if stage == "upload" else 90
    with pytest.raises(doc.ToolError, match=f"{expected} seconds") as exc:
        await send(delivery)
    with pytest.raises(doc.ToolError, match="FloodGate"):
        await send(delivery)
    if stage == "upload":
        client.send_file.assert_not_awaited()
    else:
        assert "Do not retry" in str(exc.value)
        client.send_file.assert_awaited_once()
    assert not delivery.grant.exists()


def app_config(default=4000, premium=8000):
    return types.help.AppConfig(
        hash=1,
        config=types.JsonObject(
            [
                types.JsonObjectValue("upload_max_fileparts_default", types.JsonNumber(default)),
                types.JsonObjectValue("upload_max_fileparts_premium", types.JsonNumber(premium)),
            ]
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("premium, parts", [(False, 4000), (True, 8000)])
async def test_upload_limit_checked_before_consuming_grant_or_uploading(delivery, premium, parts):
    d = delivery
    d.client.get_me.return_value = types.User(id=1, premium=premium)
    d.client.return_value = app_config()
    grant = json.loads(d.grant.read_text())
    grant["size"] = parts * doc.BLOCK + 1
    d.grant.write_text(json.dumps(grant))
    with pytest.raises(doc.ToolError, match="exceeds"):
        await send(d)
    assert d.grant.is_file()
    assert isinstance(d.client.await_args.args[0], functions.help.GetAppConfigRequest)
    d.client.assert_awaited_once()
    d.client.send_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("premium, limit", [(False, 3990), (True, 7990)])
async def test_upload_limits_follow_live_config_at_exact_boundary(delivery, premium, limit):
    client = delivery.client
    client.get_me.return_value = types.User(id=1, premium=premium)
    client.return_value = app_config(default=3990, premium=7990)
    await doc._check_upload_limit(client, limit * doc.BLOCK)
    with pytest.raises(doc.ToolError, match="exceeds"):
        await doc._check_upload_limit(client, limit * doc.BLOCK + 1)


@pytest.mark.asyncio
async def test_untrusted_or_expired_grant_and_blocked_chat_cannot_send(delivery, monkeypatch):
    d = delivery
    d.grant.chmod(0o644)
    with pytest.raises(doc.ToolError):
        await send(d)
    d.grant.chmod(0o600)
    with monkeypatch.context() as patch:
        patch.setattr(doc.runtime, "is_chat_blocked", lambda *args: True)
        with pytest.raises(doc.ToolError):
            await send(d)
    d.grant.write_text(json.dumps({**json.loads(d.grant.read_text()), "expires": 0}))
    with pytest.raises(doc.ToolError):
        await send(d)
    d.client.assert_not_awaited()
    d.client.send_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_small_part_and_logical_send_use_separate_budgets(delivery, monkeypatch, enabled):
    monkeypatch.setenv("TELEGRAM_FLOODGATE", "1" if enabled else "0")
    gate, _ = doc.runtime._floodgate()

    async def save(request):
        assert isinstance(request, functions.upload.SaveFilePartRequest)
        usage = gate.snapshot("sample")["categories"]
        assert usage["send"]["used"] == usage["default"]["used"] == int(enabled)
        return True

    delivery.client.side_effect = save
    await send(delivery)
    delivery.client.send_file.assert_awaited_once()


def set_document(d, data):
    d.file.write_bytes(data)
    d.sha = hashlib.sha256(data).hexdigest()
    grant = json.loads(d.grant.read_text())
    grant.update(size=len(data), sha256=d.sha)
    d.grant.write_text(json.dumps(grant))
    d.client.send_file.return_value.document.size = len(data)


@pytest.mark.asyncio
async def test_big_parts_have_exact_offsets_and_count_across_budget_wait(delivery, monkeypatch):
    d = delivery
    data = b"x" * (10 * 1024**2) + b"tail"
    set_document(d, data)
    now = 0
    monkeypatch.setattr(doc, "time", Obj(time=time.time, monotonic=lambda: now))
    gate = doc.runtime.TelegramRateLimitGate(time_func=lambda: now, jitter_func=lambda *_: 0)
    doc.runtime._floodgate()
    monkeypatch.setattr(doc.runtime, "_floodgate_gate", gate)
    assert gate.try_acquire("sample", "default", slots=992) == 0
    chunks = []

    async def save(request):
        if isinstance(request, functions.help.GetAppConfigRequest):
            return app_config()
        assert isinstance(request, functions.upload.SaveBigFilePartRequest)
        used = gate.snapshot("sample")["categories"]["default"]["used"]
        assert used == (992 + len(chunks)) % 1000 + 1
        chunks.append(request)
        return True

    async def advance(delay):
        nonlocal now
        assert delay == 60 and len(chunks) == 8
        d.client.send_file.assert_not_awaited()
        now += delay

    d.client.side_effect = save
    monkeypatch.setattr(asyncio, "sleep", advance)
    await send(d)
    assert now == 60 and gate.snapshot("sample")["categories"]["default"]["used"] == 13
    d.client.send_file.assert_awaited_once()
    d.client.get_messages.assert_awaited_once()
    uploaded = d.client.send_file.await_args.args[1]
    assert isinstance(uploaded, types.InputFileBig)
    assert [r.file_part for r in chunks] == list(range(21))
    assert {r.file_total_parts for r in chunks} == {21}
    assert {r.file_id for r in chunks} == {uploaded.id}
    assert b"".join(r.bytes for r in chunks) == data


@pytest.mark.asyncio
@pytest.mark.parametrize("rpc_seconds, sleeps", [(3, [2]), (6, [])])
async def test_budget_wait_includes_time_spent_draining_in_flight_parts(
    delivery, monkeypatch, rpc_seconds, sleeps
):
    set_document(delivery, bytes(doc.BLOCK + 1))
    now = 0
    gate = doc.runtime.TelegramRateLimitGate(time_func=lambda: now, jitter_func=lambda *_: 0)
    doc.runtime._floodgate()
    monkeypatch.setattr(doc.runtime, "_floodgate_gate", gate)
    assert gate.try_acquire("sample", "default", slots=999) == 0
    now = 55
    expires = json.loads(delivery.grant.read_text())["expires"]
    clock = Obj(time=lambda: expires - 65 + now, monotonic=lambda: now)
    monkeypatch.setattr(doc, "time", clock)
    dispatched = []
    delays = []
    yield_control = asyncio.sleep

    async def save(request):
        nonlocal now
        dispatched.append((request.file_part, now))
        if request.file_part == 0:
            # The other part sees a five-second deferral while this RPC is pending.
            await yield_control(0)
            now += rpc_seconds
        return True

    async def advance(delay):
        nonlocal now
        delays.append(delay)
        now += delay

    delivery.client.side_effect = save
    monkeypatch.setattr(asyncio, "sleep", advance)
    await send(delivery)
    assert delays == sleeps
    assert dispatched == [(0, 55), (1, max(60, 55 + rpc_seconds))]
    delivery.client.send_file.assert_awaited_once()
    delivery.client.get_messages.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_early", [False, True])
async def test_telethon_upload_retry_requires_a_slot_before_expiry(
    delivery, monkeypatch, expires_early
):
    now = 0
    gate = doc.runtime.TelegramRateLimitGate(time_func=lambda: now, jitter_func=lambda *_: 0)
    doc.runtime._floodgate()
    monkeypatch.setattr(doc.runtime, "_floodgate_gate", gate)
    assert gate.try_acquire("sample", "default", slots=999) == 0
    attempts = []

    async def save(request, **kwargs):
        attempts.append((request.file_part, now))
        if len(attempts) == 1:
            raise errors.ServerError(request, "temporary", 500)
        return True

    async def advance(delay):
        nonlocal now
        now += delay

    client = TelegramClient(MemorySession(), 12345, "dummy_hash", request_retries=1)
    client._sender.send = save
    client.send_file = delivery.client.send_file
    client.get_messages = delivery.client.get_messages
    monkeypatch.setattr(doc.runtime, "get_client", lambda account: client)
    monkeypatch.setattr(asyncio, "sleep", advance)
    if expires_early:
        grant = json.loads(delivery.grant.read_text())
        grant["expires"] = time.time() + 30
        delivery.grant.write_text(json.dumps(grant))
        with pytest.raises(doc._NotSent, match="expires"):
            await send(delivery)
        assert attempts == [(0, 0)]
        client.send_file.assert_not_awaited()
        return
    await send(delivery)
    assert attempts == [(0, 0), (0, 60)]
    client.send_file.assert_awaited_once()
    client.get_messages.assert_awaited_once()


@pytest.mark.asyncio
async def test_upload_retry_observes_short_flood_received_while_waiting_for_budget(
    delivery, monkeypatch
):
    set_document(delivery, bytes(doc.BLOCK + 1))
    epoch, now = time.time(), 0
    gate = doc.runtime.TelegramRateLimitGate(time_func=lambda: now, jitter_func=lambda *_: 0)
    doc.runtime._floodgate()
    monkeypatch.setattr(doc.runtime, "_floodgate_gate", gate)
    assert gate.try_acquire("sample", "default", slots=998) == 0
    now = 55
    monkeypatch.setattr(time, "time", lambda: epoch + now)
    both_started = asyncio.Event()
    retry_waiting = asyncio.Event()
    flood_received = asyncio.Event()
    resume = asyncio.Event()
    attempts = []

    async def save(request, **kwargs):
        attempts.append((request.file_part, now))
        if len(attempts) == 1:
            await both_started.wait()
            raise errors.ServerError(request, "temporary", 500)
        if len(attempts) == 2:
            both_started.set()
            await retry_waiting.wait()
            raise errors.FloodPremiumWaitError(request, capture=30)
        return True

    async def advance(delay):
        nonlocal now
        if delay == 3:
            # The other part receives a short wait at t=58, before the slot opens at t=60.
            now = 58
            retry_waiting.set()
            await flood_received.wait()
            now = 60
            resume.set()
        elif delay == 30:
            flood_received.set()
            await resume.wait()
            now = 88
        else:
            if delay == 28:
                assert gate.snapshot("sample")["categories"]["default"]["used"] == 2
            now += delay

    client = TelegramClient(MemorySession(), 12345, "dummy_hash", request_retries=1)
    client._sender.send = save
    client.send_file = delivery.client.send_file
    client.get_messages = delivery.client.get_messages
    monkeypatch.setattr(doc.runtime, "get_client", lambda account: client)
    monkeypatch.setattr(asyncio, "sleep", advance)
    await asyncio.wait_for(send(delivery), timeout=2)
    assert attempts == [(0, 55), (1, 55), (0, 88), (1, 88)]
    assert gate.snapshot("sample")["categories"]["default"]["used"] == 4
    client.send_file.assert_awaited_once()
    client.get_messages.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [True, False])
async def test_upload_only_increases_backoff_for_a_new_server_wait(delivery, monkeypatch, cached):
    gate, _ = doc.runtime._floodgate()
    doc.runtime._record_account_flood("upload_file", "sample", 90)
    assert gate.snapshot("sample")["flood_multiplier"] == 2
    client = TelegramClient(MemorySession(), 12345, "dummy_hash")
    if cached:
        key = functions.upload.SaveFilePartRequest.CONSTRUCTOR_ID
        client._flood_waited_requests[key] = time.time() + 90
    client._sender.send = AsyncMock(side_effect=errors.FloodWaitError(request=None, capture=90))
    client.send_file = delivery.client.send_file
    monkeypatch.setattr(doc.runtime, "get_client", lambda account: client)
    monkeypatch.setattr(doc.runtime.mcp, "get_context", lambda: delivery.ctx)

    result = await doc.runtime.mcp.call_tool(
        "send_local_document", {"chat_id": 101, "account": "sample", "sha256": delivery.sha}
    )
    assert result.isError and result.meta["telegram_mcp/delivery"] == "not_sent"
    assert "waiting 300 seconds" in result.content[0].text
    assert client._sender.send.await_count == int(not cached)
    assert gate.snapshot("sample")["flood_multiplier"] == (2 if cached else 4)
    client.send_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("waits", [(90, 1800), (1800, 90)])
async def test_parallel_upload_keeps_the_longest_server_wait(
    delivery, monkeypatch, enabled, waits
):
    set_document(delivery, bytes(doc.BLOCK + 1))
    monkeypatch.setenv("TELEGRAM_FLOODGATE", "1" if enabled else "0")
    epoch, now = time.time(), 0
    gate, breaker = doc.runtime._floodgate()
    monkeypatch.setattr(breaker, "_time", lambda: now)
    monkeypatch.setattr(time, "time", lambda: epoch + now)
    client = TelegramClient(MemorySession(), 12345, "dummy_hash")
    client.send_file = delivery.client.send_file
    monkeypatch.setattr(doc.runtime, "get_client", lambda account: client)
    monkeypatch.setattr(doc.runtime.mcp, "get_context", lambda: delivery.ctx)
    loop = asyncio.get_running_loop()
    pending = []

    def save(request, **kwargs):
        future = loop.create_future()
        pending.append((request, future))
        if len(pending) == 2:
            # Both replies reach the sender before either upload task resumes.
            for (rpc, reply), seconds in zip(pending, waits):
                loop.call_soon(reply.set_exception, errors.FloodWaitError(rpc, capture=seconds))
        return future

    client._sender.send = save
    result = await asyncio.wait_for(
        doc.runtime.mcp.call_tool(
            "send_local_document", {"chat_id": 101, "account": "sample", "sha256": delivery.sha}
        ),
        timeout=2,
    )
    assert result.isError and result.meta["telegram_mcp/delivery"] == "not_sent"
    assert "1800 seconds" in result.content[0].text
    assert [rpc.file_part for rpc, _ in pending] == [0, 1]
    client.send_file.assert_not_awaited()
    assert gate.snapshot("sample")["flood_multiplier"] == (4 if enabled else 1)
    now = 301
    cooldown = breaker.cooldown_remaining("send_local_document", "sample")
    assert cooldown == (1499 if enabled else None)
    with pytest.raises(errors.FloodWaitError) as wait:
        await asyncio.wait_for(client(pending[0][0]), timeout=2)
    assert wait.value.seconds == 1499
    assert len(pending) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("short_grant", [False, True])
@pytest.mark.parametrize("flood", [errors.FloodWaitError, errors.FloodPremiumWaitError])
async def test_part_flood_stops_retries_and_takes_priority_over_local_expiry(
    delivery, monkeypatch, short_grant, flood
):
    set_document(delivery, bytes(doc.BLOCK + 1))
    if short_grant:
        grant = json.loads(delivery.grant.read_text())
        grant["expires"] = time.time() + 30
        delivery.grant.write_text(json.dumps(grant))
    now = 0
    gate = doc.runtime.TelegramRateLimitGate(
        time_func=lambda: now, jitter_func=lambda *_: 0, flood_backoff=True
    )
    _, breaker = doc.runtime._floodgate()
    monkeypatch.setattr(doc.runtime, "_floodgate_gate", gate)
    monkeypatch.setattr(breaker, "_time", lambda: now)
    assert gate.try_acquire("sample", "default", slots=998) == 0
    started = asyncio.Event()
    retrying = asyncio.Event()
    attempts = []
    yield_control = asyncio.sleep

    async def save(request, **kwargs):
        attempts.append(request.file_part)
        if request.file_part == 1:
            started.set()
            await retrying.wait()
            raise flood(request=request, capture=90)
        if len(attempts) == 1:
            await started.wait()
            raise errors.ServerError(request, "temporary", 500)
        return True

    async def advance(delay):
        nonlocal now
        if delay == 2:
            # Telethon retries the server error. A short grant cannot cover the next slot.
            retrying.set()
        else:
            assert delay == 58
            await yield_control(0)
        now += delay

    client = TelegramClient(MemorySession(), 12345, "dummy_hash", request_retries=1)
    client._sender.send = save
    client.send_file = delivery.client.send_file
    monkeypatch.setattr(doc.runtime, "get_client", lambda account: client)
    monkeypatch.setattr(doc.runtime.mcp, "get_context", lambda: delivery.ctx)
    monkeypatch.setattr(asyncio, "sleep", advance)
    result = await asyncio.wait_for(
        doc.runtime.mcp.call_tool(
            "send_local_document", {"chat_id": 101, "account": "sample", "sha256": delivery.sha}
        ),
        timeout=2,
    )
    assert attempts == [0, 1]
    assert result.isError and result.meta["telegram_mcp/delivery"] == "not_sent"
    assert "waiting 300 seconds" in result.content[0].text
    assert breaker.cooldown_remaining("send_local_document", "sample") == 300
    assert gate.snapshot("sample")["flood_multiplier"] == 2
    client.send_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_cancel_or_grant_expiry_during_budget_wait_prevents_send(
    delivery, monkeypatch, cancel
):
    d = delivery
    gate, _ = doc.runtime._floodgate()
    assert gate.try_acquire("sample", "default", slots=1000) == 0

    async def interrupt(delay):
        if cancel:
            raise asyncio.CancelledError
        monkeypatch.setattr(doc, "time", Obj(time=lambda: time.time() + 601))
        gate.reset()

    monkeypatch.setattr(asyncio, "sleep", interrupt)
    with pytest.raises(asyncio.CancelledError if cancel else doc._NotSent):
        await send(d)
    assert not d.grant.exists()
    d.client.assert_not_awaited()
    d.client.send_file.assert_not_awaited()
