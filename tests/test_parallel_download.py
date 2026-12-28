import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.types import CallToolRequest
from telethon import types
from telethon.client.downloads import _CdnRedirect
from telethon.errors import FileReferenceExpiredError, FloodPremiumWaitError, FloodWaitError

from telegram_mcp import parallel_download, runtime
from telegram_mcp.parallel_download import MIN_BYTES, PART_BYTES, download_media_to_path


def _document(size, mime_type="application/pdf"):
    return types.Document(
        id=1,
        access_hash=1,
        file_reference=b"",
        date=None,
        mime_type=mime_type,
        size=size,
        dc_id=2,
        attributes=[],
    )


def _payload(size):
    parts = (size + PART_BYTES - 1) // PART_BYTES
    return b"".join(bytes([i + 1]) * PART_BYTES for i in range(parts))[:size]


class _Stream:
    def __init__(self, client, offset, stride, limit):
        self.client, self.offset, self.stride, self.left = client, offset, stride, limit

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.left <= 0 or self.offset >= len(self.client.payload):
            raise StopAsyncIteration
        self.client.active += 1
        self.client.peak = max(self.client.peak, self.client.active)
        try:
            await self.client.before_chunk(self.offset)
        finally:
            self.client.active -= 1
        chunk = self.client.payload[self.offset : self.offset + PART_BYTES]
        self.offset += self.stride
        self.left -= 1
        return chunk

    async def close(self):
        self.client.closed += 1


class _Client:
    """Serves iter_download from memory; download_media is the sequential fallback."""

    def __init__(self, payload, error=None):
        self.payload, self.error = payload, error
        self.active = self.peak = self.opened = self.closed = 0
        self.sequential = []

    async def before_chunk(self, offset):
        await asyncio.sleep(0)
        if self.error is not None and offset >= PART_BYTES:
            raise self.error

    def iter_download(self, file, *, offset, stride, limit, request_size, chunk_size, file_size):
        assert request_size == chunk_size == PART_BYTES
        self.opened += 1
        return _Stream(self, offset, stride, limit)

    async def download_media(self, target, file, **kwargs):
        self.sequential.append((target, file, kwargs))
        Path(f"{file}.seq").write_bytes(b"sequential")
        return f"{file}.seq"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [MIN_BYTES, MIN_BYTES + 1, 7 * PART_BYTES - 3, 9 * PART_BYTES])
async def test_parallel_parts_are_reassembled_in_order(tmp_path, size):
    client = _Client(_payload(size))
    progress = []

    path = await download_media_to_path(
        client,
        types.MessageMediaDocument(document=_document(size)),
        str(tmp_path / "file"),
        lambda received, total: progress.append((received, total)),
    )

    assert path == str(tmp_path / "file.pdf")
    assert Path(path).read_bytes() == client.payload
    assert client.peak == parallel_download.WORKERS
    assert client.opened == client.closed == parallel_download.WORKERS
    assert client.sequential == []
    assert progress == sorted(progress) and progress[-1] == (size, size)


@pytest.mark.asyncio
async def test_existing_extension_is_kept_and_message_is_accepted(tmp_path):
    client = _Client(_payload(MIN_BYTES))
    message = SimpleNamespace(media=types.MessageMediaDocument(document=_document(MIN_BYTES)))

    path = await download_media_to_path(client, message, str(tmp_path / "clip.mp4"))

    assert path == str(tmp_path / "clip.mp4")
    assert Path(path).read_bytes() == client.payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [_document(MIN_BYTES - 1), SimpleNamespace(media=types.MessageMediaPhoto()), object()],
)
async def test_small_files_and_photos_use_telethon(tmp_path, target):
    client = _Client(b"")

    path = await download_media_to_path(client, target, str(tmp_path / "file"))

    assert client.sequential == [(target, str(tmp_path / "file"), {})]
    assert client.opened == 0
    assert path == str(tmp_path / "file.seq")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "client",
    [
        _Client(_payload(MIN_BYTES), FileReferenceExpiredError(None)),
        _Client(_payload(MIN_BYTES), _CdnRedirect()),
        _Client(_payload(MIN_BYTES - PART_BYTES)),  # truncated by Telegram
    ],
    ids=["expired-reference", "cdn", "truncated"],
)
async def test_falls_back_to_telethon_and_leaves_no_partial_file(tmp_path, client):
    path = await download_media_to_path(client, _document(MIN_BYTES), str(tmp_path / "file"))

    assert Path(path).read_bytes() == b"sequential"
    assert [p.name for p in tmp_path.iterdir()] == ["file.seq"]
    assert client.opened == client.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [FloodWaitError, FloodPremiumWaitError])
async def test_flood_wait_is_not_retried(tmp_path, error):
    client = _Client(_payload(MIN_BYTES), error(None, capture=30))

    with pytest.raises(error):
        await download_media_to_path(client, _document(MIN_BYTES), str(tmp_path / "file"))

    assert client.sequential == []
    assert client.opened == client.closed


@pytest.mark.asyncio
async def test_unreachable_file_dc_falls_back(tmp_path, monkeypatch):
    client = _Client(_payload(MIN_BYTES), FileReferenceExpiredError(None))

    async def close(stream):
        raise AttributeError("_sender")

    monkeypatch.setattr(_Stream, "close", close)

    path = await download_media_to_path(client, _document(MIN_BYTES), str(tmp_path / "file"))

    assert Path(path).read_bytes() == b"sequential"


@pytest.mark.asyncio
async def test_progress_error_stops_every_worker(tmp_path):
    client = _Client(_payload(40 * PART_BYTES))
    calls = []

    def stop(received, total):
        calls.append(received)
        raise RuntimeError("limit")

    with pytest.raises(RuntimeError, match="limit"):
        await download_media_to_path(
            client, _document(40 * PART_BYTES), str(tmp_path / "file"), stop
        )

    assert len(calls) <= parallel_download.WORKERS
    assert client.active == 0
    assert client.opened == client.closed


async def _call_tool(monkeypatch, handler):
    handlers = runtime.mcp._mcp_server.request_handlers
    installed_handler = handlers[CallToolRequest]
    handlers[CallToolRequest] = handler
    try:
        runtime._install_annotation_hook()
        return await handlers[CallToolRequest](None)
    finally:
        handlers[CallToolRequest] = installed_handler


@pytest.mark.asyncio
async def test_progress_extends_the_tool_timeout_until_it_stalls(monkeypatch):
    monkeypatch.delenv("TELEGRAM_TOOL_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setattr(runtime, "TOOL_TIMEOUT_SECONDS_DEFAULT", 0.2)
    ticks = []

    async def handler(req):
        async def worker():  # downloads report progress from child tasks
            for _ in range(8):
                await asyncio.sleep(0.05)
                runtime.extend_tool_deadline()
                ticks.append(1)

        await asyncio.create_task(worker())
        await asyncio.Event().wait()

    response = await _call_tool(monkeypatch, handler)

    assert len(ticks) == 8  # 0.4 s of progress outlived the 0.2 s timeout
    assert "code: GEN-TIMEOUT" in response.root.content[0].text


@pytest.mark.asyncio
async def test_explicit_tool_timeout_is_not_extended(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TOOL_TIMEOUT_SECONDS", "0.1")

    async def handler(req):
        while True:
            await asyncio.sleep(0.01)
            runtime.extend_tool_deadline()

    response = await asyncio.wait_for(_call_tool(monkeypatch, handler), 5)

    assert "timed out after 0.1s" in response.root.content[0].text


def test_extending_outside_a_tool_call_is_a_no_op():
    runtime.extend_tool_deadline()
