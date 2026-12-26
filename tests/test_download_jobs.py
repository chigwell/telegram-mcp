import asyncio
import inspect
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from telethon import types

from telegram_mcp.tools import media

_start_media_download = inspect.unwrap(media.start_media_download)
_get_media_download = inspect.unwrap(media.get_media_download)


def _entity(entity_id=123):
    return types.Chat(
        id=entity_id,
        title="Group",
        photo=types.ChatPhotoEmpty(),
        participants_count=2,
        date=datetime.now(timezone.utc),
        version=1,
    )


def _media_message(size=4, media_id=444, message_id=7):
    now = datetime.now(timezone.utc) - timedelta(minutes=1)
    document = SimpleNamespace(id=media_id, size=size, mime_type="video/mp4")
    return SimpleNamespace(
        id=message_id,
        date=now,
        edit_date=None,
        media=SimpleNamespace(document=document),
        document=document,
        photo=None,
        file=SimpleNamespace(size=size),
        web_preview=None,
    )


async def _configure_media(monkeypatch, root, client):
    async def roots(ctx, tool_name):
        return [root], None

    async def resolve(chat_id, cl):
        assert chat_id == -123
        assert cl is client
        return _entity(123)

    monkeypatch.setattr(media, "_ensure_allowed_roots", roots)
    monkeypatch.setattr(media, "resolve_entity", resolve)
    monkeypatch.setattr(media, "get_client", lambda account=None: client)
    monkeypatch.setattr(media, "is_multi_mode", lambda: False)
    media._media_download_tasks.clear()
    media._media_job_locks.clear()
    media._media_download_semaphore = None
    media._media_download_semaphore_loop = None


@pytest.mark.asyncio
@pytest.mark.parametrize("protection", ["noforwards", "ttl_seconds"])
async def test_background_download_respects_telegram_media_protection(
    protection, tmp_path, monkeypatch
):
    message = _media_message()
    if protection == "noforwards":
        message.noforwards = True
    else:
        message.media.ttl_seconds = 10
    client = SimpleNamespace(get_messages=AsyncMock(return_value=message))
    await _configure_media(monkeypatch, tmp_path, client)

    result = json.loads(await _start_media_download(chat_id=-123, message_id=7))

    assert result["error"] == "media_save_restricted"
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_media_job_survives_request_cancel_deduplicates_and_reuses_file(
    tmp_path, monkeypatch
):
    message = _media_message()
    download_started = asyncio.Event()
    release_download = asyncio.Event()

    class Client:
        download_calls = 0

        async def get_messages(self, entity, *, ids):
            assert ids == message.id
            return message

        async def download_media(self, msg, *, file, progress_callback):
            self.download_calls += 1
            download_started.set()
            await release_download.wait()
            path = Path(f"{file}.mp4")
            path.write_bytes(b"data")
            progress_callback(4, 4)
            return str(path)

    client = Client()
    await _configure_media(monkeypatch, tmp_path, client)
    response_ready = asyncio.Event()

    async def requester():
        result = await _start_media_download(chat_id=-123, message_id=7)
        response_ready.set()
        await asyncio.Event().wait()
        return result

    request_task = asyncio.create_task(requester())
    await asyncio.wait_for(response_ready.wait(), timeout=1)
    await asyncio.wait_for(download_started.wait(), timeout=1)
    request_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request_task

    discovered = json.loads(await _get_media_download(chat_id=-123, message_id=7))
    assert discovered["found"] is True

    duplicate = json.loads(await _start_media_download(chat_id=-123, message_id=7))
    assert discovered["job_id"] == duplicate["job_id"]
    assert duplicate["reused"] is True
    assert duplicate["status"] in {"queued", "downloading"}
    assert client.download_calls == 1

    job_id = duplicate["job_id"]
    background = media._media_download_tasks[job_id]
    release_download.set()
    await asyncio.wait_for(background, timeout=1)

    completed = json.loads(await _get_media_download(job_id=job_id))
    assert completed["status"] == "downloaded"
    assert completed["bytes"] == 4
    assert Path(completed["file_path"]).read_bytes() == b"data"

    reused = json.loads(await _start_media_download(chat_id=-123, message_id=7))
    assert reused["status"] == "downloaded"
    assert reused["reused"] is True
    assert client.download_calls == 1


