import asyncio
import json
import time
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request
from telethon import TelegramClient, errors, functions, types
from telethon.client.downloads import _DirectDownloadIter
from telethon.sessions import MemorySession

from telegram_mcp import runtime
from telegram_mcp.tools import media as attachments, media_stream as media, messages


def request(token="", host="127.0.0.1", origin=None):
    headers = [(b"host", b"127.0.0.1:8779"), (b"authorization", b"Bearer " + token.encode())]
    if origin:
        headers.append((b"origin", origin))
    return Request(
        dict(type="http", scheme="http", client=(host, 80), path="/media/stream", headers=headers)
    )


@pytest.fixture
def batch(tmp_path, monkeypatch):
    media._tickets.clear()
    grant = tmp_path / "active.json"
    grant.write_text(
        json.dumps(
            dict(account="sample", chat_id=101, message_ids=[7, 8], expires=time.time() + 120)
        )
    )
    grant.chmod(0o600)
    monkeypatch.setenv("TELEGRAM_LOCAL_STREAM_GRANT", str(grant))
    return grant


def test_grant_is_private_and_scoped(batch):
    assert media._permitted("sample", 101, 7)
    assert not media._permitted("other", 101, 7)
    assert not media._permitted("sample", 102, 7)
    assert not media._permitted("sample", 101, 9)
    batch.chmod(0o644)
    assert not media._permitted("sample", 101, 7)
    batch.chmod(0o600)
    batch.write_text(json.dumps({**json.loads(batch.read_text()), "expires": 0}))
    assert not media._permitted("sample", 101, 7)
    batch.unlink()
    assert not media._permitted("sample", 101, 7)


def test_shared_directory_cannot_authorize_downloads(batch, monkeypatch):
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [batch.parent])
    assert not media._permitted("sample", 101, 7)


@pytest.mark.asyncio
async def test_client_roots_cannot_expose_or_overwrite_a_transfer_grant(batch, monkeypatch):
    async def client_roots(ctx, tool):
        return [batch.parent], None

    monkeypatch.setattr(runtime, "_ensure_allowed_roots", client_roots)
    kwargs = dict(raw_path=str(batch), ctx=None, tool_name="download_media")
    read, _ = await runtime._resolve_readable_file_path(**kwargs)
    write, _ = await runtime._resolve_writable_file_path(default_filename="f.json", **kwargs)
    assert read is None and write is None
    expected = batch.parent / "other.json"
    kwargs["raw_path"] = str(expected)
    other, err = await runtime._resolve_writable_file_path(default_filename="f.json", **kwargs)
    assert not err and other == expected.resolve()


class Download:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True

    async def __aiter__(self):
        yield b"tail"


@pytest.fixture
def attachment(monkeypatch, batch):
    msg = Obj(
        id=7,
        out=False,
        sender_id=101,
        chat_id=101,
        noforwards=False,
        media=Obj(ttl_seconds=None),
        voice=None,
        document=Obj(id=987, size=media.BLOCK + 4, mime_type="video/mp4"),
        file=Obj(name="video.mov"),
    )
    download = Download()

    user = types.User(id=101)
    profile = types.UserFull(
        id=user.id,
        settings=types.PeerSettings(),
        notify_settings=types.PeerNotifySettings(),
        common_chats_count=0,
    )

    def iterator(message, *, offset, request_size):
        assert message is msg and offset == request_size == media.BLOCK
        return download

    client = AsyncMock(return_value=types.users.UserFull(profile, [], [user]))
    client.get_messages.return_value = msg
    client.iter_download = iterator
    monkeypatch.setattr(media, "resolve_entity", AsyncMock(return_value=user))
    monkeypatch.setattr(media, "get_client", lambda account: client)
    monkeypatch.setattr(media, "is_chat_blocked", lambda *args: False)
    return msg, download


async def prepare_result(offset=media.BLOCK, message_id=7):
    ctx = Obj(request_context=Obj(request=request()))
    return await media.prepare_media_stream(
        chat_id=101, message_id=message_id, account="sample", ctx=ctx, offset=offset
    )


