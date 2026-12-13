import asyncio
import json
import time
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request
from telethon import errors, functions, types
from telethon.client.downloads import _DirectDownloadIter

from telegram_mcp import runtime
from telegram_mcp.tools import media_stream as media, messages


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
async def test_transfer_keeps_original_failure_when_other_dc_never_connects(cancelled):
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
    client.iter_download = lambda *a, **kw: stream
    body = media._body(client, Obj(document=Obj(size=4)), 0, "sample")
    with pytest.raises(asyncio.CancelledError if cancelled else OSError):
        await anext(body)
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


@pytest.mark.asyncio
async def test_streams_a_whole_large_file_without_buffering_it(attachment):
    msg, _ = attachment
    msg.document.size = 500 * 1024**2 + 17
    block = bytes(media.BLOCK)

    class LargeDownload(Download):
        async def __aiter__(self):
            for _ in range(1000):
                yield block
            yield b"x" * 17

    stream = LargeDownload()
    media.get_client("sample").iter_download = lambda *args, **kwargs: stream
    token = (await prepare(0))["token"]
    response = await media.local_media_stream(request(token))
    count = 0
    async for part in response.body_iterator:
        assert len(part) <= media.BLOCK
        count += len(part)
    assert count == int(response.headers["content-length"]) == msg.document.size
    assert stream.closed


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