@pytest.mark.asyncio
async def test_media_jobs_limit_background_downloads_and_keep_third_queued(tmp_path, monkeypatch):
    media_messages = {
        message_id: _media_message(media_id=440 + message_id, message_id=message_id)
        for message_id in (1, 2, 3)
    }
    started = {message_id: asyncio.Event() for message_id in media_messages}
    release = {message_id: asyncio.Event() for message_id in media_messages}

    class Client:
        def __init__(self):
            self.active = 0
            self.max_active = 0

        async def get_messages(self, entity, *, ids):
            return media_messages[ids]

        async def download_media(self, msg, *, file, progress_callback):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            started[msg.id].set()
            try:
                await release[msg.id].wait()
                path = Path(f"{file}.bin")
                path.write_bytes(b"data")
                progress_callback(4, 4)
                return str(path)
            finally:
                self.active -= 1

    client = Client()
    await _configure_media(monkeypatch, tmp_path, client)

    first = json.loads(await _start_media_download(chat_id=-123, message_id=1))
    second = json.loads(await _start_media_download(chat_id=-123, message_id=2))
    third_result = {}
    third_response_ready = asyncio.Event()

    async def third_requester():
        third_result.update(json.loads(await _start_media_download(chat_id=-123, message_id=3)))
        third_response_ready.set()
        await asyncio.Event().wait()

    requester = asyncio.create_task(third_requester())
    await asyncio.wait_for(started[1].wait(), timeout=1)
    await asyncio.wait_for(started[2].wait(), timeout=1)
    await asyncio.wait_for(third_response_ready.wait(), timeout=1)

    assert started[3].is_set() is False
    assert client.max_active == 2
    third_status = json.loads(await _get_media_download(job_id=third_result["job_id"]))
    assert third_status["status"] == "queued"

    requester.cancel()
    with pytest.raises(asyncio.CancelledError):
        await requester
    assert third_result["job_id"] in media._media_download_tasks

    tasks = list(media._media_download_tasks.values())
    release[1].set()
    await asyncio.wait_for(started[3].wait(), timeout=1)
    assert client.max_active == 2

    release[2].set()
    release[3].set()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)

    for job in (first, second, third_result):
        status = json.loads(await _get_media_download(job_id=job["job_id"]))
        assert status["status"] == "downloaded"


@pytest.mark.asyncio
async def test_media_job_never_publishes_partial_file(tmp_path, monkeypatch):
    message = _media_message(size=4)

    class Client:
        async def get_messages(self, entity, *, ids):
            return message

        async def download_media(self, msg, *, file, progress_callback):
            path = Path(f"{file}.mp4")
            path.write_bytes(b"bad")
            return str(path)

    client = Client()
    await _configure_media(monkeypatch, tmp_path, client)
    started = json.loads(await _start_media_download(chat_id=-123, message_id=7))
    for _ in range(20):
        status = json.loads(await _get_media_download(job_id=started["job_id"]))
        if status["status"] == "blocked":
            break
        await asyncio.sleep(0)

    assert status["status"] == "blocked"
    assert status["error"]["code"] == "download_failed"
    published = [path for path in (tmp_path / "downloads").iterdir() if path.is_file()]
    assert published == []


@pytest.mark.asyncio
async def test_media_status_blocks_interrupted_or_unsafe_persisted_success(tmp_path, monkeypatch):
    class Client:
        pass

    client = Client()
    await _configure_media(monkeypatch, tmp_path, client)
    outside = tmp_path.parent / "outside-media.bin"
    outside.write_bytes(b"data")
    job_id = "c" * 32
    job = {
        "job_id": job_id,
        "account_key": "default",
        "chat_id": -123,
        "message_id": 7,
        "media_revision": "r",
        "status": "downloaded",
        "file_path": str(outside),
        "bytes": 4,
        "declared_bytes": 4,
        "error": None,
        "created_at": "2026-09-11T00:00:00+00:00",
        "started_at": None,
        "completed_at": "2026-09-11T00:01:00+00:00",
        "updated_at": "2026-09-11T00:01:00+00:00",
        "attempt": 1,
    }
    media._save_media_job(tmp_path, job)

    unsafe = json.loads(await _get_media_download(job_id=job_id))
    assert unsafe["status"] == "blocked"
    assert unsafe["error"]["code"] == "invalid_final_file"

    job["status"] = "downloading"
    job["error"] = None
    media._save_media_job(tmp_path, job)
    interrupted = json.loads(await _get_media_download(job_id=job_id))
    assert interrupted["status"] == "blocked"
    assert interrupted["error"]["code"] == "interrupted_by_restart"


@pytest.mark.asyncio
async def test_media_status_by_source_has_distinct_not_found_state(tmp_path, monkeypatch):
    class Client:
        pass

    await _configure_media(monkeypatch, tmp_path, Client())

    result = json.loads(await _get_media_download(chat_id=-123, message_id=7))

    assert result == {
        "found": False,
        "status": "not_found",
        "job_id": None,
        "chat_id": -123,
        "message_id": 7,
    }


