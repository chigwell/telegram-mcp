from datetime import datetime, timedelta, timezone

import pytest

from telegram_mcp import runtime
from telegram_mcp.tools import media


class _DummyClient:
    def __init__(self):
        self.sent = None
        self.schedule = None

    async def send_file(
        self, entity, file_paths, caption=None, reply_to=None, schedule=None, silent=False
    ):
        self.sent = {
            "entity": entity,
            "file_paths": file_paths,
            "caption": caption,
            "reply_to": reply_to,
            "silent": silent,
        }
        self.schedule = schedule
        return []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["send_album", "send_file"])
async def test_album_mode_sends_multiple_files_as_one_media_group(
    tmp_path, monkeypatch, tool_name
):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    first = root / "one.png"
    second = root / "two.png"
    first.write_bytes(b"png-one")
    second.write_bytes(b"png-two")

    client = _DummyClient()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])
    monkeypatch.setattr(media, "clients", {"default": client})
    monkeypatch.setattr(media, "get_client", lambda account=None: client)

    async def _resolve_entity(chat_id, cl):
        assert chat_id == "AgenticAIChat"
        assert cl is client
        return "entity:AgenticAIChat"

    monkeypatch.setattr(media, "resolve_entity", _resolve_entity)

    tool = getattr(media, tool_name)
    result = await tool(
        "AgenticAIChat",
        ["one.png", str(second)],
        caption="pick one",
    )

    assert result == "Album sent to chat AgenticAIChat with 2 files."
    assert client.sent == {
        "entity": "entity:AgenticAIChat",
        "file_paths": [str(first), str(second)],
        "caption": "pick one",
        "reply_to": None,
        "silent": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["send_album", "send_file"])
async def test_album_mode_passes_topic_id_as_reply_to(tmp_path, monkeypatch, tool_name):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    first = root / "one.png"
    second = root / "two.png"
    first.write_bytes(b"png-one")
    second.write_bytes(b"png-two")

    client = _DummyClient()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])
    monkeypatch.setattr(media, "clients", {"default": client})
    monkeypatch.setattr(media, "get_client", lambda account=None: client)

    async def _resolve_entity(chat_id, cl):
        return "entity:forum"

    monkeypatch.setattr(media, "resolve_entity", _resolve_entity)

    tool = getattr(media, tool_name)
    result = await tool(
        "ForumChat",
        ["one.png", str(second)],
        caption="topic post",
        topic_id=777,
    )

    assert result == "Album sent to chat ForumChat with 2 files."
    assert client.sent["reply_to"] == 777
    assert client.sent["silent"] is False


@pytest.mark.asyncio
async def test_send_file_passes_topic_id_as_reply_to(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    path = root / "doc.pdf"
    path.write_bytes(b"%PDF")

    client = _DummyClient()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])
    monkeypatch.setattr(media, "clients", {"default": client})
    monkeypatch.setattr(media, "get_client", lambda account=None: client)

    async def _resolve_entity(chat_id, cl):
        return "entity:forum"

    monkeypatch.setattr(media, "resolve_entity", _resolve_entity)

    result = await media.send_file("ForumChat", "doc.pdf", caption="hello", topic_id=42)

    assert result == f"File sent to chat ForumChat from {path}."
    assert client.sent == {
        "entity": "entity:forum",
        "file_paths": str(path),
        "caption": "hello",
        "reply_to": 42,
        "silent": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("file_paths", "expected"),
    [
        ("not-a-list", "file_paths must be a list of file paths."),
        (["one.png"], "Albums must contain between 2 and 10 files."),
        ([f"{index}.png" for index in range(11)], "Albums must contain between 2 and 10 files."),
    ],
)
async def test_send_album_validates_album_file_count(file_paths, expected, monkeypatch):
    monkeypatch.setattr(media, "clients", {"default": _DummyClient()})

    result = await media.send_album("AgenticAIChat", file_paths)

    assert result == expected


@pytest.mark.asyncio
async def test_send_album_reuses_readable_path_security(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    outside = (tmp_path / "outside").resolve()
    root.mkdir()
    outside.mkdir()
    (root / "one.png").write_bytes(b"png-one")
    outside_file = outside / "two.png"
    outside_file.write_bytes(b"png-two")

    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])
    monkeypatch.setattr(media, "clients", {"default": _DummyClient()})

    result = await media.send_album("AgenticAIChat", ["one.png", str(outside_file)])

    assert result == "Path is outside allowed roots."