async def prepare(offset=media.BLOCK):
    return json.loads(await prepare_result(offset))


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_transfer_keeps_original_failure_when_other_dc_never_connects(cancelled, attachment):
    failure = (
        asyncio.CancelledError() if cancelled else errors.FloodWaitError(request=None, capture=20)
    )
    client = Obj(session=Obj(dc_id=1), _borrow_exported_sender=AsyncMock(side_effect=failure))
    stream = _DirectDownloadIter(
        client,
        1,
        file=types.InputDocumentFileLocation(
            id=1, access_hash=2, file_reference=b"", thumb_size=""
        ),
        dc_id=2,
        offset=0,
        stride=media.BLOCK,
        chunk_size=media.BLOCK,
        request_size=media.BLOCK,
        file_size=4,
        msg_data=None,
    )
    media.get_client("sample").iter_download = lambda *a, **kw: stream
    response = await media.local_media_stream(request((await prepare())["token"]))
    with pytest.raises(asyncio.CancelledError if cancelled else OSError):
        await anext(response.body_iterator)
    client._borrow_exported_sender.assert_awaited_once_with(2)
    assert bool(media._stream_wait("sample")) is not cancelled


@pytest.mark.asyncio
async def test_failed_attachment_lookup_omits_private_transport_details(attachment):
    client = media.get_client("sample")
    client.get_messages = AsyncMock(side_effect=ConnectionError("private transport details"))
    with pytest.raises(media.ToolError) as failure:
        await prepare_result()
    assert "private transport details" not in str(failure.value)
    assert not media._tickets


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["profile", "message"])
async def test_flood_wait_during_lookup_blocks_an_immediate_retry(attachment, lookup):
    client = media.get_client("sample")
    rpc = client if lookup == "profile" else client.get_messages
    rpc.side_effect = errors.FloodWaitError(request=None, capture=90)
    with pytest.raises(media.ToolError, match="300 seconds"):
        await prepare_result()
    with pytest.raises(media.ToolError, match="FloodGate"):
        await prepare_result()
    rpc.assert_awaited_once()
    assert not media._tickets


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,delay", [("1", 300), ("0", 90)])
async def test_history_preflight_reports_only_the_enforced_wait(monkeypatch, enabled, delay):
    monkeypatch.setenv("TELEGRAM_FLOODGATE", enabled)
    history = AsyncMock(side_effect=errors.FloodWaitError(request=None, capture=90))
    monkeypatch.setattr(messages, "get_client", lambda account: Obj(get_messages=history))
    monkeypatch.setattr(messages, "resolve_entity", AsyncMock(return_value=types.User(id=101)))
    result = await messages.list_messages(chat_id=101, account="sample", limit=16)
    assert f"waiting {delay} seconds" in result
    history.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("telegram_wait,delay", [(30, 30), (90, 300), (407, 407)])
async def test_reported_wait_matches_first_allowed_resume(
    attachment, monkeypatch, telegram_wait, delay
):
    now = 0
    _, breaker = runtime._floodgate()
    monkeypatch.setattr(breaker, "_time", lambda: now)
    rpc = media.get_client("sample").get_messages
    rpc.side_effect = [errors.FloodWaitError(request=None, capture=telegram_wait), attachment[0]]
    with pytest.raises(media.ToolError, match=f"waiting {delay} seconds"):
        await prepare_result()
    now = delay - 1.25
    with pytest.raises(media.ToolError, match="waiting 2 seconds"):
        await prepare_result()
    rpc.assert_awaited_once()
    now = delay
    assert (await prepare())["token"]
    assert rpc.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [errors.FloodWaitError, errors.FloodPremiumWaitError])
async def test_interrupted_stream_closes_and_defers_resume_for_the_right_account(attachment, wait):
    class Interrupted(Download):
        async def __aiter__(self):
            yield b"part"
            raise wait(request=None, capture=90)

    stream = Interrupted()
    client = media.get_client("sample")
    client.iter_download = lambda *args, **kwargs: stream
    response = await media.local_media_stream(request((await prepare(0))["token"]))
    assert await anext(response.body_iterator) == b"part"
    with pytest.raises(IOError):
        await anext(response.body_iterator)
    assert stream.closed
    with pytest.raises(media.ToolError, match="FloodGate"):
        await prepare_result(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [errors.FloodWaitError, errors.FloodPremiumWaitError])