@pytest.mark.asyncio
async def test_media_status_by_source_fails_closed_on_corrupt_state(tmp_path, monkeypatch):
    class Client:
        pass

    await _configure_media(monkeypatch, tmp_path, Client())
    store = media._media_job_store(tmp_path)
    (store / ("d" * 32 + ".json")).write_text("{broken", encoding="utf-8")

    result = json.loads(await _get_media_download(chat_id=-123, message_id=7))

    assert result == {
        "found": None,
        "status": "lookup_failed",
        "error": "media_job_state_corrupt",
    }


def test_download_tools_are_registered_with_expected_annotations():
    registered = {tool.name: tool for tool in media.mcp._tool_manager.list_tools()}

    assert registered["get_media_download"].annotations.readOnlyHint is True
    start = registered["start_media_download"].annotations
    assert start.destructiveHint is True
    assert start.idempotentHint is True


@pytest.mark.asyncio
async def test_media_jobs_use_authorized_server_root_without_http_roots_wait(
    tmp_path, monkeypatch
):
    class Context:
        @property
        def session(self):
            raise AssertionError("stateless HTTP roots request must be skipped")

    monkeypatch.setattr(media._runtime, "SERVER_ALLOWED_ROOTS", [tmp_path])
    monkeypatch.setenv("TELEGRAM_SERVER_ROOTS_ONLY", "1")

    result = json.loads(await _get_media_download(job_id="0" * 32, ctx=Context()))

    assert result["status"] == "not_found"


@pytest.mark.asyncio
async def test_job_status_does_not_cross_account_boundaries(monkeypatch, tmp_path):
    await _configure_media(monkeypatch, tmp_path, object())
    key = "a" * 32
    media._save_media_job(tmp_path, {"job_id": key, "account_key": "work", "status": "queued"})
    result = json.loads(await _get_media_download(job_id=key, account="personal"))
    assert result["found"] is False


@pytest.mark.asyncio
async def test_job_status_rejects_symlinked_state(monkeypatch, tmp_path):
    await _configure_media(monkeypatch, tmp_path, object())
    key = "b" * 32
    outside = tmp_path.parent / "other-job.json"
    outside.write_text(json.dumps({"job_id": key, "account_key": "default", "status": "queued"}))
    media._media_job_path(tmp_path, key).symlink_to(outside)
    result = json.loads(await _get_media_download(job_id=key))
    assert result["status"] == "lookup_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag", ["noforwards_my_enabled", "noforwards_peer_enabled", "wrong_profile"]
)
@pytest.mark.parametrize("reuse", [False, True])
async def test_private_chat_protection_before_download_or_reuse(
    tmp_path, monkeypatch, flag, reuse
):
    from telethon import functions

    user = types.User(id=123, first_name="Alex")
    profile = SimpleNamespace(
        id=user.id, noforwards_my_enabled=False, noforwards_peer_enabled=False
    )
    client = AsyncMock(return_value=SimpleNamespace(full_user=profile))
    client.get_messages.return_value = _media_message()

    async def download(message, *, file, progress_callback):
        path = Path(f"{file}.mp4")
        path.write_bytes(b"data")
        return str(path)

    client.download_media.side_effect = download
    await _configure_media(monkeypatch, tmp_path, client)
    monkeypatch.setattr(media, "resolve_entity", AsyncMock(return_value=user))
    if reuse:
        first = json.loads(await _start_media_download(chat_id=user.id, message_id=7))
        if task := media._media_download_tasks.get(first["job_id"]):
            await task
        status = json.loads(await _get_media_download(job_id=first["job_id"]))
        assert status["status"] == "downloaded"
        assert Path(status["file_path"]).read_bytes() == b"data"

    before = client.await_count
    if flag == "wrong_profile":
        profile.id = 456
    else:
        setattr(profile, flag, True)
    result = json.loads(await _start_media_download(chat_id=user.id, message_id=7))

    assert result.get("error") == "media_save_restricted"
    assert "file_path" not in result
    assert client.await_count == before + 1
    request = client.await_args.args[0]
    assert isinstance(request, functions.users.GetFullUserRequest)
    assert request.id is user
    assert client.get_messages.await_count == client.download_media.await_count == int(reuse)
    if not reuse:
        assert not list(tmp_path.iterdir())


async def _call_download_tool(tool, **kwargs):
    content, structured = await media.mcp.call_tool(tool, kwargs)
    assert content[0].text == structured["result"]
    return json.loads(structured["result"])