@pytest.mark.asyncio
async def test_send_file_schedules_when_schedule_date_given(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    path = root / "poster.png"
    path.write_bytes(b"png")

    client = _DummyClient()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])
    monkeypatch.setattr(media, "clients", {"default": client})
    monkeypatch.setattr(media, "get_client", lambda account=None: client)

    async def _resolve_entity(chat_id, cl):
        return "entity:channel"

    monkeypatch.setattr(media, "resolve_entity", _resolve_entity)

    when = datetime.now(timezone.utc) + timedelta(hours=1)
    result = await media.send_file(
        "Channel", "poster.png", caption="later", schedule_date=when.isoformat()
    )

    assert result == f"File from {path} scheduled for {when.isoformat()} in chat Channel."
    assert client.schedule == when
    assert client.sent["silent"] is False


@pytest.mark.asyncio
async def test_send_album_schedules_when_schedule_date_given(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    (root / "one.png").write_bytes(b"png-one")
    (root / "two.png").write_bytes(b"png-two")

    client = _DummyClient()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])
    monkeypatch.setattr(media, "clients", {"default": client})
    monkeypatch.setattr(media, "get_client", lambda account=None: client)

    async def _resolve_entity(chat_id, cl):
        return "entity:channel"

    monkeypatch.setattr(media, "resolve_entity", _resolve_entity)

    when = datetime.now(timezone.utc) + timedelta(days=2)
    result = await media.send_album(
        "Channel", ["one.png", "two.png"], schedule_date=int(when.timestamp())
    )

    assert result.startswith("Album of 2 files scheduled for ")
    assert client.schedule == datetime.fromtimestamp(int(when.timestamp()), tz=timezone.utc)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "file_paths"),
    [
        ("send_file", "one.png"),
        ("send_file", ["one.png", "two.png"]),
        ("send_album", ["one.png", "two.png"]),
    ],
)
async def test_send_tools_pass_silent_to_telethon(tmp_path, monkeypatch, tool_name, file_paths):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    (root / "one.png").write_bytes(b"png-one")
    (root / "two.png").write_bytes(b"png-two")

    client = _DummyClient()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])
    monkeypatch.setattr(media, "clients", {"default": client})
    monkeypatch.setattr(media, "get_client", lambda account=None: client)

    async def _resolve_entity(chat_id, cl):
        return "entity:chat"

    monkeypatch.setattr(media, "resolve_entity", _resolve_entity)

    result = await getattr(media, tool_name)("Chat", file_paths, silent=True)

    assert "sent to chat Chat" in result
    assert client.sent["silent"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["send_album", "send_file"])
async def test_schedule_date_in_the_past_is_rejected(tmp_path, monkeypatch, tool_name):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    (root / "one.png").write_bytes(b"png-one")
    (root / "two.png").write_bytes(b"png-two")

    client = _DummyClient()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])
    monkeypatch.setattr(media, "clients", {"default": client})
    monkeypatch.setattr(media, "get_client", lambda account=None: client)

    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    tool = getattr(media, tool_name)
    result = await tool("Channel", ["one.png", "two.png"], schedule_date=past)

    assert result.startswith("schedule_date must be in the future")
    assert client.sent is None


@pytest.mark.asyncio
async def test_send_file_can_deliver_large_document_to_resolved_peer(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    archive = tmp_path / "site.tar.gz"
    with archive.open("wb") as stream:
        stream.truncate(52 * 1024 * 1024)

    peer = object()
    uploaded = object()
    client = _DummyClient()
    client.upload_file = AsyncMock(return_value=uploaded)

    async def send_file(entity, file_handle, **kwargs):
        if entity is not peer or file_handle is not uploaded:
            raise ValueError("Telegram requires the resolved peer and uploaded document")
        client.sent = kwargs

    client.send_file = send_file
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [tmp_path])
    monkeypatch.setattr(media, "get_client", lambda account=None: client)
    monkeypatch.setattr(media, "resolve_entity", AsyncMock(return_value=object()))
    monkeypatch.setattr(media, "resolve_input_entity", AsyncMock(return_value=peer))

    result = await media.send_file("me", str(archive), caption="site", force_document=True)

    assert result.startswith("File sent to chat")
    assert client.sent["caption"] == "site"
    assert client.sent["force_document"] is True