async def test_short_transfer_wait_defers_resume_until_the_deadline(attachment, monkeypatch, wait):
    now = 0
    _, breaker = runtime._floodgate()
    monkeypatch.setattr(breaker, "_time", lambda: now)
    monkeypatch.setenv("TELEGRAM_FLOOD_SLEEP_THRESHOLD", "15")

    class Interrupted(Download):
        async def __aiter__(self):
            yield b"part"
            raise wait(request=None, capture=30)

    client = media.get_client("sample")
    client.iter_download = lambda *args, **kwargs: Interrupted()
    response = await media.local_media_stream(request((await prepare(0))["token"]))
    assert await anext(response.body_iterator) == b"part"
    with pytest.raises(IOError):
        await anext(response.body_iterator)
    assert media._stream_wait("other") is None
    for now in (1, 3, 29):
        with pytest.raises(media.ToolError, match="FloodGate"):
            await prepare_result(0)
    client.get_messages.assert_awaited_once()
    now = 30
    assert (await prepare(0))["token"]


@pytest.mark.asyncio
async def test_parallel_album_lookup_cannot_clear_a_download_wait(attachment, monkeypatch):
    now = 0
    runtime._floodgate()
    breaker = runtime.FloodCircuitBreaker(time_func=lambda: now, cooldown_seconds=1)
    monkeypatch.setattr(runtime, "_floodgate_breaker", breaker)
    client = media.get_client("sample")
    token = (await prepare(0))["token"]
    started = asyncio.Event()
    release = asyncio.Event()

    async def lookup(entity, ids):
        started.set()
        await release.wait()
        return Obj(**(vars(attachment[0]) | {"id": ids}))

    client.get_messages.side_effect = lookup
    pending = asyncio.create_task(prepare_result(0, message_id=8))
    await asyncio.wait_for(started.wait(), timeout=2)
    runtime._record_account_flood("prepare_media_stream", "sample", 90)
    release.set()
    with pytest.raises(media.ToolError, match="FloodGate"):
        await pending
    with pytest.raises(media.ToolError, match="FloodGate"):
        await prepare_result()
    assert client.get_messages.await_count == 2
    response = await media.local_media_stream(request(token))
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "90"
    assert not media._tickets
    now += 91
    assert (await prepare())["token"]


@pytest.mark.asyncio
async def test_resumes_locally_once_and_closes(attachment):
    _, download = attachment
    token = (await prepare())["token"]
    client = media.get_client("sample")
    lookup = client.await_args.args[0]
    assert isinstance(lookup, functions.users.GetFullUserRequest)
    assert lookup.id.id == 101
    client.get_messages.assert_awaited_once_with(lookup.id, ids=7)
    for bad in (request(token, host="192.0.2.1"), request(token, origin=b"http://localhost")):
        assert (await media.local_media_stream(bad)).status_code == 403
    response = await media.local_media_stream(request(token))
    assert response.headers["content-length"] == "4"
    assert [part async for part in response.body_iterator] == [b"tail"]
    assert download.closed
    assert (await media.local_media_stream(request(token))).status_code == 403


@pytest.mark.asyncio
async def test_revocation_and_alignment(attachment, batch):
    with pytest.raises(media.ToolError):
        await prepare(1)
    token = (await prepare())["token"]
    batch.unlink()
    assert (await media.local_media_stream(request(token))).status_code == 403


@pytest.mark.asyncio
async def test_rejects_protected_outgoing_unrelated_and_blocked_messages(attachment, monkeypatch):
    msg, _ = attachment
    for attr, value in [
        ("out", True),
        ("noforwards", True),
        ("media", Obj(ttl_seconds=10)),
        ("sender_id", 202),
    ]:
        with monkeypatch.context() as patch:
            patch.setattr(msg, attr, value)
            with pytest.raises(media.ToolError):
                await prepare()
    monkeypatch.setattr(media, "is_chat_blocked", lambda *args: True)
    with pytest.raises(media.ToolError):
        await prepare()


@pytest.mark.asyncio
async def test_large_video_and_short_response(attachment):
    msg, download = attachment
    msg.document.size = 500 * 1024**2
    token = (await prepare())["token"]
    response = await media.local_media_stream(request(token))
    with pytest.raises(IOError):
        async for _ in response.body_iterator:
            pass
    assert download.closed


