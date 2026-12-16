"""One-use, local delivery of a verified MP4 document through the shared client."""

import asyncio
import hashlib
import json
import os
import re
import stat
import time
from dataclasses import dataclass
from functools import wraps
from pathlib import Path

from mcp.server.fastmcp import Context
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from telethon import functions, helpers, types

from telegram_mcp import runtime
from telegram_mcp.tools.folders import _positive_config_number
from telegram_mcp.tools.media_stream import (
    BLOCK,
    MAX_BYTES,
    _load_grant,
    _local,
    _PartClient,
    _part_wait,
)

WINDOW = 6
SMALL_FILE_BYTES = 10 * 1024**2
UNCERTAIN = "Delivery uncertain. Do not retry. Check the destination."


class _NotSent(ToolError):
    """Only carry a public message for a failure known to precede dispatch."""

    def __init__(self, public_message):
        super().__init__(public_message)
        self.public_message = public_message


@dataclass(frozen=True)
class _Grant:
    file: Path
    info: os.stat_result
    account: str
    source: Path
    size: int
    expires: float

    def consume(self):
        # Another call may have used or replaced the grant during Telegram preflight.
        try:
            if time.time() >= self.expires or not os.path.samestat(self.info, self.file.lstat()):
                raise _NotSent("Document grant changed or expired.")
            self.file.unlink()
        except OSError:
            raise _NotSent("Document grant no longer available.") from None


def _read_grant(account, chat_id, sha256):
    """The operator supplies the exact source locally. No remote path input."""
    try:
        grant, info, row = _load_grant()
        if (
            row["action"] != "send_document"
            or row["account"] != account
            or row["chat_id"] != chat_id
            or row["sha256"] != sha256
            or not re.fullmatch("[0-9a-f]{64}", sha256)
            or not 0 < row["expires"] - time.time() <= 1800
        ):
            raise ValueError
        path = Path(row["path"])
        if (
            path.resolve(strict=True) != path
            or path.suffix.lower() != ".mp4"
            or runtime._ensure_extension_allowed("send_file", path)
            or not 0 < row["size"] <= MAX_BYTES
        ):
            raise ValueError
        return _Grant(grant, info, account, path, row["size"], row["expires"])
    except (OSError, KeyError, ValueError, TypeError, RuntimeError):
        raise _NotSent("Missing or invalid one-use document grant.") from None


async def _check_upload_limit(client, size):
    """Apply Telegram's account-specific limit before uploading any large file parts."""
    if size <= SMALL_FILE_BYTES:
        return
    result = await client(functions.help.GetAppConfigRequest(hash=0))
    limits = {}
    if isinstance(result, types.help.AppConfig) and isinstance(result.config, types.JsonObject):
        limits = {
            entry.key: _positive_config_number(entry.value)
            for entry in result.config.value
            if entry.key.startswith("upload_max_fileparts_")
        }
    limit = limits.get("upload_max_fileparts_default") or 4000
    if size > limit * BLOCK and await runtime.account_is_premium(client):
        limit = limits.get("upload_max_fileparts_premium") or 8000
    if size > limit * BLOCK:
        raise _NotSent(
            f"Document exceeds this account's upload limit of {limit * BLOCK} bytes. "
            "No upload started."
        )


def _digest(src):
    sha = hashlib.sha256()
    for block in iter(lambda: src.read(BLOCK), b""):
        sha.update(block)
    src.seek(0)
    return sha.hexdigest()


def _check_upload(grant):
    if time.time() >= grant.expires:
        raise _NotSent("Grant expired before send.")
    if wait := runtime._transfer_cooldown("send_local_document", grant.account):
        raise _NotSent(runtime._floodgate_rate_limited_message("send_local_document", wait))


async def _wait_for_slot(grant, wait):
    if time.time() + wait >= grant.expires:
        raise _NotSent("Document grant expires before the next upload slot.")
    await asyncio.sleep(wait)


class _DeferredPart(Exception):
    """Only undispatched parts can be rescheduled outside Telethon's retry loop."""


