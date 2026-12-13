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
from telegram_mcp.tools.media_stream import BLOCK, MAX_BYTES, _load_grant, _local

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
        return _Grant(grant, info, path, row["size"], row["expires"])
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


async def _upload(client, src, name, size, expected, ctx):
    """Pipeline parts on the existing MTProto session. Never retry a send."""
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
        results = await asyncio.gather(*(client(r) for r in requests), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
            if result is not True:
                raise _NotSent("Telegram rejected a document part.")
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
    if time.time() >= grant.expires:
        raise _NotSent("Grant expired before send.")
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
        uploaded = await _upload(client, src, grant.source.name, grant.size, sha256, ctx)
    return entity, uploaded