@pytest.fixture
def download_transport(attachment):
    client = TelegramClient(MemorySession(), 12345, "dummy_hash", request_retries=1)

    def download(message, **kwargs):
        location = types.InputDocumentFileLocation(
            id=message.document.id, access_hash=2, file_reference=b"", thumb_size=""
        )
        return client.iter_download(location, file_size=message.document.size, **kwargs)

    media.get_client("sample").iter_download = download
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["expire", "revoke", "flood"])
async def test_first_get_file_rechecks_permission_after_connecting_to_another_dc(
    batch, download_transport, monkeypatch, interrupt
):
    gate, _ = runtime._floodgate()
    client = download_transport
    proxy = media.get_client("sample")
    download = proxy.iter_download
    proxy.iter_download = lambda *args, **kwargs: download(*args, dc_id=2, **kwargs)
    exported = Obj(send=AsyncMock(return_value=Obj(bytes=b"tail")))

    async def connect(dc_id):
        if interrupt == "expire":
            expires = json.loads(batch.read_text())["expires"]
            monkeypatch.setattr(media, "time", Obj(time=lambda: expires))
        elif interrupt == "revoke":
            batch.unlink()
        else:
            runtime._record_account_flood("prepare_media_stream", "sample", 90)
        return exported

    client._borrow_exported_sender = AsyncMock(side_effect=connect)
    client._return_exported_sender = AsyncMock()
    response = await media.local_media_stream(request((await prepare())["token"]))
    with pytest.raises(IOError, match="no longer permitted"):
        await anext(response.body_iterator)
    exported.send.assert_not_called()
    client._return_exported_sender.assert_awaited_once_with(exported)
    assert gate.snapshot("sample")["categories"]["default"]["used"] == 1


@pytest.mark.asyncio
async def test_premature_eof_never_waits_for_or_consumes_another_slot(
    download_transport, monkeypatch
):
    now = 0
    gate = runtime.TelegramRateLimitGate(time_func=lambda: now, jitter_func=lambda *_: 0)
    runtime._floodgate()
    monkeypatch.setattr(runtime, "_floodgate_gate", gate)
    assert gate.try_acquire("sample", "default", slots=998) == 0

    async def advance(delay):
        nonlocal now
        now += delay

    monkeypatch.setattr(asyncio, "sleep", advance)
    download_transport._sender.send = AsyncMock(return_value=Obj(bytes=b"tail"))
    response = await media.local_media_stream(request((await prepare(0))["token"]))
    assert await anext(response.body_iterator) == b"tail"
    with pytest.raises(IOError, match="Incomplete"):
        await anext(response.body_iterator)
    download_transport._sender.send.assert_awaited_once()
    assert now == 0
    assert gate.snapshot("sample")["categories"]["default"]["used"] == 1000


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [0, media.BLOCK])
async def test_large_stream_reserves_before_each_get_file_and_waits_at_the_limit(
    attachment, download_transport, monkeypatch, offset
):
    msg, _ = attachment
    msg.document.size = offset + 500 * 1024**2 + 17
    block = bytes(media.BLOCK)
    now = 0
    gate = runtime.TelegramRateLimitGate(time_func=lambda: now, jitter_func=lambda *_: 0)
    runtime._floodgate()
    monkeypatch.setattr(runtime, "_floodgate_gate", gate)
    offsets = []

    async def get_file(rpc, **kwargs):
        assert isinstance(rpc, functions.upload.GetFileRequest)
        used = gate.snapshot("sample")["categories"]["default"]["used"]
        # Preparing the ticket used the first slot in the initial window.
        assert used == (len(offsets) + 1) % 1000 + 1
        offsets.append(rpc.offset)
        return Obj(bytes=block if len(offsets) <= 1000 else b"x" * 17)

    async def advance(delay):
        nonlocal now
        assert len(offsets) == 999 and delay == 60
        now += delay

    monkeypatch.setattr(asyncio, "sleep", advance)
    download_transport._sender.send = get_file
    response = await media.local_media_stream(request((await prepare(offset))["token"]))
    count = 0
    async for part in response.body_iterator:
        assert len(part) <= media.BLOCK
        count += len(part)
    assert count == int(response.headers["content-length"]) == msg.document.size - offset
    assert offsets == list(range(offset, msg.document.size, media.BLOCK))
    assert now == 60


