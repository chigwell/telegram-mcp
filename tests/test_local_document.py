import hashlib
import json
import time
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request
from telethon import errors, functions, types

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
async def test_big_parts_have_exact_offsets_and_count(delivery):
    import io

    d = delivery
    data = b"x" * (10 * 1024**2) + b"tail"
    sha = hashlib.sha256(data).hexdigest()
    uploaded = await doc._upload(d.client, io.BytesIO(data), d.file.name, len(data), sha, d.ctx)
    assert isinstance(uploaded, types.InputFileBig)
    chunks = [c.args[0] for c in d.client.await_args_list]
    assert [r.file_part for r in chunks] == list(range(21))
    assert {r.file_total_parts for r in chunks} == {21}
    assert {r.file_id for r in chunks} == {uploaded.id}
    assert b"".join(r.bytes for r in chunks) == data
