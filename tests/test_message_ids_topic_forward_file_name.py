"""get_messages(message_ids), forward_messages(topic_id) and send_file(file_name)."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from telethon.tl import functions, types

from telegram_mcp import runtime
from telegram_mcp.tools import media, messages

# --- get_messages(message_ids=...) -------------------------------------------------


class _ReadClient:
    def __init__(self, existing):
        self.existing = set(existing)
        self.calls = []

    async def get_messages(self, entity, **kwargs):
        self.calls.append(kwargs)
        if "ids" in kwargs:
            return [SimpleNamespace(id=i) if i in self.existing else None for i in kwargs["ids"]]
        offset = kwargs["add_offset"]
        ids = sorted(self.existing, reverse=True)[offset : offset + kwargs["limit"]]
        return [SimpleNamespace(id=i) for i in ids]


@pytest.fixture
def read_client(monkeypatch):
    client = _ReadClient(existing={963, 964})
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)

    async def _resolve_entity(chat_id, cl):
        return SimpleNamespace(forum=True)

    async def _noop(*args, **kwargs):
        return None

    async def _no_topics(*args, **kwargs):
        return {}

    monkeypatch.setattr(messages, "resolve_entity", _resolve_entity)
    monkeypatch.setattr(messages, "get_marked_id", lambda entity: -100)
    monkeypatch.setattr(messages.transcription, "prefetch_transcripts", _noop)
    monkeypatch.setattr(messages, "topics_for_messages", _no_topics)
    monkeypatch.setattr(messages, "format_message_line", lambda m, cid, forum: f"ID: {m.id}")
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("pagination", [{}, {"page": 0, "page_size": 0}])
async def test_get_messages_by_ids_returns_exact_messages_and_missing(read_client, pagination):
    result = await messages.get_messages(-100, message_ids=[963, 999999, 964], **pagination)

    assert read_client.calls == [{"ids": [963, 999999, 964]}]
    assert result.splitlines() == ["ID: 963", "ID: 964", "Not found: [999999]"]


@pytest.mark.asyncio
async def test_get_messages_by_ids_all_missing(read_client):
    result = await messages.get_messages(-100, message_ids=[1, 2])

    assert result == "Not found: [1, 2]"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page", "page_size", "message_ids", "message"),
    [
        (0, 2, None, "page must be at least 1."),
        (-1, 2, None, "page must be at least 1."),
        (1, 0, [], "page_size must be at least 1."),
        (1, -2, None, "page_size must be at least 1."),
    ],
)
async def test_get_messages_rejects_invalid_pagination(
    read_client, monkeypatch, page, page_size, message_ids, message
):
    get_client = Mock(return_value=read_client)
    monkeypatch.setattr(messages, "get_client", get_client)
    result = await messages.get_messages(
        chat_id=-100, page=page, page_size=page_size, message_ids=message_ids
    )
    assert message in result
    get_client.assert_not_called()
    assert read_client.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pagination", "limit", "offset", "lines"),
    [({}, 20, 0, ["ID: 964", "ID: 963"]), ({"page": 2, "page_size": 1}, 1, 1, ["ID: 963"])],
)
async def test_get_messages_reads_requested_page(read_client, pagination, limit, offset, lines):
    result = await messages.get_messages(chat_id=-100, **pagination)
    assert result.splitlines() == lines
    assert read_client.calls == [{"limit": limit, "add_offset": offset}]


# --- forward_messages(topic_id=...) ------------------------------------------------


class _ForwardClient:
    def __init__(self):
        self.requests = []
        self.legacy = []
        self.peers = {
            "source": types.InputPeerChannel(11, 101),
            "destination": types.InputPeerChannel(22, 202),
        }
        self.build_updates = None

    async def resolve(self, identifier, client):
        return self.peers[identifier]

    async def __call__(self, request):
        self.requests.append(request)
        bytes(request)  # Exercise the real Telethon serializer.
        found = self.build_updates(request) if self.build_updates else []
        return types.Updates(found, [], [], datetime.now(timezone.utc), 1)

    async def forward_messages(self, *args, **kwargs):
        self.legacy.append((args, kwargs))


@pytest.fixture
def fwd_client(monkeypatch):
    client = _ForwardClient()
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", client.resolve)
    return client


@pytest.mark.asyncio
async def test_batch_forward_into_topic_uses_top_msg_id(fwd_client):
    result = await messages.forward_messages("source", [10, 11], "destination", topic_id=962)

    assert result == (
        "Telegram acknowledged forward requests for 2 IDs from source to destination (topic 962). "
        "Destination message IDs: not returned by Telegram."
    )
    assert fwd_client.legacy == []
    (request,) = fwd_client.requests
    assert isinstance(request, functions.messages.ForwardMessagesRequest)
    assert request.id == [10, 11]
    assert request.top_msg_id == 962


@pytest.mark.asyncio
async def test_batch_forward_reports_destination_ids(fwd_client):
    def updates(request):
        return [
            types.UpdateMessageID(id=500 + i, random_id=r) for i, r in enumerate(request.random_id)
        ]

    fwd_client.build_updates = updates
    result = await messages.forward_messages("source", [10, 11], "destination", topic_id=962)

    assert result.endswith("Destination message IDs: [500, 501].")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [0, -5, "962", True])
async def test_batch_forward_rejects_invalid_topic(fwd_client, bad):
    result = await messages.forward_messages("source", [10], "destination", topic_id=bad)

    assert result == "Error: topic_id must be a positive integer."
    assert fwd_client.requests == [] and fwd_client.legacy == []


@pytest.mark.asyncio
async def test_batch_forward_without_topic_is_unchanged(fwd_client):
    await messages.forward_messages("source", [10], "destination")

    assert fwd_client.requests == []
    assert len(fwd_client.legacy) == 1


# --- send_file(file_name=...) ------------------------------------------------------


class _FileClient:
    def __init__(self):
        self.calls = []

    async def send_file(self, entity, file, **kwargs):
        self.calls.append(kwargs)
        return []


@pytest.fixture
def file_client(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    (root / "book.pdf").write_bytes(b"%PDF")
    client = _FileClient()
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])
    monkeypatch.setattr(media, "clients", {"default": client})
    monkeypatch.setattr(media, "get_client", lambda account=None: client)

    async def _resolve_entity(chat_id, cl):
        return f"entity:{chat_id}"

    monkeypatch.setattr(media, "resolve_entity", _resolve_entity)
    return client


@pytest.mark.asyncio
async def test_send_file_sets_display_name(file_client):
    await media.send_file("Chat", "book.pdf", topic_id=314, file_name="Автор - Книга.pdf")

    (call,) = file_client.calls
    assert call["reply_to"] == 314
    names = [
        a.file_name for a in call["attributes"] if isinstance(a, types.DocumentAttributeFilename)
    ]
    assert names == ["Автор - Книга.pdf"]


@pytest.mark.asyncio
async def test_send_file_without_name_sets_no_attributes(file_client):
    await media.send_file("Chat", "book.pdf")

    assert "attributes" not in file_client.calls[0]


@pytest.mark.asyncio
async def test_file_name_is_rejected_for_albums(file_client, tmp_path):
    result = await media.send_file("Chat", ["book.pdf", "book.pdf"], file_name="x.pdf")

    assert result == "file_name applies to a single file, not to a media group."
    assert file_client.calls == []