@pytest.mark.asyncio
async def test_download_retries_charge_each_sender_without_changing_the_client(
    download_transport, monkeypatch
):
    now = 0
    gate = runtime.TelegramRateLimitGate(time_func=lambda: now, jitter_func=lambda *_: 0)
    runtime._floodgate()
    monkeypatch.setattr(runtime, "_floodgate_gate", gate)
    assert gate.try_acquire("sample", "default", slots=998) == 0
    attempts = []

    async def get_file(request, **kwargs):
        attempts.append((request.offset, now))
        if len(attempts) == 1:
            raise errors.FileMigrateError(request=request, capture=2)
        if len(attempts) == 2:
            raise errors.ServerError(request, "temporary", 500)
        return Obj(bytes=b"tail")

    async def advance(delay):
        nonlocal now
        now += delay

    client = download_transport
    client._sender.send = get_file
    exported = Obj(send=get_file)
    client._borrow_exported_sender = AsyncMock(return_value=exported)
    client._return_exported_sender = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", advance)
    response = await media.local_media_stream(request((await prepare())["token"]))
    assert [part async for part in response.body_iterator] == [b"tail"]
    assert attempts == [(media.BLOCK, 0), (media.BLOCK, 60), (media.BLOCK, 62)]
    assert gate.snapshot("sample")["categories"]["default"]["used"] == 2
    assert client._sender.send is get_file and exported.send is get_file
    client._return_exported_sender.assert_awaited_once_with(exported)


@pytest.mark.asyncio
async def test_download_observes_short_flood_received_while_waiting_for_budget(
    attachment, download_transport, monkeypatch
):
    epoch, now = time.time(), 0
    gate = runtime.TelegramRateLimitGate(time_func=lambda: now, jitter_func=lambda *_: 0)
    runtime._floodgate()
    monkeypatch.setattr(runtime, "_floodgate_gate", gate)
    assert gate.try_acquire("sample", "default", slots=997) == 0
    a = await media.local_media_stream(request((await prepare())["token"]))
    msg, _ = attachment
    media.get_client("sample").get_messages.return_value = Obj(**(vars(msg) | {"id": 8}))
    second = json.loads(await prepare_result(message_id=8))
    b = await media.local_media_stream(request(second["token"]))
    now = 55
    monkeypatch.setattr(time, "time", lambda: epoch + now)
    waiting = asyncio.Event()
    flood_received = asyncio.Event()
    resume = asyncio.Event()
    attempts = []

    async def get_file(rpc, **kwargs):
        attempts.append(now)
        if len(attempts) == 1:
            await waiting.wait()
            raise errors.FloodWaitError(rpc, capture=30)
        return Obj(bytes=b"tail")

    async def advance(delay):
        nonlocal now
        if delay == 5:
            # Telethon caches a 30-second wait while the second stream is already queued.
            now = 56
            waiting.set()
            await flood_received.wait()
            now = 60
            resume.set()
        elif delay == 30:
            flood_received.set()
            await resume.wait()
            now = 86
        else:
            assert gate.snapshot("sample")["categories"]["default"]["used"] == 1
            now += delay

    download_transport._sender.send = get_file
    monkeypatch.setattr(asyncio, "sleep", advance)

    async def read(response):
        return [part async for part in response.body_iterator]

    chunks = await asyncio.wait_for(asyncio.gather(read(a), read(b)), timeout=2)
    assert chunks == [[b"tail"], [b"tail"]]
    assert attempts == [55, 86, 86]
    assert gate.snapshot("sample")["categories"]["default"]["used"] == 3


