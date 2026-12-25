import asyncio
import hashlib
import inspect
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon import errors, types
from telethon.client.downloads import _CdnRedirect

from telegram_mcp import media_transfer as transfer


def message_for(payload, *, document_id=123, reference=b"old"):
    document = types.Document(
        id=document_id,
        access_hash=456,
        file_reference=reference,
        date=datetime(2026, 9, 11, tzinfo=timezone.utc),
        mime_type="video/mp4",
        size=len(payload),
        dc_id=2,
        attributes=[],
    )
    return SimpleNamespace(id=7, document=document, media=types.MessageMediaDocument(document))


class Client:
    def __init__(self, payload):
        self.payload = payload
        self.message = message_for(payload)
        self.active = 0
        self.peak = 0
        self.iterators = []
        self.offsets = []
        self.failures = {}
        self.part_delays = {}
        self.block = False
        self.four_started = asyncio.Event()
        self.release = asyncio.Event()
        self.sequential_calls = 0
        self.refresh_calls = 0

    def iter_download(self, location, **kwargs):
        assert location.id == 123
        assert kwargs["dc_id"] == 2
        assert kwargs["request_size"] == transfer.PART_BYTES
        assert kwargs["stride"] == 4 * transfer.PART_BYTES
        assert "file_size" not in kwargs and "limit" not in kwargs
        client = self

        class Iterator:
            offset = kwargs["offset"]
            closed = False

            async def __anext__(self):
                client.offsets.append(self.offset)
                client.active += 1
                client.peak = max(client.peak, client.active)
                if client.active == 4:
                    client.four_started.set()
                try:
                    if client.block:
                        await client.release.wait()
                    else:
                        await asyncio.sleep(client.part_delays.get(self.offset, 0))
                    failures = client.failures.get(self.offset, [])
                    if failures:
                        raise failures.pop(0)
                    chunk = client.payload[self.offset : self.offset + transfer.PART_BYTES]
                    self.offset += kwargs["stride"]
                    return chunk
                finally:
                    client.active -= 1

            async def close(self):
                self.closed = True

        iterator = Iterator()
        self.iterators.append(iterator)
        return iterator

    async def get_messages(self, entity, ids):
        assert entity == "entity" and ids == 7
        self.refresh_calls += 1
        return self.message

    async def download_media(self, message, *, file, progress_callback):
        assert self.active == 0
        assert all(iterator.closed for iterator in self.iterators)
        self.sequential_calls += 1
        target = Path(f"{file}.mp4")
        assert not target.exists()
        target.write_bytes(self.payload)
        if progress_callback:
            progress_callback(len(self.payload), len(self.payload))
        return str(target)


