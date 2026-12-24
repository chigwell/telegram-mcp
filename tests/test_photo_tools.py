import io
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.server.fastmcp import Image
from PIL import Image as PillowImage
from telethon.tl import functions, types

from telegram_mcp import contact_sheet, runtime
from telegram_mcp.photo_source import PhotoReference
from telegram_mcp.tools import chats, media, profile


class _Entity:
    pass


def _jpeg_bytes(colour=(10, 120, 200)):
    rendered = io.BytesIO()
    PillowImage.new("RGB", (300, 300), colour).save(rendered, format="JPEG")
    return rendered.getvalue()


def _reference(identifier, is_current=False, caption=""):
    return PhotoReference(
        identifier=identifier,
        photo=object(),
        is_current=is_current,
        taken_at=None,
        caption=caption,
    )


@pytest.fixture
def patched_media(monkeypatch):
    entity = _Entity()
    client = object()
    monkeypatch.setattr(media, "get_client", lambda account=None: client)
    monkeypatch.setattr(media, "clients", {"default": client})

    async def _resolve_entity(chat_id, cl):
        return entity

    monkeypatch.setattr(media, "resolve_entity", _resolve_entity)
    monkeypatch.setattr(media, "get_marked_id", lambda _entity: 100200300)
    monkeypatch.setattr(media, "get_entity_type", lambda _entity: "User")
    return monkeypatch


@pytest.mark.asyncio
async def test_list_photos_returns_text_only_and_exposes_openable_ids(patched_media):
    async def _list(cl, entity, source, limit):
        return [_reference(200, is_current=True), _reference(100)]

    patched_media.setattr(media, "list_photo_references", _list)

    result = await media.list_photos("example_user")

    assert isinstance(result, str)
    indexed = json.loads(result)
    assert indexed["source"] == "avatars"
    assert indexed["count"] == 2
    assert [photo["id"] for photo in indexed["photos"]] == ["200", "100"]
    assert indexed["photos"][0]["is_current"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [[100, 200], []])