@pytest.mark.asyncio
async def test_inspection_and_queued_stream_count_one_server_flood(
    download_transport, monkeypatch
):
    epoch, now = time.time(), 0
    gate = runtime.TelegramRateLimitGate(
        time_func=lambda: now, jitter_func=lambda *_: 0, flood_backoff=True
    )
    _, breaker = runtime._floodgate()
    monkeypatch.setattr(runtime, "_floodgate_gate", gate)
    monkeypatch.setattr(breaker, "_time", lambda: now)
    monkeypatch.setattr(time, "time", lambda: epoch + now)
    assert gate.try_acquire("sample", "default", slots=998) == 0
    response = await media.local_media_stream(request((await prepare())["token"]))

    client = download_transport
    document = types.Document(
        id=11,
        access_hash=1,
        file_reference=b"",
        date=None,
        mime_type="text/plain",
        size=4,
        dc_id=0,
        attributes=[types.DocumentAttributeFilename("example.txt")],
    )
    msg = types.Message(
        id=11,
        peer_id=types.PeerUser(101),
        message="",
        media=types.MessageMediaDocument(document=document),
    )
    client.get_messages = AsyncMock(return_value=msg)
    monkeypatch.setattr(attachments, "get_client", lambda account: client)
    monkeypatch.setattr(attachments, "resolve_entity", AsyncMock(return_value=types.User(id=101)))
    started = asyncio.Event()
    reply = asyncio.Event()

    async def get_file(rpc, **kwargs):
        started.set()
        await reply.wait()
        raise errors.FloodWaitError(rpc, capture=90)

    client._sender.send = AsyncMock(side_effect=get_file)
    now = 55
    inspection = asyncio.create_task(
        attachments.inspect_document(chat_id=101, message_id=11, account="sample")
    )

    async def advance(delay):
        nonlocal now
        assert delay == 5
        now = 56.25
        reply.set()
        assert "Rate limit" in await inspection
        assert gate.snapshot("sample")["flood_multiplier"] == 2
        now = 60

    monkeypatch.setattr(asyncio, "sleep", advance)
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        with pytest.raises(IOError, match="Telegram paused"):
            await anext(response.body_iterator)
    finally:
        reply.set()
        await inspection
    client._sender.send.assert_awaited_once()
    assert media._stream_wait("sample") == 300
    assert gate.snapshot("sample")["flood_multiplier"] == 2
    assert client._flood_waited_requests[functions.upload.GetFileRequest.CONSTRUCTOR_ID] == (
        epoch + 146.25
    )
    now = 400
    assert gate.try_acquire("sample", "default", slots=1000) == 0
    assert gate.try_acquire("sample", "default") == 120


@pytest.mark.asyncio
@pytest.mark.parametrize("threshold, seconds", [(0, 30), (60, 90)])
async def test_queued_download_surfaces_a_cached_wait_above_the_sleep_threshold(
    download_transport, monkeypatch, threshold, seconds
):
    gate, _ = runtime._floodgate()
    assert gate.try_acquire("sample", "default", slots=999) == 0
    response = await media.local_media_stream(request((await prepare())["token"]))
    download_transport.flood_sleep_threshold = threshold
    download_transport._sender.send = AsyncMock(return_value=Obj(bytes=b"tail"))

    async def on_wait(delay):
        # A separate media call can set a wait without tripping the local stream breaker.
        assert gate.snapshot("sample")["categories"]["default"]["used"] == 1000
        key = functions.upload.GetFileRequest.CONSTRUCTOR_ID
        download_transport._flood_waited_requests[key] = time.time() + seconds
        gate.reset()

    sleep = AsyncMock(side_effect=on_wait)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(IOError, match="Telegram paused"):
        await anext(response.body_iterator)
    sleep.assert_awaited_once()
    download_transport._sender.send.assert_not_called()
    assert media._stream_wait("sample") > 0
    assert gate.snapshot("sample")["categories"]["default"]["used"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [None, "cancel", "revoke", "flood"])
