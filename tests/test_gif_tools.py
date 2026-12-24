"""get_gif_search / send_gif: native GIF search that yields documents send_gif can send."""

import json
from datetime import datetime, timezone

import pytest
from telethon import TelegramClient, functions, types
from telethon.sessions import StringSession

from telegram_mcp import runtime
from telegram_mcp.tools import chats, media  # noqa: F401 - registers the tools

NOW = datetime(2026, 10, 16, 9, 0, tzinfo=timezone.utc)
FRIEND = types.User(id=101, first_name="Ivan", access_hash=1)
GIF_ID = 5390871221226233431
SENT_ID = 900


def gif_document(document_id=GIF_ID):
    return types.Document(
        id=document_id,
        access_hash=777,
        file_reference=b"ref",
        date=NOW,
        mime_type="video/mp4",
        size=1000,
        dc_id=2,
        attributes=[types.DocumentAttributeAnimated()],
    )


def gif_message(document_id=GIF_ID):
    return types.Message(
        id=1,
        date=NOW,
        peer_id=types.PeerUser(FRIEND.id),
        message="",
        media=types.MessageMediaDocument(document=gif_document(document_id)),
    )


class GifServer(TelegramClient):
    def __init__(self, saved=()):
        super().__init__(StringSession(), 12345, "dummy_hash")
        self.requests = []
        self.saved = list(saved)

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        self.requests.append(request)
        if isinstance(request, functions.messages.SearchGlobalRequest):
            # A real server pages by offset_id and respects limit: return the hits
            # after the offset, capped at the requested limit.
            remaining = [
                gif_message(GIF_ID + i) for i in range(3) if GIF_ID + i > request.offset_id
            ]
            page = remaining[: max(request.limit, 0)]
            return types.messages.Messages(messages=page, topics=[], chats=[], users=[FRIEND])
        if isinstance(request, functions.messages.GetSavedGifsRequest):
            return types.messages.SavedGifs(hash=1, gifs=self.saved)
        if isinstance(request, functions.messages.SendMediaRequest):
            # What Telegram answers to a sent GIF: the new id for the request's random_id,
            # then the message itself.
            sent = types.Message(
                id=SENT_ID, date=NOW, peer_id=types.PeerUser(FRIEND.id), message="", out=True
            )
            return types.Updates(
                updates=[
                    types.UpdateMessageID(id=SENT_ID, random_id=request.random_id),
                    types.UpdateNewMessage(message=sent, pts=1, pts_count=1),
                ],
                users=[FRIEND],
                chats=[],
                date=NOW,
                seq=0,
            )
        raise AssertionError(f"unexpected request {type(request).__name__}")


@pytest.fixture
def server(monkeypatch):
    client = GifServer()

    async def resolve(chat_id, cl=None):
        return FRIEND

    async def connected(cl=None):
        return None

    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.setattr(media, "get_client", lambda account=None: client)
    monkeypatch.setattr(media, "resolve_entity", resolve)
    monkeypatch.setattr(media, "ensure_connected", connected)
    monkeypatch.setattr(media, "_known_gifs", {})
    return client


@pytest.mark.asyncio
async def test_gif_search_returns_ids_that_send_gif_accepts(server):
    result = json.loads(await media.get_gif_search(query="cat", limit=2))

    assert result == [str(GIF_ID), str(GIF_ID + 1)]
    searches = [
        r for r in server.requests if isinstance(r, functions.messages.SearchGlobalRequest)
    ]
    assert searches[0].q == "cat"
    assert isinstance(searches[0].filter, types.InputMessagesFilterGif)
    assert not [
        r for r in server.requests if isinstance(r, functions.messages.GetInlineBotResultsRequest)
    ]


@pytest.mark.asyncio
async def test_send_gif_sends_a_gif_found_by_the_search(server):
    await media.get_gif_search(query="cat")

    result = await media.send_gif(chat_id=101, gif_id=GIF_ID, silent=True)

    assert result == f"GIF sent to chat 101.\nMessageIDs: [{SENT_ID}]"
    sent = [r for r in server.requests if isinstance(r, functions.messages.SendMediaRequest)]
    assert len(sent) == 1
    assert sent[0].silent is True
    document = sent[0].media.id
    assert (document.id, document.access_hash, document.file_reference) == (GIF_ID, 777, b"ref")


@pytest.mark.asyncio
async def test_send_gif_finds_a_saved_gif(server):
    server.saved = [gif_document(42)]

    result = await media.send_gif(chat_id=101, gif_id=42)

    assert result == f"GIF sent to chat 101.\nMessageIDs: [{SENT_ID}]"


@pytest.mark.asyncio
async def test_send_gif_explains_an_unknown_id(server):
    result = await media.send_gif(chat_id=101, gif_id=1)

    assert "Run get_gif_search first" in result
    assert not [r for r in server.requests if isinstance(r, functions.messages.SendMediaRequest)]


@pytest.mark.asyncio
@pytest.mark.parametrize("gif_id", [str(GIF_ID), f" {GIF_ID} ", f'"{GIF_ID}"'])
async def test_send_gif_accepts_the_id_as_a_string(server, gif_id):
    await media.get_gif_search(query="cat")

    result = await media.send_gif(chat_id=101, gif_id=gif_id)

    assert result == f"GIF sent to chat 101.\nMessageIDs: [{SENT_ID}]"
    (sent,) = [r for r in server.requests if isinstance(r, functions.messages.SendMediaRequest)]
    assert sent.media.id.id == GIF_ID


@pytest.mark.asyncio
async def test_found_gif_id_survives_javascript_numbers(server, monkeypatch, javascript_client):
    monkeypatch.setattr(runtime, "clients", {"default": server})

    (found,) = await javascript_client("get_gif_search", query="cat", limit=1)
    result = await javascript_client("send_gif", chat_id=FRIEND.id, gif_id=found)

    assert result == f"GIF sent to chat {FRIEND.id}.\nMessageIDs: [{SENT_ID}]"
    (sent,) = [r for r in server.requests if isinstance(r, functions.messages.SendMediaRequest)]
    assert sent.media.id.id == GIF_ID


@pytest.mark.asyncio
async def test_send_gif_rejects_a_file_path(server):
    result = await media.send_gif(chat_id=101, gif_id="cat.mp4")

    assert "not a file path" in result
    assert server.requests == []


@pytest.mark.parametrize(
    "tool, parameter",
    [
        ("send_gif", "gif_id"),
        ("open_photo", "photo_id"),
        ("create_forum_topic", "icon_emoji_id"),
        ("edit_forum_topic", "icon_emoji_id"),
    ],
)
def test_ids_past_2_53_can_be_sent_as_strings(tool, parameter):
    # A client that keeps JSON numbers as doubles turns 5390871221226233431 into
    # 5390871221226234000, so the schema has to let it send the digits instead (#381).
    registered = {t.name: t for t in runtime.mcp._tool_manager.list_tools()}
    schema = registered[tool].parameters["properties"][parameter]

    assert {"integer", "string"} <= {option.get("type") for option in schema.get("anyOf", [])}