@pytest_asyncio.fixture
async def private_download(tmp_path, monkeypatch):
    user = types.User(id=123)
    profile = types.UserFull(
        id=user.id,
        settings=types.PeerSettings(),
        notify_settings=types.PeerNotifySettings(),
        common_chats_count=0,
    )
    client = AsyncMock(return_value=types.users.UserFull(profile, [], [user]))
    client.get_messages.return_value = _media_message()
    staged, release = asyncio.Event(), asyncio.Event()
    release.set()

    async def download(message, *, file, progress_callback):
        path = Path(f"{file}.bin")
        path.write_bytes(b"data")
        staged.set()
        await release.wait()
        return str(path)

    client.download_media.side_effect = download
    await _configure_media(monkeypatch, tmp_path, client)
    monkeypatch.setattr(media, "resolve_entity", AsyncMock(return_value=user))

    async def start():
        return await _call_download_tool("start_media_download", chat_id=user.id, message_id=7)

    return SimpleNamespace(
        client=client, profile=profile, staged=staged, release=release, start=start
    )


def _deny_private_download(case, reason):
    from telethon import errors

    if reason == "rpc":
        case.client.side_effect = errors.RPCError(request=None, message="private detail", code=400)
    elif reason == "wrong_profile":
        case.profile.id = 456
    else:
        setattr(case.profile, reason, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["queued", "staged"])
@pytest.mark.parametrize(
    "reason",
    ["noforwards_my_enabled", "noforwards_peer_enabled", "rpc", "wrong_profile", "cancel"],
)
async def test_private_download_revocation_blocks_publication(
    private_download, tmp_path, phase, reason
):
    case = private_download
    slots = media._get_media_download_semaphore()
    if phase == "queued":
        for _ in range(media.MEDIA_DOWNLOAD_CONCURRENCY):
            await slots.acquire()
    else:
        case.release.clear()
    job = await case.start()
    task = media._media_download_tasks[job["job_id"]]
    if phase == "staged":
        await asyncio.wait_for(case.staged.wait(), 2)
    else:
        await asyncio.sleep(0)
        case.client.download_media.assert_not_awaited()
    if reason == "cancel":
        task.cancel()
    else:
        _deny_private_download(case, reason)
    case.release.set()
    if phase == "queued":
        for _ in range(media.MEDIA_DOWNLOAD_CONCURRENCY):
            slots.release()
    if reason == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await asyncio.wait_for(task, 2)
    saved = media._load_media_job(tmp_path, job["job_id"])
    assert saved["status"] == "blocked" and not saved["file_path"]
    assert case.client.download_media.await_count == int(phase == "staged")
    assert not list((tmp_path / "downloads").glob("*.bin"))
    assert not list((tmp_path / "downloads").glob(".telegram-mcp-job-*"))
    assert not slots.locked()
    assert job["job_id"] not in media._media_download_tasks
    if reason == "cancel":
        assert saved["error"]["code"] == "interrupted"


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["job_id", "source", "reuse"])
@pytest.mark.parametrize(
    "reason", ["noforwards_my_enabled", "noforwards_peer_enabled", "rpc", "wrong_profile"]
)
async def test_private_completed_file_requires_current_permission(private_download, entry, reason):
    case = private_download
    job = await case.start()
    if task := media._media_download_tasks.get(job["job_id"]):
        await task
    query = {"job_id": job["job_id"]} if entry == "job_id" else {"chat_id": 123, "message_id": 7}
    completed = await _call_download_tool("get_media_download", **query)
    assert Path(completed["file_path"]).read_bytes() == b"data"
    assert (await case.start())["reused"]
    if entry == "reuse":
        message = case.client.get_messages.return_value

        async def change_during_lookup(*args, **kwargs):
            _deny_private_download(case, reason)
            return message

        case.client.get_messages.side_effect = change_during_lookup
        result = await case.start()
    else:
        _deny_private_download(case, reason)
        result = await _call_download_tool("get_media_download", **query)
    assert result.get("error")
    assert not result.get("file") and not result.get("file_path")
    assert "private detail" not in str(result)
    case.client.download_media.assert_awaited_once()


@pytest.mark.asyncio
async def test_private_active_job_cannot_be_reused_after_revocation(private_download):
    case = private_download
    case.release.clear()
    job = await case.start()
    task = media._media_download_tasks[job["job_id"]]
    await asyncio.wait_for(case.staged.wait(), 2)
    try:
        message = case.client.get_messages.return_value

        async def revoke(*args, **kwargs):
            case.profile.noforwards_peer_enabled = True
            return message

        case.client.get_messages.side_effect = revoke
        assert await case.start() == {"error": "media_save_restricted"}
    finally:
        case.release.set()
        await task