async def test_concurrent_downloads_share_the_last_slot_and_recheck_after_wait(
    attachment, batch, download_transport, monkeypatch, interrupt
):
    gate, _ = runtime._floodgate()
    assert gate.try_acquire("sample", "default", slots=997) == 0
    client = media.get_client("sample")
    msg, _ = attachment

    def lookup(entity, ids):
        document = Obj(**(vars(msg.document) | {"id": ids}))
        return Obj(**(vars(msg) | {"id": ids, "document": document}))

    client.get_messages.side_effect = lookup
    first = await prepare()
    second = json.loads(await prepare_result(message_id=8))
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def get_file(rpc, **kwargs):
        calls.append(rpc.location.id)
        started.set()
        if len(calls) == 1:
            await release.wait()
        return Obj(bytes=b"tail")

    download = client.iter_download
    client.iter_download = lambda *args, **kwargs: download(*args, dc_id=2, **kwargs)
    exported = Obj(send=get_file)
    download_transport._borrow_exported_sender = AsyncMock(return_value=exported)
    download_transport._return_exported_sender = AsyncMock()
    a = await media.local_media_stream(request(first["token"]))
    b = await media.local_media_stream(request(second["token"]))

    async def on_wait(delay):
        assert delay > 0
        assert calls == [7]
        assert gate.try_acquire("other", "default") == 0
        if interrupt == "cancel":
            raise asyncio.CancelledError
        if interrupt == "revoke":
            batch.unlink()
        elif interrupt == "flood":
            runtime._record_account_flood("prepare_media_stream", "sample", 30)
        gate.reset()

    sleep = AsyncMock(side_effect=on_wait)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    pending = asyncio.create_task(anext(a.body_iterator))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if interrupt:
            error = asyncio.CancelledError if interrupt == "cancel" else OSError
            with pytest.raises(error):
                await anext(b.body_iterator)
            assert calls == [7]
        else:
            assert await anext(b.body_iterator) == b"tail"
            assert calls == [7, 8]
            assert gate.snapshot("sample")["categories"]["default"]["used"] == 1
        sleep.assert_awaited_once()
    finally:
        release.set()
        try:
            # Revoking the grant or pausing the account also stops the first
            # stream, whose very first block was still in flight.
            if interrupt in ("revoke", "flood"):
                with pytest.raises(IOError, match="no longer permitted"):
                    await pending
            else:
                assert await pending == b"tail"
        finally:
            await a.body_iterator.aclose()
            await b.body_iterator.aclose()
    borrowed = download_transport._borrow_exported_sender.await_count
    assert download_transport._return_exported_sender.await_count == borrowed > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["noforwards_my_enabled", "noforwards_peer_enabled"])
async def test_private_chat_protection_rejects_unmarked_media_before_lookup(attachment, flag):
    client = media.get_client("sample")
    setattr(client.return_value.full_user, flag, True)
    with pytest.raises(media.ToolError, match="Chat unavailable"):
        await prepare(0)
    client.get_messages.assert_not_awaited()
    assert not media._tickets


@pytest.mark.asyncio
async def test_resume_rechecks_private_chat_protection(attachment):
    client = media.get_client("sample")
    token = (await prepare(0))["token"]
    await media.local_media_stream(request(token))
    client.return_value.full_user.noforwards_peer_enabled = True
    with pytest.raises(media.ToolError, match="Chat unavailable"):
        await prepare()
    client.get_messages.assert_awaited_once()
    assert not media._tickets


