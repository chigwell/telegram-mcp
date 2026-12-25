"""Bounded parallel document transfer through the existing Telethon client."""

import asyncio
import inspect
import os
import time
from contextlib import aclosing
from contextvars import ContextVar
from functools import partial
from telethon.requestiter import RequestIter
from telegram_mcp import runtime

from pathlib import Path

from telethon import errors, types, utils
from telethon.client.downloads import DownloadMethods, _CdnRedirect, _DirectDownloadIter

_account = ContextVar("download_account", default=None)


class MediaSaveRestricted(Exception):
    """A fresh private chat check denied the first read."""


class _ProfileFlood(Exception):
    """Keep a profile FloodWait out of Telethon's file retry loop."""


class _PrivateRead:
    """Batch readers that are ready before the profile request starts."""

    def __init__(self, client, user):
        self.client = client
        self.user = user
        self.pending = None
        self.waiters = {}

    async def _refresh(self):
        # A late reader must not join a request sent before it obtained its slot.
        self.pending = None
        try:
            allowed = await runtime.private_chat_allows_download(self.client, self.user)
        except runtime.FLOOD_WAIT_ERRORS as error:
            raise _ProfileFlood(error) from None
        except Exception:
            raise MediaSaveRestricted from None
        if not allowed:
            raise MediaSaveRestricted

    async def check(self):
        if self.pending is None or self.pending.done():
            self.pending = asyncio.create_task(self._refresh())
        task = self.pending
        self.waiters[task] = self.waiters.get(task, 0) + 1
        try:
            # A single stripe's timeout must not cancel its siblings' check.
            await asyncio.shield(task)
        finally:
            self.waiters[task] -= 1
            if not self.waiters[task]:
                del self.waiters[task]
                if not task.done():
                    if self.pending is task:
                        self.pending = None
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        if delay := runtime._transfer_cooldown("start_media_download", _account.get()):
            raise runtime._CachedFloodWait(delay)


async def _admit(client, rpc, *, guard=None, first_offset=0):
    from telegram_mcp.tools.media_stream import _part_wait

    while True:
        if delay := runtime._transfer_cooldown("start_media_download", _account.get()):
            raise runtime._CachedFloodWait(delay)
        if guard is not None and getattr(rpc, "offset", first_offset) == first_offset:
            await guard.check()
        # Reserve only at dispatch. A delayed reader must refresh after every sleep.
        delay = _part_wait(_account.get(), client, rpc)
        if not delay:
            return
        await asyncio.sleep(delay)


PART_BYTES = 256 * 1024
PARALLEL_WORKERS = 4
PARALLEL_MIN_BYTES = PARALLEL_WORKERS * PART_BYTES
PART_TIMEOUT_SECONDS = 60
PART_TIMEOUT_MARGIN_SECONDS = 5
_part_semaphore = None
_part_semaphore_loop = None


class IncompleteDownloadError(Exception):
    """The stream does not contain the declared document bytes."""


class MediaChangedError(Exception):
    """Refreshing a file reference returned a different attachment."""


def _part_slots():
    global _part_semaphore, _part_semaphore_loop
    loop = asyncio.get_running_loop()
    if _part_semaphore is None or _part_semaphore_loop is not loop:
        _part_semaphore = asyncio.Semaphore(PARALLEL_WORKERS)
        _part_semaphore_loop = loop
    return _part_semaphore


def _part_timeout(client):
    # Telethon handles short FloodWaits by sleeping inside __anext__. Give its
    # configured automatic wait a separate allowance before a transport retry.
    flood_wait = max(0, getattr(client, "flood_sleep_threshold", 0) or 0)
    return PART_TIMEOUT_SECONDS + flood_wait + PART_TIMEOUT_MARGIN_SECONDS


async def _close_iterator(iterator):
    # Telethon 1.44 can fail/cancel initialization before assigning _sender.
    if isinstance(iterator, _DirectDownloadIter) and not hasattr(iterator, "_sender"):
        return
    await iterator.close()


def _write_all(handle, chunk, offset):
    # No awaits between seek/write: all workers share this event-loop thread.
    handle.seek(offset)
    remaining = memoryview(chunk)
    while remaining:
        written = handle.write(remaining)
        if not written:
            raise OSError("short write while downloading media")
        remaining = remaining[written:]