@pytest.fixture
def payload():
    # A non-aligned tail and distinct stripes catch ordering/coverage errors.
    return bytes(range(251)) * (5 * transfer.PART_BYTES // 251 + 1)


async def download(client, target, *, message=None, callback=None, stats=None):
    return await transfer.download_media_file(
        client,
        message or client.message,
        entity="entity",
        file=str(target),
        progress_callback=callback,
        stats=stats,
    )


@pytest.mark.asyncio
async def test_parallel_transfer_preserves_bytes_tail_progress_and_four_part_limit(
    tmp_path, payload
):
    client = Client(payload)
    progress, stats = [], {}
    result = await download(
        client, tmp_path / "video", callback=lambda n, total: progress.append(n), stats=stats
    )
    assert hashlib.sha256(Path(result).read_bytes()).digest() == hashlib.sha256(payload).digest()
    assert sorted(client.offsets) == list(range(0, len(payload), transfer.PART_BYTES))
    assert progress == sorted(progress) and progress[-1] == len(payload)
    assert client.peak == 4 and client.active == 0
    assert all(iterator.closed for iterator in client.iterators)
    assert stats["method"] == "parallel" and stats["workers"] == 4
    assert client.sequential_calls == 0


@pytest.mark.asyncio
async def test_two_downloads_share_four_part_slots(tmp_path, payload):
    client = Client(payload)
    client.block = True
    first = asyncio.create_task(download(client, tmp_path / "one"))
    second = asyncio.create_task(download(client, tmp_path / "two"))
    await asyncio.wait_for(client.four_started.wait(), 1)
    await asyncio.sleep(0)
    assert client.active == 4
    client.release.set()
    paths = await asyncio.gather(first, second)
    assert client.peak == 4
    assert all(Path(path).read_bytes() == payload for path in paths)


@pytest.mark.asyncio
async def test_cancel_joins_all_writers_and_removes_partial_before_retry(tmp_path, payload):
    client = Client(payload)
    client.block = True
    task = asyncio.create_task(download(client, tmp_path / "video"))
    await asyncio.wait_for(client.four_started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.active == 0 and all(it.closed for it in client.iterators)
    assert list(tmp_path.iterdir()) == []
    assert client.sequential_calls == 0
    client.block = False
    result = await download(client, tmp_path / "video")
    assert Path(result).read_bytes() == payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [ConnectionError("reset"), asyncio.TimeoutError(), errors.TimedOutError(None, "timeout")],
)
async def test_transport_retry_starts_at_failed_offset_without_duplicate_progress(
    tmp_path, payload, error
):
    client = Client(payload)
    client.failures[transfer.PART_BYTES] = [error]
    stats, progress = {}, []
    result = await download(
        client, tmp_path / "video", stats=stats, callback=lambda n, total: progress.append(n)
    )
    assert Path(result).read_bytes() == payload
    assert client.offsets.count(transfer.PART_BYTES) == 2
    assert progress[-1] == len(payload) and len(progress) == 6
    assert stats["part_retries"] == 1 and client.sequential_calls == 0


@pytest.mark.asyncio
async def test_exhausted_retry_cancels_siblings_and_leaves_no_file(tmp_path, payload):
    client = Client(payload)
    client.failures[0] = [ConnectionError("reset"), ConnectionError("reset")]
    with pytest.raises(ConnectionError):
        await download(client, tmp_path / "video")
    assert client.offsets.count(0) == 2
    assert client.active == 0 and all(it.closed for it in client.iterators)
    assert list(tmp_path.iterdir()) == [] and client.sequential_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        errors.FileReferenceExpiredError(None),
        errors.FilerefUpgradeNeededError(None),
        _CdnRedirect(None),
    ],
)
async def test_reference_or_cdn_fallback_refreshes_and_joins_parallel_writers(
    tmp_path, payload, error
):
    client = Client(payload)
    original = client.message
    client.message = message_for(payload, reference=b"fresh")
    client.failures[0] = [error]
    stats = {}
    result = await download(client, tmp_path / "video", message=original, stats=stats)
    assert Path(result).read_bytes() == payload
    assert client.refresh_calls == 1 and client.sequential_calls == 1
    assert stats["method"] == "sequential_fallback"


@pytest.mark.asyncio
async def test_changed_attachment_cannot_replace_original_during_fallback(tmp_path, payload):
    client = Client(payload)
    original = client.message
    client.message = message_for(payload, document_id=999)
    client.failures[0] = [errors.FileReferenceExpiredError(None)]
    with pytest.raises(transfer.MediaChangedError):
        await download(client, tmp_path / "video", message=original)
    assert client.refresh_calls == 1 and client.sequential_calls == 0
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_truncated_sequential_fallback_is_not_accepted(tmp_path, payload):
    client = Client(payload)
    client.payload = payload[:-1]
    client.failures[0] = [errors.FileReferenceExpiredError(None)]
    with pytest.raises(transfer.IncompleteDownloadError, match="fallback size"):
        await download(client, tmp_path / "video")
    assert client.sequential_calls == 1
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [StopAsyncIteration(), errors.FloodWaitError(None, capture=300)]
)
async def test_early_eof_and_flood_wait_propagate_without_fallback(tmp_path, payload, failure):
    client = Client(payload)
    client.failures[0] = [failure]
    with pytest.raises((transfer.IncompleteDownloadError, errors.FloodWaitError)):
        await download(client, tmp_path / "video")
    assert list(tmp_path.iterdir()) == [] and client.sequential_calls == 0
    assert client.active == 0 and all(it.closed for it in client.iterators)


