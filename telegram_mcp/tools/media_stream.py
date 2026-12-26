"""One-use, local streams of explicitly selected incoming Telegram attachments."""

import asyncio
import hashlib
import json
import math
import os
import secrets
import stat
import time
from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace

import anyio
from mcp.server.fastmcp import Context
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from telethon import errors, types
from telethon.requestiter import RequestIter
from telethon.client.downloads import DownloadMethods

from telegram_mcp import runtime
from telegram_mcp.runtime import (
    FLOOD_WAIT_ERRORS,
    _floodgate_rate_limited_message,
    _record_account_flood,
    _transfer_cooldown,
    get_client,
    is_chat_blocked,
    log_and_format_error,
    mcp,
    resolve_entity,
    validate_id,
    with_account,
)

BLOCK = 512 * 1024
MAX_BYTES = 4 * 1024**3
_tickets = {}
_slots = asyncio.Semaphore(3)


def _local(request):
    return (
        request is not None
        and request.client is not None
        and request.client.host in {"127.0.0.1", "::1"}
        and request.url.hostname in {"127.0.0.1", "::1", "localhost"}
        and not any(h in request.headers for h in ("origin", "forwarded", "x-forwarded-for"))
    )


def _load_grant():
    """Both local transfer directions require a private grant outside shared roots."""
    path = Path(os.getenv("TELEGRAM_LOCAL_STREAM_GRANT", ""))
    if not path.is_absolute() or runtime._path_is_within_any_root(
        path.resolve(strict=True), runtime.SERVER_ALLOWED_ROOTS
    ):
        raise ValueError
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as src:
        info = os.fstat(src.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError
        return path, info, json.loads(src.read(4096))


def _permitted(account, chat_id, message_id):
    """The local operator grants one short-lived batch, never an entire account."""
    try:
        _, _, grant = _load_grant()
        return (
            grant["account"] == account
            and grant["chat_id"] == chat_id
            and message_id in grant["message_ids"]
            and 0 < grant["expires"] - time.time() <= 3600
        )
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return False


def _eligible(msg, chat_id):
    if not msg or msg.out or msg.sender_id != chat_id or msg.chat_id != chat_id:
        return False
    doc = msg.document
    return (
        doc
        and 0 < doc.size <= MAX_BYTES
        and (msg.voice or doc.mime_type in {"video/mp4", "video/quicktime"})
        and not msg.noforwards
        and not getattr(msg.media, "ttl_seconds", None)
    )


def _stream_wait(account):
    return _transfer_cooldown("prepare_media_stream", account)


def _issue_ticket(scope, client, entity, msg, offset):
    if wait := _stream_wait(scope[0]):
        raise ToolError(_floodgate_rate_limited_message("prepare_media_stream", wait))
    now = time.monotonic()
    for key, entry in list(_tickets.items()):
        if entry[0] <= now or entry[1] == scope:
            del _tickets[key]
    if len(_tickets) >= 32:
        raise ToolError("Too many pending downloads.")
    token = secrets.token_urlsafe(32)
    _tickets[token] = (now + 60, scope, client, entity, msg, offset)
    return token


@mcp.tool(annotations=ToolAnnotations(title="Prepare Local Media Stream", readOnlyHint=True))
@with_account(readonly=False, returns_chat_data=True, rate_limit_error=ToolError)
@validate_id("chat_id", raise_errors=True)
async def prepare_media_stream(
    chat_id: int, message_id: int, account: str, ctx: Context, offset: int = 0
) -> str:
    """Issue a one-use local POST /media/stream bearer for a granted video or voice.
    Only for a local importer. Never display the bearer or put it in a URL.
    """
    scope = (account, chat_id, message_id)
    if not _local(ctx.request_context.request) or not _permitted(*scope):
        raise ToolError("Local stream not granted.")
    if chat_id <= 0 or is_chat_blocked(chat_id):
        raise ToolError("Chat unavailable.")
    try:
        client = get_client(account)
        entity = await resolve_entity(chat_id, client)
        if (
            not isinstance(entity, types.User)
            or entity.id != chat_id
            or is_chat_blocked(chat_id, entity)
        ):
            raise ToolError("Chat unavailable.")
        if not await runtime.private_chat_allows_download(client, entity):
            raise ToolError("Chat unavailable.")
        msg = await client.get_messages(entity, ids=message_id)
    except ToolError:
        raise
    except Exception as error:
        raise ToolError(log_and_format_error("prepare_media_stream", error)) from None
    if not _eligible(msg, chat_id):
        raise ToolError("Attachment unavailable.")
    doc = msg.document
    if not 0 <= offset < doc.size or offset % BLOCK:
        raise ToolError("Invalid stream offset.")
    return json.dumps(
        {
            "token": _issue_ticket(scope, client, entity, msg, offset),
            "size": doc.size,
            "fingerprint": hashlib.sha256(f"{doc.id}:{doc.size}".encode()).hexdigest(),
            "name": msg.file.name,
            "voice": bool(msg.voice),
            "block": BLOCK,
        },
        ensure_ascii=False,
    )


class _PartClient:
    """Reserve a slot at dispatch, including Telethon's retries and DC migrations."""

    def __init__(self, client, admit):
        self._client = client
        self._admit = admit

    def __getattr__(self, name):
        return getattr(self._client, name)

    def __call__(self, request):
        # A cross-DC download may also ask for the current DC configuration.
        return self._client(request)

    async def _call(self, sender, request):
        # A migration changes senders, while a server error retries on the same one.
        # Wrap only this call's sender, never the shared connection or its settings.
        dispatched = False

        async def send(rpc, **kwargs):
            nonlocal dispatched
            await self._admit(self._client, rpc)
            dispatched = True
            return await sender.send(rpc, **kwargs)

        try:
            return await self._client._call(SimpleNamespace(send=send), request)
        except (errors.FloodWaitError, errors.FloodPremiumWaitError) as error:
            # Telethon can reject a cached request before calling the sender.
            if dispatched:
                raise
            raise runtime._CachedFloodWait(error.seconds) from None


class _SequentialClient(_PartClient, DownloadMethods):
    """Bind Telethon's download helpers to a per-transfer dispatch wrapper.

    Delegating download_media to the underlying client would bind the inner
    iterators to that client and bypass admission. CDN redirects create a
    separate client, which needs the same wrapper.
    """

    async def download_media(self, *args, **kwargs):
        # Telethon closes the file on an aborted read, but the iterator also
        # owns a borrowed DC sender. Close all iterators, including redirects.
        async with AsyncExitStack() as self._downloads:
            return await super().download_media(*args, **kwargs)

    def _iter_download(self, *args, **kwargs):
        from telegram_mcp.media_transfer import _close_iterator

        iterator = super()._iter_download(*args, **kwargs)
        self._downloads.push_async_callback(_close_iterator, iterator)
        return iterator

    async def _get_cdn_client(self, redirect):
        client = await self._client._get_cdn_client(redirect)
        return _PartClient(client, self._admit)


def _part_wait(account, client, rpc):
    # Telethon checks this cache only on entry to _call. A sibling can receive
    # a short wait while we are queued, so recheck before reserving a slot.
    if rpc is not None:
        deadline = client._flood_waited_requests.get(rpc.CONSTRUCTOR_ID)
        if deadline and (remaining := deadline - time.time()) > 0:
            if remaining > client.flood_sleep_threshold:
                raise runtime._CachedFloodWait(math.ceil(remaining))
            return remaining
    return runtime.try_floodgate_budget_admission(account, "default")


def _check_download(scope):
    if not _permitted(*scope) or _stream_wait(scope[0]):
        raise IOError("Download no longer permitted.")


async def _ticket_allowed(client, entity, scope):
    try:
        return (
            entity.id == scope[1]
            and not is_chat_blocked(scope[1], entity)
            and await runtime.private_chat_allows_download(client, entity)
        )
    except FLOOD_WAIT_ERRORS as error:
        _record_account_flood("prepare_media_stream", scope[0], error.seconds, error=error)
        raise
    except Exception:
        return False


async def _body(client, entity, msg, offset, scope):
    account = scope[0]
    remaining = msg.document.size - offset
    first = True

    async def check_first_block():
        _check_download(scope)
        try:
            allowed = await _ticket_allowed(client, entity, scope)
        except FLOOD_WAIT_ERRORS:
            # The profile wait was recorded for this account. Do not let Telethon
            # handle it as a file RPC failure or retry the read.
            raise IOError("Telegram paused the download.") from None
        if not allowed:
            raise IOError("Download no longer permitted.")
        _check_download(scope)

    async def admit(transport=None, rpc=None):
        while True:
            if first:
                # Recheck after DC connection and after each budget wait.
                await check_first_block()
            else:
                _check_download(scope)
            # No await between reservation and the actual request.
            wait = _part_wait(account, transport, rpc)
            if not wait:
                return
            await asyncio.sleep(wait)

    async with _slots:
        await check_first_block()
        stream = client.iter_download(msg, offset=offset, request_size=BLOCK)
        try:
            # Telethon may connect to another DC or reach EOF without issuing a request.
            on_dispatch = isinstance(stream, RequestIter)
            if on_dispatch:
                stream.client = _PartClient(stream.client, admit)
            parts = aiter(stream)
            while remaining:
                if not on_dispatch:
                    await admit()
                data = await anext(parts, None)
                if data is None:
                    raise IOError("Incomplete Telegram download.")
                if not data or len(data) > remaining:
                    raise IOError("Invalid Telegram block.")
                if first:
                    # The first request itself can outlive permission to deliver it.
                    await check_first_block()
                    first = False
                remaining -= len(data)
                yield data
        except FLOOD_WAIT_ERRORS as error:
            # HTTP headers are already sent. Stop the stream and gate the next resume.
            _record_account_flood("prepare_media_stream", account, error.seconds, error=error)
            raise IOError("Telegram paused the download.") from None
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await stream.close()
                except AttributeError as error:
                    # Telethon may fail to acquire a cross-DC sender before setting this field.
                    if error.obj is not stream or error.name != "_sender":
                        raise


@mcp.custom_route("/media/stream", methods=["POST"])
async def local_media_stream(request: Request) -> Response:
    auth = request.headers.get("authorization", "")
    if not _local(request) or not auth.startswith("Bearer "):
        return Response(status_code=403)
    ticket = _tickets.pop(auth[7:], None)
    if not ticket or ticket[0] <= time.monotonic() or not _permitted(*ticket[1]):
        return Response(status_code=403)
    expires, scope, client, entity, msg, offset = ticket
    if wait := _stream_wait(scope[0]):
        return Response(status_code=429, headers={"Retry-After": str(math.ceil(wait))})
    # A one-use ticket can outlive the UserFull permission checked at prepare.
    try:
        if not await _ticket_allowed(client, entity, scope):
            return Response(status_code=403)
    except FLOOD_WAIT_ERRORS as error:
        delay = max(1, error.seconds, math.ceil(_stream_wait(scope[0]) or 0))
        return Response(status_code=429, headers={"Retry-After": str(delay)})
    if expires <= time.monotonic() or not _permitted(*scope):
        return Response(status_code=403)
    # A sibling may have received a flood wait while the profile RPC was in flight.
    if wait := _stream_wait(scope[0]):
        return Response(status_code=429, headers={"Retry-After": str(math.ceil(wait))})
    return StreamingResponse(
        _body(client, entity, msg, offset, scope),
        media_type="application/octet-stream",
        headers={"Content-Length": str(msg.document.size - offset), "Cache-Control": "no-store"},
    )