async def test_user_photo_tools_read_the_same_avatar_page(monkeypatch, ids):
    current = types.UserProfilePhoto(photo_id=200, dc_id=1)
    user = types.User(id=7, photo=current)
    photo_date = datetime(2026, 8, 22, tzinfo=timezone.utc)
    photos = [SimpleNamespace(id=photo_id, date=photo_date) for photo_id in ids]
    client = AsyncMock(return_value=SimpleNamespace(photos=photos))
    monkeypatch.setattr(runtime, "clients", {"default": client})
    for module in (profile, media):
        monkeypatch.setattr(module, "get_client", lambda account=None: client)
        monkeypatch.setattr(module, "resolve_entity", AsyncMock(return_value=user))

    legacy_ids = json.loads(await profile.get_user_photos(7, limit=2))
    indexed = json.loads(await media.list_photos(7, limit=2))

    assert legacy_ids == [str(photo_id) for photo_id in ids]
    assert indexed["photos"] == [
        {"id": str(photo_id), "date": photo_date.isoformat(), "is_current": photo_id == 200}
        for photo_id in ids
    ]
    requests = [call.args[0] for call in client.await_args_list]
    assert len(requests) == 2
    for request in requests:
        assert isinstance(request, functions.photos.GetUserPhotosRequest)
        assert request.user_id is user
        assert (request.offset, request.max_id, request.limit) == (0, 0, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("avatar_id", [1820385360168986609, None])
async def test_full_user_avatar_id_matches_list_photos(monkeypatch, avatar_id):
    photo = (
        types.UserProfilePhoto(photo_id=avatar_id, dc_id=1)
        if avatar_id is not None
        else types.UserProfilePhotoEmpty()
    )
    user = types.User(id=7, photo=photo)
    history = [SimpleNamespace(id=100), SimpleNamespace(id=1820385360168986609)]
    full = SimpleNamespace(users=[user], full_user=SimpleNamespace(about=None))
    client = AsyncMock(side_effect=[full, SimpleNamespace(photos=history)])
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(profile, "ensure_connected", AsyncMock())
    for module in (profile, media):
        monkeypatch.setattr(module, "get_client", lambda account=None: client)
        monkeypatch.setattr(module, "resolve_entity", AsyncMock(return_value=user))

    details = json.loads(await profile.get_full_user(7))
    listed = json.loads(await media.list_photos(7, limit=2))

    assert details["current_avatar_id"] == (str(avatar_id) if avatar_id is not None else None)
    assert [item["id"] for item in listed["photos"]] == [str(photo.id) for photo in history]
    assert [item["id"] for item in listed["photos"] if item["is_current"]] == (
        [str(avatar_id)] if avatar_id is not None else []
    )
    assert [type(call.args[0]) for call in client.await_args_list] == [
        functions.users.GetFullUserRequest,
        functions.photos.GetUserPhotosRequest,
    ]


@pytest.mark.asyncio
async def test_list_channel_avatars_uses_service_message_dates_and_skips_removals(monkeypatch):
    photo_date = datetime(2026, 8, 22, tzinfo=timezone.utc)
    service_date = datetime(2026, 8, 23, tzinfo=timezone.utc)
    channel = types.Channel(
        id=9, title="Channel", photo=types.ChatPhoto(photo_id=200, dc_id=1), date=photo_date
    )
    messages = [
        SimpleNamespace(action=types.MessageActionChatDeletePhoto(), date=service_date),
        SimpleNamespace(
            action=types.MessageActionChatEditPhoto(
                photo=SimpleNamespace(id=200, date=photo_date)
            ),
            date=service_date,
        ),
        SimpleNamespace(
            action=types.MessageActionChatEditPhoto(photo=SimpleNamespace(id=100, date=photo_date))
        ),
    ]
    client = SimpleNamespace(get_messages=AsyncMock(return_value=messages))
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(media, "get_client", lambda account=None: client)
    monkeypatch.setattr(media, "resolve_entity", AsyncMock(return_value=channel))

    indexed = json.loads(await media.list_photos(-1000000000009, limit=3))

    assert indexed["photos"] == [
        {"id": "200", "date": service_date.isoformat(), "is_current": True},
        {"id": "100", "date": None, "is_current": False},
    ]
    (entity,) = client.get_messages.await_args.args
    assert entity is channel
    assert client.get_messages.await_count == 1
    assert client.get_messages.await_args.kwargs["limit"] == 3
    assert isinstance(
        client.get_messages.await_args.kwargs["filter"], types.InputMessagesFilterChatPhotos
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sanitized_caption", ["SANITIZED", ""])
async def test_list_photos_sanitizes_captions(patched_media, sanitized_caption):
    list_references = AsyncMock(return_value=[_reference(5, caption="hello"), _reference(4)])
    patched_media.setattr(media, "list_photo_references", list_references)
    sanitizer = Mock(return_value=sanitized_caption)
    patched_media.setattr(media, "sanitize_user_content", sanitizer)
    patched_media.setattr(runtime, "clients", media.clients)

    _, result = await media.mcp.call_tool(
        "list_photos", {"chat_id": 7, "source": "messages", "account": "default"}
    )

    indexed = json.loads(result["result"])
    assert indexed["photos"] == [
        {"id": 5, "date": None, "is_current": False, "caption": sanitized_caption},
        {"id": 4, "date": None, "is_current": False},
    ]
    assert list_references.await_count == 1
    sanitizer.assert_called_once_with("hello", max_length=256)


@pytest.mark.asyncio
async def test_list_photos_rejects_an_unknown_source_without_calling_telegram(patched_media):
    get_client = Mock()
    patched_media.setattr(media, "get_client", get_client)
    patched_media.setattr(runtime, "clients", media.clients)

    _, result = await media.mcp.call_tool(
        "list_photos", {"chat_id": 7, "source": "stories", "account": "default"}
    )

    assert "Unknown photo source" in result["result"]
    assert "avatars" in result["result"]
    get_client.assert_not_called()


@pytest.mark.asyncio
async def test_open_photo_returns_viewable_image(patched_media):
    async def _find(cl, entity, source, identifier, depth):
        assert source == "avatars"
        assert identifier == 200
        return _reference(200, is_current=True)

    async def _download(cl, reference, thumbnail=False):
        assert thumbnail is False
        return _jpeg_bytes()

    patched_media.setattr(media, "find_photo_reference", _find)
    patched_media.setattr(media, "download_photo_bytes", _download)

    result = await media.open_photo("example_user", photo_id=200)

    assert isinstance(result, Image)
    assert result._mime_type == "image/jpeg"


class _AvatarClient:
    """One user whose current avatar is AVATAR_ID, with a newer photo listed before it."""

    AVATAR_ID = 1820385360168986609

    def __init__(self):
        self.user = types.User(
            id=7, first_name="Ada", photo=types.UserProfilePhoto(photo_id=self.AVATAR_ID, dc_id=1)
        )
        self.downloaded = []

    async def __call__(self, request):
        if isinstance(request, functions.photos.GetUserPhotosRequest):
            return SimpleNamespace(
                photos=[SimpleNamespace(id=self.AVATAR_ID + 1), SimpleNamespace(id=self.AVATAR_ID)]
            )
        if isinstance(request, functions.users.GetFullUserRequest):
            return SimpleNamespace(users=[self.user], full_user=SimpleNamespace(about=None))
        if isinstance(request, functions.messages.GetPeerDialogsRequest):
            return SimpleNamespace(dialogs=[])
        raise AssertionError(f"unexpected request {type(request).__name__}")

    async def get_input_entity(self, entity):
        return types.InputPeerUser(user_id=entity.id, access_hash=0)

    async def get_messages(self, entity, limit=None):
        return []

    async def download_media(self, photo, file=None):
        self.downloaded.append(photo.id)
        return _jpeg_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, arguments, read_id",
    [
        ("list_photos", {"chat_id": 7}, lambda answer: answer["photos"][1]["id"]),
        ("get_user_photos", {"user_id": 7}, lambda answer: answer[1]),
        ("get_full_user", {"username": 7}, lambda answer: answer["current_avatar_id"]),
        ("get_chat", {"chat_id": 7}, lambda answer: answer["current_avatar_id"]),
    ],
)
async def test_avatar_id_survives_javascript_numbers(
    monkeypatch, javascript_client, tool, arguments, read_id
):
    client = _AvatarClient()
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(profile, "ensure_connected", AsyncMock())
    for module in (chats, media, profile):
        monkeypatch.setattr(module, "get_client", lambda account=None: client)
        monkeypatch.setattr(module, "resolve_entity", AsyncMock(return_value=client.user))

    avatar_id = read_id(await javascript_client(tool, **arguments))
    opened = await javascript_client("open_photo", chat_id=7, photo_id=avatar_id)

    # Without an id open_photo falls back to the current avatar, so check it had one.
    assert avatar_id == str(client.AVATAR_ID)
    assert opened.type == "image"
    assert client.downloaded == [client.AVATAR_ID]


@pytest.mark.asyncio
async def test_open_photo_with_message_id_selects_the_message_source(patched_media):
    seen = {}

    async def _find(cl, entity, source, identifier, depth):
        seen["source"] = source
        seen["identifier"] = identifier
        return _reference(9001)

    patched_media.setattr(media, "find_photo_reference", _find)
    patched_media.setattr(
        media, "download_photo_bytes", lambda cl, ref, thumbnail=False: _async(_jpeg_bytes())
    )

    await media.open_photo("chat", message_id=9001)

    assert seen == {"source": "messages", "identifier": 9001}


@pytest.mark.asyncio
async def test_open_photo_fetches_and_downloads_only_the_requested_message(patched_media):
    photo = object()
    calls = []

    class SinglePhotoClient:
        async def get_messages(self, entity, *, ids):
            calls.append(("get_messages", ids))
            return SimpleNamespace(id=ids, photo=photo, media=types.MessageMediaPhoto(photo=photo))

        async def download_media(self, requested_photo, *, file):
            assert requested_photo is photo
            assert file is bytes
            calls.append(("download_media", requested_photo))
            return _jpeg_bytes()

    client = SinglePhotoClient()
    patched_media.setattr(media, "get_client", lambda account=None: client)

    result = await media.open_photo("chat", message_id=9001)

    assert isinstance(result, Image)
    assert result.data == _jpeg_bytes()
    assert calls == [("get_messages", 9001), ("download_media", photo)]


def _async(value):
    async def _coroutine():
        return value

    return _coroutine()


@pytest.mark.asyncio
async def test_open_photo_reports_a_missing_identifier_instead_of_raising(patched_media):
    async def _find(cl, entity, source, identifier, depth):
        return None

    patched_media.setattr(media, "find_photo_reference", _find)

    result = await media.open_photo("example_user", photo_id=404)

    assert "No avatars photo found" in result
    assert "404" in result


@pytest.mark.asyncio
async def test_open_photo_accepts_an_avatar_id_as_a_string(monkeypatch):
    # Avatar ids go past 2^53, so a client may only be able to send the exact digits.
    avatar_id = 5949397220094317026
    user = types.User(id=7, photo=types.UserProfilePhoto(photo_id=1, dc_id=1))
    older = SimpleNamespace(id=avatar_id, sizes=[])
    client = AsyncMock(return_value=SimpleNamespace(photos=[SimpleNamespace(id=1), older]))
    client.download_media = AsyncMock(return_value=_jpeg_bytes())
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(media, "get_client", lambda account=None: client)
    monkeypatch.setattr(media, "resolve_entity", AsyncMock(return_value=user))

    result = await media.open_photo(7, photo_id=str(avatar_id))

    assert isinstance(result, Image)
    assert client.download_media.await_args.args[0] is older


@pytest.mark.asyncio
async def test_open_photo_rejects_a_non_numeric_photo_id(patched_media):
    find = AsyncMock()
    patched_media.setattr(media, "find_photo_reference", find)

    result = await media.open_photo("example_user", photo_id="current")

    assert "Invalid photo_id" in result
    find.assert_not_awaited()


@pytest.mark.asyncio
async def test_open_photo_save_path_keeps_a_copy_inside_allowed_roots(patched_media, tmp_path):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    patched_media.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])

    async def _find(cl, entity, source, identifier, depth):
        return _reference(200, is_current=True)

    patched_media.setattr(media, "find_photo_reference", _find)
    patched_media.setattr(
        media, "download_photo_bytes", lambda cl, ref, thumbnail=False: _async(_jpeg_bytes())
    )

    result = await media.open_photo("example_user", save_path="kept.jpg")

    assert isinstance(result, Image)
    assert (root / "kept.jpg").read_bytes() == _jpeg_bytes()