@pytest.mark.asyncio
async def test_truncated_chunk_is_rejected(tmp_path, payload):
    client = Client(payload)
    client.payload = payload[:-1]
    with pytest.raises(transfer.IncompleteDownloadError):
        await download(client, tmp_path / "video")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_callback_limit_exception_cancels_siblings(tmp_path, payload):
    client = Client(payload)

    def limit(received, total):
        raise ValueError("size limit")

    with pytest.raises(ValueError, match="size limit"):
        await download(client, tmp_path / "video", callback=limit)
    assert client.active == 0 and all(it.closed for it in client.iterators)
    assert list(tmp_path.iterdir()) == [] and client.sequential_calls == 0


@pytest.mark.asyncio
async def test_small_document_keeps_standard_download(tmp_path):
    client = Client(b"small")
    stats = {}
    result = await download(client, tmp_path / "video", stats=stats)
    assert Path(result).read_bytes() == b"small"
    assert client.sequential_calls == 1 and client.iterators == []
    assert stats["method"] == "sequential"


def test_write_all_handles_short_writes():
    class ShortWriter:
        position = None
        data = bytearray()

        def seek(self, offset):
            self.position = offset

        def write(self, block):
            self.data.extend(block[:2])
            return min(2, len(block))

    handle = ShortWriter()
    transfer._write_all(handle, b"1234567", 123)
    assert handle.position == 123 and handle.data == b"1234567"


