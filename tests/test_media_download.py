import hashlib
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient, types

from telegram_mcp.tools import media

_download_media = inspect.unwrap(media.download_media)


async def _call_download(monkeypatch, target, client, message, *, entity="entity", **options):
    monkeypatch.setattr(media, "get_client", lambda account=None: client)

    async def _resolve_entity(chat_id, cl):
        assert cl is client
        return entity

    async def _resolve_path(**kwargs):
        raw_path = kwargs["raw_path"]
        return (Path(raw_path).resolve() if raw_path else target), None

    async def _allowed_roots(ctx, tool_name):
        return [target.parent], None

    monkeypatch.setattr(media, "resolve_entity", _resolve_entity)
    monkeypatch.setattr(media, "_resolve_writable_file_path", _resolve_path)
    monkeypatch.setattr(media, "_ensure_allowed_roots", _allowed_roots)
    return await _download_media(123, message.id, file_path=str(target), **options)


async def _call_default_download(monkeypatch, root, client, message):
    monkeypatch.setattr(media, "get_client", lambda account=None: client)

    async def _resolve_entity(chat_id, cl):
        assert cl is client
        return "entity"

    async def _resolve_path(**kwargs):
        raw_path = kwargs["raw_path"]
        if raw_path:
            return Path(raw_path).resolve(), None
        downloads = root / "downloads"
        downloads.mkdir(exist_ok=True)
        return (downloads / kwargs["default_filename"]).resolve(), None

    monkeypatch.setattr(media, "resolve_entity", _resolve_entity)
    monkeypatch.setattr(media, "_resolve_writable_file_path", _resolve_path)
    return await _download_media(123, message.id)


def _message(size):
    return SimpleNamespace(id=7, media=object(), file=SimpleNamespace(size=size))


def _document(size, filename):
    return types.Document(
        id=1234,
        access_hash=1,
        file_reference=b"",
        date=None,
        mime_type="application/pdf",
        size=size,
        dc_id=1,
        attributes=[types.DocumentAttributeFilename(filename)],
    )


class _Client:
    def __init__(self, message, download):
        self.message = message
        self._download = download
        self.download_calls = 0

    async def get_messages(self, entity, ids):
        assert entity == "entity"
        assert ids == self.message.id
        return self.message

    async def download_media(self, message, file, **kwargs):
        self.download_calls += 1
        return await self._download(Path(file), kwargs)


@pytest.mark.asyncio
async def test_default_download_paths_do_not_collide_when_time_is_frozen(tmp_path, monkeypatch):
    message = _message(size=3)
    payloads = iter((b"one", b"two"))

    async def successful_download(file, kwargs):
        downloaded = Path(f"{file}.webp")
        downloaded.write_bytes(next(payloads))
        return str(downloaded)

    client = _Client(message, successful_download)
    monkeypatch.setattr(media.time, "time", lambda: 1_700_000_000)

    first = await _call_default_download(monkeypatch, tmp_path, client, message)
    second = await _call_default_download(monkeypatch, tmp_path, client, message)

    prefix = "Media downloaded to "
    first_path = Path(first.removeprefix(prefix).removesuffix("."))
    second_path = Path(second.removeprefix(prefix).removesuffix("."))
    assert first_path != second_path
    assert first_path.read_bytes() == b"one"
    assert second_path.read_bytes() == b"two"