@pytest.mark.asyncio
async def test_open_photo_refuses_a_save_path_outside_allowed_roots(patched_media, tmp_path):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    patched_media.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])

    async def _find(cl, entity, source, identifier, depth):
        return _reference(200)

    patched_media.setattr(media, "find_photo_reference", _find)
    patched_media.setattr(
        media, "download_photo_bytes", lambda cl, ref, thumbnail=False: _async(_jpeg_bytes())
    )

    result = await media.open_photo("example_user", save_path=str(tmp_path / "outside.jpg"))

    assert "outside allowed roots" in result


@pytest.mark.asyncio
async def test_photo_sheet_returns_one_labelled_image_with_a_text_preamble(patched_media):
    async def _list(cl, entity, source, limit):
        return [_reference(200, is_current=True), _reference(100)]

    async def _download(cl, reference, thumbnail=False):
        assert thumbnail is True
        return _jpeg_bytes()

    patched_media.setattr(media, "list_photo_references", _list)
    patched_media.setattr(media, "download_photo_bytes", _download)

    preamble, sheet = await media.get_photo_sheet("example_user")

    assert "2 avatars photo(s)" in preamble
    assert isinstance(sheet, Image)
    with PillowImage.open(io.BytesIO(sheet.data)) as opened:
        assert opened.width == 2 * contact_sheet.CELL_EDGE_PIXELS