@pytest.mark.asyncio
async def test_private_job_cancelled_before_first_step(private_download, tmp_path):
    job = await private_download.start()
    task = media._media_download_tasks[job["job_id"]]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    record = media._load_media_job(tmp_path, job["job_id"])
    assert record["status"] == "blocked" and record["error"]["code"] == "interrupted"
    private_download.client.download_media.assert_not_awaited()


@pytest.mark.asyncio
async def test_status_refresh_does_not_overwrite_a_newer_attempt(
    private_download, tmp_path, monkeypatch
):
    case = private_download
    monkeypatch.setattr(media, "time", SimpleNamespace(time=lambda: 100))
    first = await case.start()
    key = first["job_id"]
    if task := media._media_download_tasks.get(key):
        await task
    old = media._load_media_job(tmp_path, key)
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause_first_profile(request):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return case.client.return_value

    case.client.side_effect = pause_first_profile
    poll = asyncio.create_task(_call_download_tool("get_media_download", job_id=key))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        Path(old["file_path"]).unlink()
        monkeypatch.setattr(media, "time", SimpleNamespace(time=lambda: 101))
        retry = await case.start()
        assert retry["attempt"] == 2 and retry["job_id"] == key
        if task := media._media_download_tasks.get(key):
            await task
    finally:
        release.set()
    result = await poll
    current = media._load_media_job(tmp_path, key)
    assert current["attempt"] == 2 and current["status"] == "downloaded"
    assert result["file_path"] == current["file_path"] != old["file_path"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["allowed", "revoke", "flood", "rpc", "late_reader"])
async def test_private_stripes_check_after_waiting_for_part_slots(
    private_download, tmp_path, monkeypatch, mode
):
    from telethon import TelegramClient, errors
    from telethon.sessions import MemorySession
    from telegram_mcp import media_transfer as transfer

    case = private_download
    payload = b"x" * transfer.PARALLEL_MIN_BYTES
    message = _media_message(size=len(payload))
    message.document = message.media.document = types.Document(
        id=444,
        access_hash=1,
        file_reference=b"ref",
        date=message.date,
        mime_type="video/mp4",
        size=len(payload),
        dc_id=2,
        attributes=[],
    )
    case.client.get_messages.return_value = message
    transport = TelegramClient(MemorySession(), 12345, "dummy_hash")
    transport.session.set_dc(2, "127.0.0.1", 443)
    case.client.iter_download = transport.iter_download
    case.client.flood_sleep_threshold = 0
    queued = asyncio.Event()
    waiting = 0

    class Slots(asyncio.Semaphore):
        async def acquire(self):
            nonlocal waiting
            waiting += 1
            if waiting == transfer.PARALLEL_WORKERS:
                queued.set()
            return await super().acquire()

    slots = Slots(0)
    monkeypatch.setattr(transfer, "_part_slots", lambda: slots)

    async def send(rpc, **kwargs):
        if mode == "late_reader":
            case.profile.noforwards_peer_enabled = True
        return SimpleNamespace(bytes=payload[rpc.offset : rpc.offset + rpc.limit])

    transport._sender.send = AsyncMock(side_effect=send)
    job = await case.start()
    task = media._media_download_tasks[job["job_id"]]
    await asyncio.wait_for(queued.wait(), 2)
    before = case.client.await_count
    if mode == "revoke":
        case.profile.noforwards_my_enabled = True
    elif mode == "flood":
        case.client.side_effect = errors.FloodWaitError(request=None, capture=30)
    elif mode == "rpc":
        _deny_private_download(case, "rpc")
    for _ in range(1 if mode == "late_reader" else transfer.PARALLEL_WORKERS):
        slots.release()
    await asyncio.wait_for(task, 2)
    saved = media._load_media_job(tmp_path, job["job_id"])
    assert not list((tmp_path / "downloads").glob(".telegram-mcp-job-*"))
    if mode == "allowed":
        assert transport._sender.send.await_count == transfer.PARALLEL_WORKERS
        assert Path(saved["file_path"]).read_bytes() == payload
        # One shared dispatch check and one final publication check.
        assert case.client.await_count == before + 2
    else:
        assert transport._sender.send.await_count == int(mode == "late_reader")
        assert saved["status"] == "blocked" and not saved["file_path"]
        assert not list((tmp_path / "downloads").glob("*.mp4"))
        if mode == "flood":
            assert saved["error"]["code"] == "flood_wait"
            assert not transport._flood_waited_requests