@pytest.mark.asyncio
async def test_stalled_parts_time_out_and_join_all_writers(tmp_path, payload, monkeypatch):
    client = Client(payload)
    client.block = True
    monkeypatch.setattr(transfer, "PART_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(transfer, "PART_TIMEOUT_MARGIN_SECONDS", 0)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(download(client, tmp_path / "video"), 1)
    assert client.active == 0 and all(it.closed for it in client.iterators)
    assert list(tmp_path.iterdir()) == []
    assert client.sequential_calls == 0


@pytest.mark.asyncio
async def test_automatic_flood_wait_has_its_own_timeout_allowance(tmp_path, payload, monkeypatch):
    client = Client(payload)
    client.flood_sleep_threshold = 0.05
    client.part_delays[0] = 0.03
    monkeypatch.setattr(transfer, "PART_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(transfer, "PART_TIMEOUT_MARGIN_SECONDS", 0)
    stats = {}
    result = await download(client, tmp_path / "video", stats=stats)
    assert Path(result).read_bytes() == payload
    assert client.offsets.count(0) == 1 and stats["part_retries"] == 0


@pytest.mark.asyncio
async def test_durable_job_retries_parallel_failure_then_reuses_completed_file(
    tmp_path, payload, monkeypatch
):
    from telegram_mcp.tools import media

    client = Client(payload)
    client.failures[0] = [ConnectionError("reset"), ConnectionError("reset")]

    async def roots(ctx, tool_name):
        return [tmp_path], None

    async def entity(chat_id, cl):
        return "entity"

    monkeypatch.setattr(media, "_ensure_allowed_roots", roots)
    monkeypatch.setattr(media, "resolve_entity", entity)
    monkeypatch.setattr(media, "get_marked_id", lambda value: -123)
    monkeypatch.setattr(media, "get_client", lambda account=None: client)
    monkeypatch.setattr(media, "is_multi_mode", lambda: False)
    start = inspect.unwrap(media.start_media_download)
    status = inspect.unwrap(media.get_media_download)

    first = json.loads(await start(chat_id=-123, message_id=7))
    await media._media_download_tasks[first["job_id"]]
    failed = json.loads(await status(job_id=first["job_id"]))
    assert failed["status"] == "blocked" and failed["error"]["code"] == "download_failed"
    assert list((tmp_path / "downloads").glob("*.mp4")) == []

    second = json.loads(await start(chat_id=-123, message_id=7))
    assert second["job_id"] == first["job_id"] and second["attempt"] == 2
    await media._media_download_tasks[second["job_id"]]
    completed = json.loads(await status(job_id=second["job_id"]))
    assert completed["status"] == "downloaded"
    assert completed["transfer"]["method"] == "parallel"
    assert Path(completed["file_path"]).read_bytes() == payload
    calls = len(client.iterators)
    reused = json.loads(await start(chat_id=-123, message_id=7))
    assert reused["reused"] and reused["status"] == "downloaded"
    assert len(client.iterators) == calls
    assert list((tmp_path / "downloads").glob(".telegram-mcp-job-*")) == []


@pytest.mark.asyncio
async def test_job_part_admission_rechecks_budget_after_wait(monkeypatch):
    from telegram_mcp.tools import media_stream

    waits = iter([0.001, None])
    accounts = []

    def budget(account, client, rpc):
        accounts.append(account)
        return next(waits)

    monkeypatch.setattr(media_stream, "_part_wait", budget)
    token = transfer._account.set("work")
    try:
        await transfer._admit(None, None)
    finally:
        transfer._account.reset(token)
    assert accounts == ["work", "work"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
async def test_sequential_dispatch_reserves_every_part(tmp_path, monkeypatch, fallback):
    from telethon import TelegramClient
    from telethon.sessions import MemorySession
    from unittest.mock import AsyncMock
    from telegram_mcp.tools import media_stream

    client = TelegramClient(MemorySession(), 12345, "dummy_hash")
    payload = b"x" * (transfer.PARALLEL_MIN_BYTES + 7 if fallback else 300000)
    msg = types.Message(
        id=7,
        peer_id=types.PeerUser(1),
        date=datetime.now(timezone.utc),
        message="",
        media=types.MessageMediaDocument(document=message_for(payload).document),
    )
    events = []

    def reserve(account, transport, rpc):
        assert transport is client and account == "work"
        events.append(("reserve", rpc.offset))
        return None

    async def send(request, **kwargs):
        events.append(("send", request.offset))
        return SimpleNamespace(bytes=payload[request.offset : request.offset + request.limit])

    monkeypatch.setattr(media_stream, "_part_wait", reserve)
    client._sender.send = send
    if fallback:
        monkeypatch.setattr(
            transfer,
            "_parallel_document",
            AsyncMock(side_effect=errors.FileReferenceExpiredError(request=None)),
        )
        client.get_messages = AsyncMock(return_value=msg)
    stats = {}
    path = await transfer.download_media_file(
        client,
        msg,
        entity="entity",
        file=str(tmp_path / "video"),
        progress_callback=None,
        account="work",
        stats=stats,
    )
    assert stats["method"] == ("sequential_fallback" if fallback else "sequential")
    assert Path(path).read_bytes() == payload
    assert len(events) >= 4
    assert events == [
        event
        for kind, offset in events
        if kind == "send"
        for event in (("reserve", offset), ("send", offset))
    ]
    assert client._sender.send is send


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("migrate", [False, True])
async def test_private_sequential_denial_after_budget_wait(
    tmp_path, monkeypatch, fallback, migrate
):
    from telethon import TelegramClient
    from telethon.sessions import MemorySession
    from unittest.mock import AsyncMock
    from telegram_mcp.tools import media_stream

    client = TelegramClient(MemorySession(), 12345, "dummy_hash")
    user = types.User(id=1)
    profile = SimpleNamespace(id=1, noforwards_my_enabled=False, noforwards_peer_enabled=False)
    payload = b"x" * (transfer.PARALLEL_MIN_BYTES if fallback else 1024)
    msg = types.Message(
        id=7,
        peer_id=types.PeerUser(1),
        date=datetime.now(timezone.utc),
        message="",
        media=types.MessageMediaDocument(document=message_for(payload).document),
    )
    client._sender.send = AsyncMock(side_effect=errors.FileMigrateError(request=None, capture=2))
    client.get_messages = AsyncMock(return_value=msg)
    client.session.set_dc(1, "127.0.0.1", 443)
    exported = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(bytes=payload)))
    client._borrow_exported_sender = AsyncMock(return_value=exported)
    client._return_exported_sender = AsyncMock()
    if fallback:
        monkeypatch.setattr(
            transfer,
            "_parallel_document",
            AsyncMock(side_effect=errors.FileReferenceExpiredError(request=None)),
        )

    async def lookup(self, request, **kwargs):
        return SimpleNamespace(full_user=profile)

    async def wait(delay):
        profile.noforwards_peer_enabled = True

    monkeypatch.setattr(TelegramClient, "__call__", lookup)
    # Telethon starts on the account DC and switches on FileMigrateError.
    waits = iter([None, 1] if migrate else [1])
    monkeypatch.setattr(media_stream, "_part_wait", lambda *_: next(waits, None))
    monkeypatch.setattr(asyncio, "sleep", wait)
    with pytest.raises(transfer.MediaSaveRestricted):
        await transfer.download_media_file(
            client, msg, entity=user, file=str(tmp_path / "stage"), progress_callback=None
        )
    if migrate:
        client._sender.send.assert_awaited_once()
        client._borrow_exported_sender.assert_awaited_once_with(2)
        client._return_exported_sender.assert_awaited_once_with(exported)
    else:
        client._sender.send.assert_not_awaited()
    exported.send.assert_not_awaited()
    assert profile.noforwards_peer_enabled


@pytest.mark.asyncio
async def test_late_reader_does_not_join_profile_request_started_before_its_slot():
    entered, release = asyncio.Event(), asyncio.Event()

    async def lookup(request):
        restricted = entered.is_set()
        entered.set()
        await release.wait()
        return SimpleNamespace(
            full_user=SimpleNamespace(
                id=1, noforwards_my_enabled=restricted, noforwards_peer_enabled=False
            )
        )

    guard = transfer._PrivateRead(lookup, types.User(id=1))
    first = asyncio.create_task(guard.check())
    await asyncio.wait_for(entered.wait(), 1)
    late = asyncio.create_task(guard.check())
    asyncio.get_running_loop().call_soon(release.set)
    await first
    with pytest.raises(transfer.MediaSaveRestricted):
        await late


@pytest.mark.asyncio
async def test_one_reader_timeout_does_not_cancel_a_sibling_profile_check():
    entered, release = asyncio.Event(), asyncio.Event()

    async def lookup(request):
        entered.set()
        await release.wait()
        return SimpleNamespace(
            full_user=SimpleNamespace(
                id=1, noforwards_my_enabled=False, noforwards_peer_enabled=False
            )
        )

    guard = transfer._PrivateRead(lookup, types.User(id=1))
    first = asyncio.create_task(guard.check())
    second = asyncio.create_task(guard.check())
    await asyncio.wait_for(entered.wait(), 1)
    first.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.wait_for(second, 1)


@pytest.mark.asyncio
async def test_last_reader_cancellation_joins_the_profile_request():
    entered, closed = asyncio.Event(), asyncio.Event()

    async def lookup(request):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    guard = transfer._PrivateRead(lookup, types.User(id=1))
    reader = asyncio.create_task(guard.check())
    await asyncio.wait_for(entered.wait(), 1)
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    assert closed.is_set()