class _WindowSender:
    """Keep dispatched parts alive until Telethon receives all their replies."""

    def __init__(self, sender):
        self.sender = sender
        self.in_flight = set()
        self.flood = None
        self.deadline = 0

    async def send(self, rpc, **kwargs):
        task = asyncio.current_task()
        self.in_flight.add(task)
        try:
            return await self.sender.send(rpc, **kwargs)
        except runtime.FLOOD_WAIT_ERRORS as error:
            if not self.flood or time.monotonic() + error.seconds > self.deadline:
                raise
            # Count this reply once, but keep Telethon from replacing a longer
            # cached wait or sleeping to retry a part of an aborted upload.
            runtime._floodgate_report_flood("send_local_document", error.seconds, error=error)
            raise _NotSent(self.flood) from None
        finally:
            self.in_flight.remove(task)


async def _save_part(client, grant, request, window):
    started = False
    retry_at = 0

    async def admit(transport, rpc):
        nonlocal started, retry_at
        while True:
            if window.flood:
                raise _NotSent(window.flood)
            _check_upload(grant)
            # Only the logical send uses "send". Parts share the account's default budget.
            wait = _part_wait(grant.account, transport, rpc)
            if not wait:
                started = True
                return
            if not started:
                retry_at = time.monotonic() + wait
                raise _DeferredPart
            await _wait_for_slot(grant, wait)

    try:
        saved = await _PartClient(client, admit)._call(window, request)
    except _DeferredPart:
        return retry_at
    if saved is not True:
        raise _NotSent("Telegram rejected a document part.")
    return 0


async def _save_window(client, grant, requests):
    tasks = []
    window = _WindowSender(client._sender)

    async def save(request):
        try:
            return await _save_part(client, grant, request, window)
        except runtime.FLOOD_WAIT_ERRORS as error:
            # Stop queued parts and retries immediately. An outstanding RPC
            # can still report a longer wait, even if its future is already done.
            window.deadline = time.monotonic() + error.seconds
            window.flood = runtime.log_and_format_error("send_local_document", error)
            for task in tasks:
                if task is not asyncio.current_task() and task not in window.in_flight:
                    task.cancel()

    for request in requests:
        if window.flood:
            break
        tasks.append(asyncio.create_task(save(request)))
    results = await asyncio.gather(*tasks, return_exceptions=True)
    if window.flood:
        raise _NotSent(window.flood)
    return results


async def _save_parts(client, grant, requests):
    while requests:
        # Drain in-flight RPCs and surface any failure before waiting for deferred parts.
        results = await _save_window(client, grant, requests)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        if not (retry_at := max(results)):
            return
        # Other parts in this window may have taken longer than the deferral.
        requests = [r for r, deadline in zip(requests, results) if deadline]
        wait = retry_at - time.monotonic()
        if wait > 0:
            await _wait_for_slot(grant, wait)


async def _upload(client, src, grant, expected, ctx):
    """Pipeline parts on the existing MTProto session. Never retry a send."""
    name, size = grant.source.name, grant.size
    file_id = helpers.generate_random_long()
    count = (size + BLOCK - 1) // BLOCK
    sha = hashlib.sha256()
    small = size <= SMALL_FILE_BYTES
    md5 = hashlib.md5(usedforsecurity=False) if small else None
    for start in range(0, count, WINDOW):
        requests = []
        end = min(start + WINDOW, count)
        for i in range(start, end):
            data = src.read(BLOCK)
            if len(data) != min(BLOCK, size - i * BLOCK):
                raise _NotSent("Source length changed.")
            sha.update(data)
            if small:
                md5.update(data)
                request = functions.upload.SaveFilePartRequest(file_id, i, data)
            else:
                request = functions.upload.SaveBigFilePartRequest(file_id, i, count, data)
            requests.append(request)
        await _save_parts(client, grant, requests)
        await ctx.report_progress(min(end * BLOCK, size), size)
    if src.read(1) or sha.hexdigest() != expected:
        raise _NotSent("Source changed during upload.")
    if small:
        return types.InputFile(file_id, count, name, md5.hexdigest())
    return types.InputFileBig(file_id, count, name)