@pytest.mark.asyncio
async def test_download_media_rejects_declared_oversize_before_transfer(tmp_path, monkeypatch):
    target = tmp_path / "large.bin"
    message = _message(size=5)

    async def fail_download(file, kwargs):
        raise AssertionError("download must not start")

    client = _Client(message, fail_download)
    monkeypatch.setitem(media.MAX_FILE_BYTES, "download_media", 4)

    result = await _call_download(monkeypatch, target, client, message)

    assert "too large" in result.lower()
    assert client.download_calls == 0
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_download_media_aborts_in_progress_oversize_and_cleans_staging(
    tmp_path, monkeypatch
):
    target = tmp_path / "bounded.bin"
    message = _message(size=None)

    async def oversized_download(file, kwargs):
        partial = Path(f"{file}.bin")
        partial.write_bytes(b"12345")
        kwargs["progress_callback"](5, 10)
        return str(partial)

    client = _Client(message, oversized_download)
    monkeypatch.setitem(media.MAX_FILE_BYTES, "download_media", 4)

    result = await _call_download(monkeypatch, target, client, message)

    assert "too large" in result.lower()
    assert client.download_calls == 1
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_download_media_verifies_final_size_and_cleans_staging(tmp_path, monkeypatch):
    target = tmp_path / "stale-size.bin"
    message = _message(size=4)

    async def oversized_download(file, kwargs):
        downloaded = Path(f"{file}.bin")
        downloaded.write_bytes(b"12345")
        return str(downloaded)

    client = _Client(message, oversized_download)
    monkeypatch.setitem(media.MAX_FILE_BYTES, "download_media", 4)

    result = await _call_download(monkeypatch, target, client, message)

    assert "too large" in result.lower()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_download_media_cleans_extension_appended_file_after_false_return(
    tmp_path, monkeypatch
):
    target = tmp_path / "missing.bin"
    message = _message(size=3)

    async def failed_download(file, kwargs):
        Path(f"{file}.part").write_bytes(b"123")
        return None

    client = _Client(message, failed_download)
    monkeypatch.setitem(media.MAX_FILE_BYTES, "download_media", 4)

    result = await _call_download(monkeypatch, target, client, message)

    assert "download failed" in result.lower()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_download_media_cleans_extension_appended_file_after_exception(
    tmp_path, monkeypatch
):
    target = tmp_path / "broken.bin"
    message = _message(size=3)

    async def failed_download(file, kwargs):
        Path(f"{file}.part").write_bytes(b"123")
        raise RuntimeError("network failed")

    client = _Client(message, failed_download)
    monkeypatch.setitem(media.MAX_FILE_BYTES, "download_media", 4)

    result = await _call_download(monkeypatch, target, client, message)

    assert "error occurred" in result.lower()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_download_media_stages_atomically_and_preserves_detected_extension(
    tmp_path, monkeypatch
):
    requested = tmp_path / "photo.jpg"
    final_path = tmp_path / "photo.webp"
    final_path.write_bytes(b"old")
    message = _message(size=3)

    async def successful_download(file, kwargs):
        assert file != requested.with_suffix("")
        assert file.is_relative_to(tmp_path)
        assert final_path.read_bytes() == b"old"
        kwargs["progress_callback"](3, 3)
        downloaded = Path(f"{file}.webp")
        downloaded.write_bytes(b"new")
        assert final_path.read_bytes() == b"old"
        return str(downloaded)

    client = _Client(message, successful_download)
    monkeypatch.setitem(media.MAX_FILE_BYTES, "download_media", 4)

    result = await _call_download(monkeypatch, requested, client, message)

    assert result == f"Media downloaded to {final_path.resolve()}."
    assert final_path.read_bytes() == b"new"
    assert list(tmp_path.iterdir()) == [final_path]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "requested, detected, saved",
    [
        ("report v1.2.pdf", ".pdf", "report v1.2.pdf"),
        ("photo 2026.12.27.jpg", ".webp", "photo 2026.12.27.webp"),
        ("backup.tar.gz", "", "backup.tar.gz"),
        ("notes v1.2", ".pdf", "notes v1.2.pdf"),
        ("Letter to Dr. Smith", ".pdf", "Letter to Dr. Smith.pdf"),
        ("clip", ".mp4", "clip.mp4"),
        ("song.ogg", ".mp3", "song.mp3"),
        ("archive.zip", ".7z", "archive.7z"),
        ("archive.7z", ".zip", "archive.zip"),
    ],
)
async def test_download_media_keeps_dots_that_are_part_of_the_name(
    tmp_path, monkeypatch, requested, detected, saved
):
    message = _message(size=3)

    async def download(file, kwargs):
        # Telethon's own rule: it adds an extension only to a name that has none.
        path = Path(TelegramClient._get_proper_filename(str(file), "document", detected))
        path.write_bytes(b"new")
        return str(path)

    client = _Client(message, download)
    result = await _call_download(monkeypatch, tmp_path / requested, client, message)

    assert result == f"Media downloaded to {(tmp_path / saved).resolve()}."
    assert [path.name for path in tmp_path.iterdir()] == [saved]