@pytest.mark.asyncio
async def test_wrong_profile_cannot_authorize_a_download(attachment):
    client = media.get_client("sample")
    client.return_value.full_user.id = 202
    with pytest.raises(media.ToolError, match="Chat unavailable"):
        await prepare(0)
    client.get_messages.assert_not_awaited()
    assert not media._tickets


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["noforwards_my_enabled", "noforwards_peer_enabled", "wrong_profile", "rpc"]
)
async def test_ticket_rechecks_private_protection_before_streaming(attachment, reason):
    token = (await prepare())["token"]
    client = media.get_client("sample")
    profile = client.return_value.full_user
    if reason == "rpc":
        client.side_effect = errors.RPCError(request=None, message="private detail", code=400)
    elif reason == "wrong_profile":
        profile.id = 202
    else:
        setattr(profile, reason, True)
    client.iter_download = AsyncMock()
    response = await media.local_media_stream(request(token))
    assert response.status_code == 403 and not response.body
    assert not media._tickets
    client.iter_download.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_stream_rechecks_private_protection_before_first_read(
    attachment, monkeypatch, queued
):
    slots = asyncio.Semaphore(0 if queued else 1)
    monkeypatch.setattr(media, "_slots", slots)
    client = media.get_client("sample")
    response = await media.local_media_stream(request((await prepare())["token"]))
    if queued:
        pending = asyncio.create_task(anext(response.body_iterator))
        await asyncio.sleep(0)
        slots.release()
    else:
        pending = anext(response.body_iterator)
    client.return_value.full_user.noforwards_my_enabled = True
    with pytest.raises(IOError, match="no longer permitted"):
        await asyncio.wait_for(pending, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,delay", [("1", 300), ("0", 90)])
async def test_ticket_profile_flood_reports_enforced_wait(attachment, monkeypatch, enabled, delay):
    monkeypatch.setenv("TELEGRAM_FLOODGATE", enabled)
    token = (await prepare())["token"]
    client = media.get_client("sample")
    client.side_effect = errors.FloodWaitError(request=None, capture=90)
    response = await media.local_media_stream(request(token))
    assert response.status_code == 429
    assert response.headers["Retry-After"] == str(delay)
    assert not media._tickets


@pytest.mark.asyncio
async def test_ticket_observes_flood_during_profile_refresh(attachment, monkeypatch):
    _, breaker = runtime._floodgate()
    monkeypatch.setattr(breaker, "_time", lambda: 0)
    client = media.get_client("sample")
    token = (await prepare())["token"]

    async def lookup(request):
        runtime._record_account_flood("prepare_media_stream", "sample", 90)
        return client.return_value

    client.side_effect = lookup
    response = await media.local_media_stream(request(token))
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "300"
    assert not media._tickets


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["dc", "budget", "inflight", "profile_error", "profile_flood"])
async def test_private_stream_rechecks_first_dispatch_and_delivery(
    download_transport, monkeypatch, phase
):
    client = media.get_client("sample")
    profile = client.return_value.full_user
    download = client.iter_download
    client.iter_download = lambda *args, **kwargs: download(*args, dc_id=2, **kwargs)

    async def send(rpc, **kwargs):
        if phase == "inflight":
            profile.noforwards_my_enabled = True
        return Obj(bytes=b"tail")

    exported = Obj(send=AsyncMock(side_effect=send))

    async def connect(dc_id):
        if phase == "dc":
            profile.noforwards_peer_enabled = True
        elif phase == "profile_error":
            client.side_effect = errors.RPCError(request=None, message="private detail", code=400)
        elif phase == "profile_flood":
            client.side_effect = errors.FloodWaitError(request=None, capture=30)
        return exported

    download_transport._borrow_exported_sender = AsyncMock(side_effect=connect)
    download_transport._return_exported_sender = AsyncMock()
    response = await media.local_media_stream(request((await prepare())["token"]))
    if phase == "budget":
        gate, _ = runtime._floodgate()
        assert gate.try_acquire("sample", "default", slots=999) == 0

        async def wait(delay):
            assert delay > 0
            profile.noforwards_peer_enabled = True
            gate.reset()

        monkeypatch.setattr(asyncio, "sleep", wait)

    with pytest.raises(IOError, match="no longer permitted|Telegram paused"):
        await anext(response.body_iterator)
    assert exported.send.await_count == int(phase == "inflight")
    download_transport._return_exported_sender.assert_awaited_once_with(exported)
    if phase == "profile_flood":
        assert media._stream_wait("sample") > 0
        assert not download_transport._flood_waited_requests


@pytest.mark.asyncio
async def test_file_flood_arriving_during_first_profile_check(download_transport):
    client = media.get_client("sample")
    response = await media.local_media_stream(request((await prepare())["token"]))
    download_transport._sender.send = AsyncMock(return_value=Obj(bytes=b"tail"))
    checks = 0

    async def lookup(req):
        nonlocal checks
        checks += 1
        if checks == 2:
            key = functions.upload.GetFileRequest.CONSTRUCTOR_ID
            download_transport._flood_waited_requests[key] = time.time() + 90
        return client.return_value

    client.side_effect = lookup
    with pytest.raises(IOError, match="Telegram paused"):
        await anext(response.body_iterator)
    download_transport._sender.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_first_file_budget_is_reserved_after_profile_rpc(download_transport, monkeypatch):
    client = media.get_client("sample")
    response = await media.local_media_stream(request((await prepare())["token"]))
    now = 0
    gate = runtime.TelegramRateLimitGate(
        category_limits={"default": runtime.RateLimitSpec(max_calls=1, window_sec=60)},
        time_func=lambda: now,
        jitter_func=lambda *_: 0,
    )
    monkeypatch.setattr(runtime, "_floodgate_gate", gate)
    checks = 0

    async def lookup(req):
        nonlocal checks, now
        checks += 1
        if checks == 2:
            now = 61
            assert gate.try_acquire("sample", "default") == 0
        return client.return_value

    async def wait(delay):
        nonlocal now
        now += delay

    async def send(rpc, **kwargs):
        assert now == 121
        return Obj(bytes=b"tail")

    monkeypatch.setattr(asyncio, "sleep", wait)
    client.side_effect = lookup
    download_transport._sender.send = send
    assert [data async for data in response.body_iterator] == [b"tail"]