@pytest.mark.asyncio
async def test_photo_sheet_reports_an_empty_peer_rather_than_failing(patched_media):
    async def _list(cl, entity, source, limit):
        return []

    patched_media.setattr(media, "list_photo_references", _list)

    result = await media.get_photo_sheet("silent_channel")

    assert "No avatars photos found" in result


@pytest.mark.asyncio
async def test_photo_sheet_degrades_politely_when_pillow_is_missing(patched_media):
    async def _list(cl, entity, source, limit):
        return [_reference(200)]

    def _unavailable(tiles, columns):
        raise contact_sheet.ContactSheetUnavailable("Pillow is required to build contact sheets.")

    patched_media.setattr(media, "list_photo_references", _list)
    patched_media.setattr(
        media, "download_photo_bytes", lambda cl, ref, thumbnail=False: _async(_jpeg_bytes())
    )
    patched_media.setattr(media, "build_contact_sheet", _unavailable)

    result = await media.get_photo_sheet("example_user")

    assert "Pillow is required" in result


@pytest.mark.asyncio
async def test_photo_sheet_caps_the_number_of_tiles_it_will_request(patched_media):
    requested = {}

    async def _list(cl, entity, source, limit):
        requested["limit"] = limit
        return [_reference(1)]

    patched_media.setattr(media, "list_photo_references", _list)
    patched_media.setattr(
        media, "download_photo_bytes", lambda cl, ref, thumbnail=False: _async(_jpeg_bytes())
    )

    await media.get_photo_sheet("example_user", limit=500)

    assert requested["limit"] == media.PHOTO_SHEET_MAXIMUM_TILES


@pytest.mark.parametrize("tool_name", ["list_photos", "open_photo", "get_photo_sheet"])
def test_photo_tools_survive_read_only_exposure(tool_name):
    registered = {tool.name: tool for tool in runtime.mcp._tool_manager.list_tools()}
    assert registered[tool_name].annotations.readOnlyHint is True