async def _document_parts(client, document, worker, stats, guard):
    location = utils._get_file_info(document).location
    offset = worker * PART_BYTES
    iterator = None
    retry_used = False
    try:
        while offset < document.size:
            try:
                async with _part_slots():
                    if iterator is None:
                        # A bare location keeps file_size/limit unknown. In
                        # 1.44 an inferred limit can select the generic
                        # iterator even for aligned offset/stride values.
                        iterator = client.iter_download(
                            location,
                            offset=offset,
                            stride=PARALLEL_WORKERS * PART_BYTES,
                            chunk_size=PART_BYTES,
                            request_size=PART_BYTES,
                            dc_id=document.dc_id,
                        )
                        if isinstance(iterator, RequestIter):
                            from telegram_mcp.tools.media_stream import _PartClient

                            admit = partial(_admit, guard=guard, first_offset=worker * PART_BYTES)
                            iterator.client = _PartClient(iterator.client, admit)
                        elif guard is not None and offset == worker * PART_BYTES:
                            await guard.check()
                    chunk = await asyncio.wait_for(iterator.__anext__(), _part_timeout(client))
            except (ConnectionError, asyncio.TimeoutError, errors.TimedOutError):
                if retry_used:
                    raise
                retry_used = True
                stats["part_retries"] += 1
                if iterator is not None:
                    await _close_iterator(iterator)
                    iterator = None
                continue
            except StopAsyncIteration as error:
                raise IncompleteDownloadError("stream ended before declared size") from error
            yield offset, chunk
            offset += PARALLEL_WORKERS * PART_BYTES
            retry_used = False
    finally:
        if iterator is not None:
            await _close_iterator(iterator)


async def _parallel_document(client, document, target, progress_callback, stats, guard):
    size = document.size
    received = 0

    with target.open("wb") as handle:

        async def stripe(worker):
            nonlocal received
            async with aclosing(_document_parts(client, document, worker, stats, guard)) as parts:
                async for offset, chunk in parts:
                    expected = min(PART_BYTES, size - offset)
                    if len(chunk) != expected:
                        raise IncompleteDownloadError("chunk length differs from declared size")
                    _write_all(handle, chunk, offset)
                    received += len(chunk)
                    if progress_callback:
                        result = progress_callback(received, size)
                        if inspect.isawaitable(result):
                            await result

        tasks = [asyncio.create_task(stripe(worker)) for worker in range(PARALLEL_WORKERS)]
        try:
            await asyncio.gather(*tasks)
        finally:
            # gather alone leaves siblings running after one fails. Join every
            # writer before closing/removing the staging file or falling back.
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if received != size:
            raise IncompleteDownloadError("incomplete document coverage")
        handle.flush()
        os.fsync(handle.fileno())
    if target.stat().st_size != size:
        raise IncompleteDownloadError("staged size differs from declared size")
    return str(target)


def _same_document(original, refreshed):
    other = getattr(refreshed, "document", None)
    return isinstance(other, types.Document) and all(
        getattr(original, field) == getattr(other, field)
        for field in ("id", "access_hash", "size", "dc_id", "mime_type")
    )


async def download_media_file(
    client, message, *, entity, file, progress_callback, stats=None, account=None
):
    """Download into caller-owned staging; caller alone publishes the final file.

    Large documents use four striped readers, with at most four parallel part
    requests across transfers. Photos/cached media retain Telethon's handling.
    A reference/CDN transition gets one fresh-message sequential fallback.
    Cancellation, flood waits and exhausted transport retries propagate.
    """
    stats = stats if stats is not None else {}
    stats.update(method="sequential", workers=1, part_retries=0)
    guard = _PrivateRead(client, entity) if isinstance(entity, types.User) else None
    token = _account.set(account)
    started = time.monotonic()
    document = getattr(message, "document", None)
    target = None
    try:
        if isinstance(document, types.Document) and document.size >= PARALLEL_MIN_BYTES:
            target = Path(f"{file}{utils.get_extension(document)}")
            stats.update(method="parallel", workers=PARALLEL_WORKERS, part_bytes=PART_BYTES)
            try:
                return await _parallel_document(
                    client, document, target, progress_callback, stats, guard
                )
            except (
                errors.FileReferenceExpiredError,
                errors.FilerefUpgradeNeededError,
                _CdnRedirect,
            ) as error:
                target.unlink(missing_ok=True)
                refreshed = await client.get_messages(entity, ids=message.id)
                if (
                    not _same_document(document, refreshed)
                    or getattr(refreshed, "noforwards", False)
                    or getattr(getattr(refreshed, "media", None), "ttl_seconds", None)
                ):
                    raise MediaChangedError(
                        "attachment changed while refreshing file reference"
                    ) from error
                message = refreshed
                stats.update(
                    method="sequential_fallback", workers=1, fallback_reason=type(error).__name__
                )
        from telegram_mcp.tools.media_stream import _SequentialClient

        downloader = (
            _SequentialClient(client, partial(_admit, guard=guard))
            if isinstance(client, DownloadMethods)
            else client
        )
        downloaded = await downloader.download_media(
            message, file=file, progress_callback=progress_callback
        )
        if target is not None and (
            not downloaded or Path(downloaded).stat().st_size != document.size
        ):
            raise IncompleteDownloadError("fallback size differs from declared size")
        return downloaded
    except BaseException as error:
        if target is not None:
            target.unlink(missing_ok=True)
        if isinstance(error, _ProfileFlood):
            raise error.args[0] from None
        raise
    finally:
        _account.reset(token)
        stats["seconds"] = round(time.monotonic() - started, 6)