@pytest.mark.asyncio
@pytest.mark.parametrize("rich", [False, True])
async def test_download_media_can_report_original_name_size_and_hash(tmp_path, monkeypatch, rich):
    target = tmp_path / "saved.pdf"
    payload = b"original file bytes"
    original_name = "Résumé.pdf"
    document = _document(len(payload), original_name)
    if rich:
        message = SimpleNamespace(
            id=7,
            media=None,
            rich_message=SimpleNamespace(
                blocks=[SimpleNamespace(video_id=document.id)], documents=[document]
            ),
        )
    else:
        message = SimpleNamespace(id=7, media=types.MessageMediaDocument(document=document))

    async def download(file, kwargs):
        path = file.with_suffix(".pdf")
        path.write_bytes(payload)
        return str(path)

    monkeypatch.delenv("TELEGRAM_MEDIA_BASE_URL", raising=False)
    client = _Client(message, download)
    result = await _call_download(monkeypatch, target, client, message, include_metadata=True)

    assert json.loads(result) == {
        "path": str(target.resolve()),
        "original_filename": original_name,
        "size_bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    assert target.read_bytes() == payload
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.asyncio
async def test_metadata_download_rejects_incomplete_document_without_replacing_target(
    tmp_path, monkeypatch
):
    target = tmp_path / "saved.pdf"
    target.write_bytes(b"existing file")
    document = _document(10, "example.pdf")
    message = SimpleNamespace(id=7, media=types.MessageMediaDocument(document=document))

    async def download(file, kwargs):
        path = file.with_suffix(".pdf")
        path.write_bytes(b"short")
        return str(path)

    client = _Client(message, download)
    result = await _call_download(monkeypatch, target, client, message, include_metadata=True)

    assert "size differs" in result
    assert target.read_bytes() == b"existing file"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.asyncio
async def test_download_media_refuses_protected_chat_before_requesting_message(
    tmp_path, monkeypatch
):
    target = tmp_path / "saved.pdf"
    message = _message(size=3)
    client = SimpleNamespace(get_messages=AsyncMock(), download_media=AsyncMock())
    chat = SimpleNamespace(noforwards=True)

    result = await _call_download(monkeypatch, target, client, message, entity=chat)

    assert result == "Saving media from this Telegram chat is restricted."
    client.get_messages.assert_not_awaited()
    client.download_media.assert_not_awaited()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        pytest.param(
            SimpleNamespace(id=7, media=object(), noforwards=True), id="protected-message"
        ),
        pytest.param(
            SimpleNamespace(
                id=7,
                media=None,
                noforwards=True,
                rich_message=SimpleNamespace(
                    blocks=[SimpleNamespace(video_id=1234)],
                    documents=[_document(3, "example.pdf")],
                ),
            ),
            id="protected-formatted-post",
        ),
        pytest.param(
            SimpleNamespace(id=7, media=types.MessageMediaPhoto(ttl_seconds=10)),
            id="expiring-photo",
        ),
        pytest.param(
            SimpleNamespace(
                id=7,
                media=types.MessageMediaDocument(
                    document=_document(3, "example.pdf"), ttl_seconds=2**31 - 1
                ),
            ),
            id="view-once-document",
        ),
    ],
)
async def test_download_media_refuses_protected_and_ephemeral_attachments(
    tmp_path, monkeypatch, message
):
    target = tmp_path / "saved.pdf"
    target.write_bytes(b"existing")
    client = SimpleNamespace(
        get_messages=AsyncMock(return_value=message), download_media=AsyncMock()
    )

    result = await _call_download(monkeypatch, target, client, message, include_metadata=True)

    assert result == "Saving this Telegram attachment is restricted."
    client.download_media.assert_not_awaited()
    assert target.read_bytes() == b"existing"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.asyncio
async def test_download_media_allows_document_with_self_destruction_disabled(
    tmp_path, monkeypatch
):
    target = tmp_path / "saved.pdf"
    message = SimpleNamespace(
        id=7,
        media=types.MessageMediaDocument(document=_document(3, "example.pdf"), ttl_seconds=0),
    )

    async def download(file, kwargs):
        path = file.with_suffix(".pdf")
        path.write_bytes(b"pdf")
        return str(path)

    client = _Client(message, download)
    monkeypatch.delenv("TELEGRAM_MEDIA_BASE_URL", raising=False)
    result = await _call_download(monkeypatch, target, client, message)

    assert result == f"Media downloaded to {target.resolve()}."
    assert target.read_bytes() == b"pdf"