def _check_message(msg, chat_id, name, size):
    if not (
        msg
        and msg.out
        and msg.chat_id == chat_id
        and msg.document
        and not msg.video
        and not msg.message
        and msg.file.name == name
        and msg.document.size == size
    ):
        raise ToolError(UNCERTAIN)


@runtime.with_account(readonly=False, rate_limit_error=_NotSent)
@runtime.validate_id(
    "chat_id", raise_errors=True, error_factory=lambda _: _NotSent("Unavailable destination.")
)
@runtime.flood_category("send")
async def send_local_document(chat_id: int, sha256: str, account: str, ctx: Context) -> str:
    """Send an explicitly granted local MP4 once as an uncaptioned private document."""
    try:
        if (
            not _local(ctx.request_context.request)
            or chat_id <= 0
            or runtime.is_chat_blocked(chat_id)
        ):
            raise _NotSent("Unavailable destination.")
        grant = _read_grant(account, chat_id, sha256)
        client = runtime.get_client(account)
        entity, uploaded = await _prepare_upload(client, chat_id, grant, sha256, ctx)
    except _NotSent:
        raise
    except OSError:
        raise _NotSent(
            "Upload interrupted before sending. Check the source and connection."
        ) from None
    except Exception as error:
        raise _NotSent(runtime.log_and_format_error("send_local_document", error)) from None
    _check_upload(grant)
    message_id = await _send_and_verify(client, entity, uploaded, grant)
    return json.dumps(
        dict(message_id=message_id, size=grant.size, sha256=sha256, name=grant.source.name),
        ensure_ascii=False,
    )


@runtime.mcp.tool(
    annotations=ToolAnnotations(
        title="Send Granted Local Document", openWorldHint=True, destructiveHint=True
    )
)
@wraps(send_local_document)
async def _document_tool(**kwargs):
    """Preserve the tool schema and signal only definitive pre-send failures to the client."""
    try:
        return await send_local_document(**kwargs)
    except _NotSent as error:
        message = error.public_message
        return CallToolResult(
            isError=True,
            content=[TextContent(type="text", text=message)],
            structuredContent={"result": message},
            _meta={"telegram_mcp/delivery": "not_sent"},
        )


async def _send_and_verify(client, entity, uploaded, grant):
    """Once the send starts, a missing response must never imply a safe retry."""
    name = grant.source.name
    try:
        sent = await client.send_file(
            entity,
            uploaded,
            force_document=True,
            mime_type="video/mp4",
            attributes=[types.DocumentAttributeFilename(name)],
        )
        _check_message(sent, entity.id, name, grant.size)
        verified = await client.get_messages(entity, ids=sent.id)
        _check_message(verified, entity.id, name, grant.size)
        if verified.id != sent.id or verified.document.id != sent.document.id:
            raise ToolError(UNCERTAIN)
    except ToolError:
        raise
    except Exception as error:
        warning = UNCERTAIN
        if runtime._is_flood_wait(error):
            warning = (
                f"Delivery uncertain. Do not retry. Wait {error.seconds} seconds "
                "before checking the destination."
            )
        message = runtime.log_and_format_error("send_local_document", error, user_message=warning)
        raise ToolError(message) from None
    return verified.id


async def _prepare_upload(client, chat_id, grant, sha256, ctx):
    entity = await runtime.resolve_entity(chat_id, client)
    if (
        not isinstance(entity, types.User)
        or entity.id != chat_id
        or entity.bot
        or entity.deleted
        or entity.is_self
        or runtime.is_chat_blocked(chat_id, entity)
    ):
        raise _NotSent("Private recipient unavailable.")
    await _check_upload_limit(client, grant.size)
    grant.consume()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(grant.source, flags), "rb") as src:
        status = os.fstat(src.fileno())
        if not stat.S_ISREG(status.st_mode) or status.st_size != grant.size:
            raise _NotSent("Invalid source.")
        if await asyncio.to_thread(_digest, src) != sha256:
            raise _NotSent("Source differs from grant.")
        uploaded = await _upload(client, src, grant, sha256, ctx)
    return entity, uploaded
