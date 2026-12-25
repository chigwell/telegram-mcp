"""Faster replacement for ``client.download_media`` on large documents.

Telethon downloads a file strictly in sequence and picks 128 KB parts for anything up to
100 MB, so the speed is capped at one small part per round trip. Requesting the largest
allowed part from a few workers at once keeps the connection busy instead.
"""

import asyncio
import contextlib
import logging
import os
from typing import Any, BinaryIO, Callable, Optional

from telethon import types, utils
from telethon.errors import FloodPremiumWaitError, FloodWaitError, RPCError

logger = logging.getLogger("telegram_mcp")

PART_BYTES = 512 * 1024  # the maximum upload.getFile accepts
WORKERS = 4  # more workers were not faster on one connection
MIN_BYTES = 4 * PART_BYTES

ProgressCallback = Callable[[int, int], None]


class _IncompleteDownload(Exception):
    """Telegram returned fewer bytes than the document declares."""


def _document_of(target: Any) -> Optional[types.Document]:
    """The document ``client.download_media(target)`` would fetch, if it is one."""
    if isinstance(target, types.Document):
        return target
    media = getattr(target, "media", target)
    if not isinstance(media, types.MessageMediaDocument):
        return None
    return media.document if isinstance(media.document, types.Document) else None


async def download_media_to_path(
    client: Any, target: Any, path: str, progress_callback: Optional[ProgressCallback] = None
) -> Optional[str]:
    """Download ``target`` to ``path`` and return the path written, None on failure.

    Same contract as ``client.download_media(target, file=path)``, including the
    extension added to a path that has none. Photos and small files, and documents the
    parallel path cannot fetch (a CDN redirect, an expired file reference), go through
    ``client.download_media``.
    """
    document = _document_of(target)
    if document is not None and document.size >= MIN_BYTES:
        full_path = path
        if not os.path.splitext(path)[1]:
            full_path += utils.get_extension(document)
        try:
            await _download_parallel(client, document, full_path, progress_callback)
            return full_path
        except (FloodWaitError, FloodPremiumWaitError):
            raise  # a second attempt would only extend the wait
        except (RPCError, _IncompleteDownload, _cdn_redirect_error()) as e:
            logger.warning(
                "Parallel download failed (%s); retrying sequentially", type(e).__name__
            )
            os.unlink(full_path)

    kwargs = {} if progress_callback is None else {"progress_callback": progress_callback}
    return await client.download_media(target, file=path, **kwargs)


def _cdn_redirect_error() -> type[Exception]:
    """Telethon's private CDN signal; only its own download_media can follow it."""
    from telethon.client import downloads

    return getattr(downloads, "_CdnRedirect", _IncompleteDownload)


async def _download_parallel(
    client: Any,
    document: types.Document,
    path: str,
    progress_callback: Optional[ProgressCallback],
) -> None:
    size = document.size
    parts = (size + PART_BYTES - 1) // PART_BYTES
    workers = min(WORKERS, parts)
    received = 0

    async def fetch(first_part: int, output: BinaryIO) -> None:
        nonlocal received
        offset = first_part * PART_BYTES
        stream = client.iter_download(
            document,
            offset=offset,
            stride=workers * PART_BYTES,
            limit=(parts - first_part + workers - 1) // workers,
            request_size=PART_BYTES,
            chunk_size=PART_BYTES,
            file_size=size,
        )
        try:
            async for chunk in stream:
                output.seek(offset)  # no await before write: workers share the handle
                output.write(chunk)
                offset += workers * PART_BYTES
                received += len(chunk)
                if progress_callback is not None:
                    progress_callback(received, size)
        finally:
            # Telethon has no _sender to release if it failed to reach the file's DC.
            with contextlib.suppress(AttributeError):
                await stream.close()

    with open(path, "wb") as output:
        tasks = [asyncio.ensure_future(fetch(part, output)) for part in range(workers)]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    if received != size:
        raise _IncompleteDownload(f"received {received} of {size} bytes")
