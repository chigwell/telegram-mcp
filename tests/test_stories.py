"""Unit tests for the story tools: list_stories, get_stories_feed, download_story."""

import asyncio
import inspect
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from telethon import functions, types, utils
from telethon.tl.types import stories as story_types

from telegram_mcp import runtime
from telegram_mcp.floodgate import RateLimitSpec, TelegramRateLimitGate
from telegram_mcp.runtime import mcp
from telegram_mcp.tools import media, stories

_list_stories = inspect.unwrap(stories.list_stories)
_get_stories_feed = inspect.unwrap(stories.get_stories_feed)
_download_story = inspect.unwrap(stories.download_story)

USER = types.User(id=42, first_name="Story", last_name="Teller", username="teller", access_hash=7)
USER_ID = 42
CHANNEL = types.Channel(
    id=1234567890,
    title="Example channel",
    photo=types.ChatPhotoEmpty(),
    date=None,
    broadcast=True,
    access_hash=111,
)
CHANNEL_ID = -1001234567890
POSTED = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
EXPIRES = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)

# Telegram records a story view only through these requests.
VIEW_REQUESTS = (
    functions.stories.ReadStoriesRequest,
    functions.stories.IncrementStoryViewsRequest,
)


def photo(photo_id=900):
    return types.Photo(
        id=photo_id,
        access_hash=1,
        file_reference=b"",
        date=POSTED,
        sizes=[types.PhotoSize(type="y", w=1080, h=1920, size=2048)],
        dc_id=2,
    )


def video(size=4096, duration=15.0):
    return types.Document(
        id=901,
        access_hash=1,
        file_reference=b"",
        date=POSTED,
        mime_type="video/mp4",
        size=size,
        dc_id=2,
        attributes=[types.DocumentAttributeVideo(duration=duration, w=720, h=1280)],
    )


def story(story_id, media=None, **fields):
    defaults = dict(
        id=story_id,
        date=POSTED,
        expire_date=EXPIRES,
        media=media if media is not None else types.MessageMediaPhoto(photo=photo()),
        public=True,
    )
    defaults.update(fields)
    return types.StoryItem(**defaults)


def skipped(story_id):
    return types.StoryItemSkipped(id=story_id, date=POSTED, expire_date=EXPIRES)


class FakeClient:
    """Answers the story requests and records every request it receives."""

    def __init__(
        self,
        *,
        peer_stories=None,
        max_read_id=None,
        catalog=(),
        pinned_to_top=(),
        server_page=100,
        by_id=None,
        feed=None,
    ):
        self.peer_stories = peer_stories or []
        self.max_read_id = max_read_id
        self.catalog = sorted(catalog, reverse=True)
        self.pinned_to_top = list(pinned_to_top)
        self.server_page = server_page
        self.by_id = {item.id: item for item in (by_id or [])}
        self.feed = feed
        self.requests = []
        self.downloads = []

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, functions.stories.GetPeerStoriesRequest):
            return story_types.PeerStories(
                stories=types.PeerStories(
                    peer=types.PeerUser(USER_ID),
                    stories=self.peer_stories,
                    max_read_id=self.max_read_id,
                ),
                chats=[],
                users=[USER],
            )
        if isinstance(
            request,
            (
                functions.stories.GetPinnedStoriesRequest,
                functions.stories.GetStoriesArchiveRequest,
            ),
        ):
            return self.story_page(request)
        if isinstance(request, functions.stories.GetStoriesByIDRequest):
            found = [self.by_id[i] for i in request.id if i in self.by_id]
            return story_types.Stories(count=len(found), stories=found, chats=[], users=[])
        if isinstance(request, functions.stories.GetAllStoriesRequest):
            return self.feed
        raise AssertionError(f"unexpected request {type(request).__name__}")

    def story_page(self, request):
        """Newest first, below offset_id; the first pinned page opens with the top ones."""
        ids = [i for i in self.catalog if not request.offset_id or i < request.offset_id]
        if (
            isinstance(request, functions.stories.GetPinnedStoriesRequest)
            and not request.offset_id
        ):
            ids = self.pinned_to_top + [i for i in ids if i not in self.pinned_to_top]
        return story_types.Stories(
            count=len(self.catalog),
            stories=[story(i) for i in ids[: min(request.limit, self.server_page)]],
            chats=[],
            users=[],
            pinned_to_top=self.pinned_to_top,
        )

    async def get_input_entity(self, entity):
        return utils.get_input_peer(entity)

    async def download_media(self, target, file, progress_callback=None):
        self.downloads.append(target)
        path = Path(file).with_suffix(".jpg" if isinstance(target, types.Photo) else ".mp4")
        path.write_bytes(b"story-bytes")
        return str(path)

    def request_types(self):
        return [type(request) for request in self.requests]


@pytest.fixture
def use_client(monkeypatch):
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS", raising=False)

    def install(client, entity=USER):
        async def resolve(chat_id, cl):
            return entity

        async def connected(cl):
            return None

        monkeypatch.setattr(stories, "get_client", lambda account=None: client)
        monkeypatch.setattr(stories, "resolve_entity", resolve)
        monkeypatch.setattr(stories, "ensure_connected", connected)
        return client

    return install


def no_view_recorded(client):
    return not any(isinstance(request, VIEW_REQUESTS) for request in client.requests)


# ---------------------------------------------------------------------------
# format_story
# ---------------------------------------------------------------------------


def test_photo_story_record():
    record = stories.format_story(
        story(5, caption="Hello​ world", pinned=True, edited=True), max_read_id=4
    )
    assert record == {
        "id": 5,
        "date": POSTED.isoformat(),
        "expire_date": EXPIRES.isoformat(),
        "seen": False,
        "media_type": "photo",
        "caption": "Hello world",
        "audience": "public",
        "pinned": True,
        "edited": True,
    }


def test_video_story_reports_duration_views_and_origin():
    item = story(
        6,
        media=types.MessageMediaDocument(document=video(duration=12.5)),
        public=False,
        close_friends=True,
        noforwards=True,
        fwd_from=types.StoryFwdHeader(from_=types.PeerChannel(1234567890), story_id=9),
        views=types.StoryViews(views_count=120, forwards_count=3, reactions_count=8),
    )
    record = stories.format_story(item)
    assert record["media_type"] == "video"
    assert record["duration"] == 12.5
    assert record["audience"] == "close_friends"
    assert record["noforwards"] is True
    assert record["forwarded_from"] == {"chat_id": CHANNEL_ID, "story_id": 9}
    assert record["views"] == {"views": 120, "forwards": 3, "reactions": 8}
    assert "seen" not in record


def test_counters_telegram_leaves_out_are_omitted():
    record = stories.format_story(story(7, views=types.StoryViews(views_count=803)))
    assert record["views"] == {"views": 803}


def test_deleted_and_skipped_stories():
    assert stories.format_story(types.StoryItemDeleted(id=3)) == {"id": 3, "deleted": True}
    assert stories.format_story(skipped(4), max_read_id=4) == {
        "id": 4,
        "date": POSTED.isoformat(),
        "expire_date": EXPIRES.isoformat(),
        "seen": True,
        "details_unavailable": True,
    }


# ---------------------------------------------------------------------------
# list_stories
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_active_stories_fill_skipped_items_without_recording_a_view(use_client):
    client = use_client(
        FakeClient(peer_stories=[story(1), skipped(2)], max_read_id=1, by_id=[story(2)])
    )

    data = json.loads(await _list_stories(chat_id="teller"))

    assert data["chat_id"] == USER_ID
    assert data["source"] == "active"
    assert [(r["id"], r["seen"], r["media_type"]) for r in data["results"]] == [
        (1, True, "photo"),
        (2, False, "photo"),
    ]
    by_id_request = client.requests[-1]
    assert isinstance(by_id_request, functions.stories.GetStoriesByIDRequest)
    assert by_id_request.id == [2]
    assert no_view_recorded(client)


async def read_pages(source, limit):
    """Follow next_offset_id to the end and return the story IDs of each page."""
    pages, offset_id = [], 0
    while offset_id is not None:
        assert len(pages) < 20, "pagination does not end"
        data = json.loads(
            await _list_stories(
                chat_id=CHANNEL_ID, source=source, limit=limit, offset_id=offset_id
            )
        )
        pages.append([record["id"] for record in data["results"]])
        offset_id = data.get("next_offset_id")
    return pages


@pytest.mark.asyncio
async def test_pinned_offset_ignores_old_stories_pinned_to_the_top(use_client):
    client = use_client(FakeClient(catalog=[2, *range(30, 51)], pinned_to_top=[2]), entity=CHANNEL)

    data = json.loads(await _list_stories(chat_id=CHANNEL_ID, source="Pinned", limit=3))

    request = client.requests[0]
    assert isinstance(request, functions.stories.GetPinnedStoriesRequest)
    assert (request.offset_id, request.limit) == (0, 3)
    assert [r["id"] for r in data["results"]] == [2, 50, 49]
    assert [r.get("pinned_to_top", False) for r in data["results"]] == [True, False, False]
    assert all("seen" not in r for r in data["results"])
    assert data["next_offset_id"] == 49


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 3, 4, 100])
@pytest.mark.parametrize("server_page", [2, 100])
@pytest.mark.parametrize("pinned_to_top", [[], [2], [2, 7, 5]])
async def test_pinned_pages_reach_every_story(use_client, limit, server_page, pinned_to_top):
    catalog = [1, 2, 4, 5, 7, 8, 9]
    use_client(
        FakeClient(catalog=catalog, pinned_to_top=pinned_to_top, server_page=server_page),
        entity=CHANNEL,
    )

    pages = await read_pages("pinned", limit)

    assert {story_id for page in pages for story_id in page} == set(catalog)


@pytest.mark.asyncio
async def test_archive_pages_follow_story_ids_only(use_client):
    client = use_client(FakeClient(catalog=[9, 8, 7, 6], pinned_to_top=[8]), entity=CHANNEL)

    assert await read_pages("archive", 2) == [[9, 8], [7, 6], []]

    assert all(
        isinstance(request, functions.stories.GetStoriesArchiveRequest)
        for request in client.requests
    )
    assert [request.offset_id for request in client.requests] == [0, 8, 6]
    assert no_view_recorded(client)


@pytest.mark.asyncio
async def test_a_first_page_with_every_story_has_no_next_offset(use_client):
    use_client(FakeClient(catalog=[5, 3]), entity=CHANNEL)

    data = json.loads(await _list_stories(chat_id=CHANNEL_ID, source="pinned"))

    assert [r["id"] for r in data["results"]] == [5, 3]
    assert "next_offset_id" not in data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options, message",
    [
        ({"source": "highlights"}, "Unknown story source 'highlights'"),
        ({"source": "pinned", "limit": 0}, "limit must be between 1 and 100"),
        ({"source": "archive", "limit": 101}, "limit must be between 1 and 100"),
        ({"offset_id": -1}, "offset_id must not be negative"),
    ],
)
async def test_invalid_arguments_are_refused_before_any_request(use_client, options, message):
    client = use_client(FakeClient())
    result = await _list_stories(chat_id="teller", **options)
    assert message in result
    assert client.requests == []


@pytest.fixture
def history_budget(monkeypatch):
    """Give the floodgate a history budget of the given number of requests."""
    monkeypatch.delenv("TELEGRAM_FLOODGATE", raising=False)

    def install(max_calls):
        gate = TelegramRateLimitGate(
            category_limits={"history": RateLimitSpec(max_calls, 30.0, jitter_sec=0.0)}
        )
        monkeypatch.setattr(runtime, "_floodgate_gate", gate)
        monkeypatch.setattr(runtime, "_floodgate_breaker", runtime.FloodCircuitBreaker())

    return install


@pytest.mark.asyncio
async def test_skipped_details_wait_for_the_history_budget(use_client, history_budget):
    history_budget(1)  # spent by the call itself, none left for the second request
    client = use_client(
        FakeClient(peer_stories=[story(1), skipped(2)], max_read_id=1, by_id=[story(2)])
    )

    data = json.loads(await stories.list_stories(chat_id=USER_ID))

    assert client.request_types() == [functions.stories.GetPeerStoriesRequest]
    full, partial = data["results"]
    assert (full["id"], full["media_type"]) == (1, "photo")
    assert (partial["id"], partial["details_unavailable"]) == (2, True)
    assert 0 < data["details_retry_after_seconds"] <= 30


@pytest.mark.asyncio
async def test_skipped_details_spend_a_second_history_slot(use_client, history_budget):
    history_budget(2)
    client = use_client(FakeClient(peer_stories=[skipped(2)], by_id=[story(2)]))

    data = json.loads(await stories.list_stories(chat_id=USER_ID))

    assert client.request_types() == [
        functions.stories.GetPeerStoriesRequest,
        functions.stories.GetStoriesByIDRequest,
    ]
    assert data["results"][0]["media_type"] == "photo"
    assert "details_retry_after_seconds" not in data
    # Both slots are spent, so the next call is refused before any request.
    assert "Rate limit exceeded (FloodGate)" in await stories.list_stories(chat_id=USER_ID)
    assert len(client.requests) == 2


@pytest.mark.asyncio
async def test_full_stories_spend_one_history_slot(use_client, history_budget):
    history_budget(2)
    client = use_client(FakeClient(peer_stories=[story(1)]))

    for _ in range(2):
        data = json.loads(await stories.list_stories(chat_id=USER_ID))
        assert [record["id"] for record in data["results"]] == [1]

    assert len(client.requests) == 2


# ---------------------------------------------------------------------------
# get_stories_feed
# ---------------------------------------------------------------------------


def feed(has_more=False):
    return story_types.AllStories(
        count=2,
        state="state-1",
        peer_stories=[
            types.PeerStories(
                peer=types.PeerUser(USER_ID), stories=[skipped(1), skipped(2)], max_read_id=1
            ),
            types.PeerStories(peer=types.PeerChannel(1234567890), stories=[skipped(7)]),
        ],
        chats=[CHANNEL],
        users=[USER],
        stealth_mode=types.StoriesStealthMode(),
        has_more=has_more,
    )


@pytest.mark.asyncio
async def test_feed_lists_peers_with_unseen_counts(use_client):
    client = use_client(FakeClient(feed=feed()))

    data = json.loads(await _get_stories_feed())

    assert data["has_more"] is False
    assert "cursor" not in data
    user, channel = data["results"]
    assert (user["id"], user["name"], user["story_ids"], user["unseen_count"]) == (
        USER_ID,
        "Story Teller",
        [1, 2],
        1,
    )
    assert (channel["id"], channel["type"], channel["unseen_count"]) == (CHANNEL_ID, "channel", 1)
    assert user["latest_date"] == POSTED.isoformat()
    request = client.requests[0]
    assert (request.next, request.hidden, request.state) == (None, None, None)
    assert no_view_recorded(client)


@pytest.mark.asyncio
async def test_feed_cursor_fetches_the_next_page(use_client):
    client = use_client(FakeClient(feed=feed(has_more=True)))

    data = json.loads(await _get_stories_feed(hidden=True, cursor="state-0"))

    assert data["cursor"] == "state-1"
    request = client.requests[0]
    assert (request.next, request.hidden, request.state) == (True, True, "state-0")


@pytest.mark.asyncio
async def test_feed_leaves_out_blocked_peers(use_client, monkeypatch):
    use_client(FakeClient(feed=feed()))
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", str(CHANNEL_ID))

    data = json.loads(await _get_stories_feed())

    assert [peer["id"] for peer in data["results"]] == [USER_ID]


@pytest.mark.asyncio
async def test_unchanged_feed_is_empty(use_client):
    use_client(FakeClient(feed=story_types.AllStoriesNotModified("s", types.StoriesStealthMode())))
    assert json.loads(await _get_stories_feed()) == {"results": [], "has_more": False}


# ---------------------------------------------------------------------------
# download_story
# ---------------------------------------------------------------------------


@pytest.fixture
def save_into(monkeypatch, tmp_path):
    async def resolve_path(**kwargs):
        raw_path = kwargs["raw_path"]
        if raw_path:
            return Path(raw_path).resolve(), None
        return (tmp_path / kwargs["default_filename"]).resolve(), None

    monkeypatch.setattr(media, "_resolve_writable_file_path", resolve_path)
    monkeypatch.setattr(media, "_first_server_root", lambda: None)
    return tmp_path


@pytest.mark.asyncio
async def test_download_saves_the_story_photo(use_client, save_into):
    client = use_client(FakeClient(by_id=[story(5)]))

    result = await _download_story(chat_id="teller", story_id=5, file_path=str(save_into / "s"))

    assert result == f"Story downloaded to {(save_into / 's.jpg').resolve()}."
    assert (save_into / "s.jpg").read_bytes() == b"story-bytes"
    assert isinstance(client.downloads[0], types.Photo)
    assert no_view_recorded(client)
    assert [p.name for p in save_into.iterdir()] == ["s.jpg"]


@pytest.mark.asyncio
async def test_download_saves_a_video_story_into_the_default_folder(use_client, save_into):
    item = story(6, media=types.MessageMediaDocument(document=video()))
    client = use_client(FakeClient(by_id=[item]))

    result = await _download_story(chat_id="teller", story_id=6)

    saved = [p for p in save_into.iterdir()]
    assert len(saved) == 1 and saved[0].suffix == ".mp4"
    assert saved[0].name.startswith("telegram_story_teller_6_")
    assert result == f"Story downloaded to {saved[0].resolve()}."
    assert isinstance(client.downloads[0], types.Document)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "found, message",
    [
        ([], "Story 5 was not found or is no longer available."),
        ([types.StoryItemDeleted(id=5)], "Story 5 was not found or is no longer available."),
        ([story(5, noforwards=True)], "Saving this story is restricted by its author."),
        (
            [story(5, media=types.MessageMediaGeo(geo=types.GeoPointEmpty()))],
            "Story 5 has no photo or video to save.",
        ),
    ],
)
async def test_download_refusals_save_nothing(use_client, save_into, found, message):
    client = use_client(FakeClient(by_id=found))

    assert await _download_story(chat_id="teller", story_id=5) == message
    assert client.downloads == []
    assert list(save_into.iterdir()) == []


@pytest.mark.asyncio
async def test_download_refuses_a_story_over_the_size_limit(use_client, save_into, monkeypatch):
    monkeypatch.setitem(media.MAX_FILE_BYTES, "download_story", 1000)
    item = story(6, media=types.MessageMediaDocument(document=video(size=5000)))
    client = use_client(FakeClient(by_id=[item]))

    result = await _download_story(chat_id="teller", story_id=6)

    assert result == "Media is too large for download_story (limit: 1000 bytes)."
    assert client.downloads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("story_id", [0, -1, True, 2**31])
async def test_download_rejects_invalid_story_ids(use_client, story_id):
    client = use_client(FakeClient())
    result = await _download_story(chat_id="teller", story_id=story_id)
    assert result == "Error: story_id must be a positive integer."
    assert client.requests == []


@pytest.mark.asyncio
async def test_download_refuses_a_blocked_chat(use_client, save_into, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", str(CHANNEL_ID))
    client = use_client(FakeClient(by_id=[story(5)]), entity=CHANNEL)

    result = await _download_story(chat_id="example_channel", story_id=5)

    assert result == "Story data is restricted by TELEGRAM_BLOCKED_CHAT_IDS."
    assert client.requests == []


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_story_tools_are_registered_with_their_annotations():
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    assert tools["list_stories"].annotations.readOnlyHint is True
    assert tools["get_stories_feed"].annotations.readOnlyHint is True
    assert tools["download_story"].annotations.destructiveHint is True
    assert set(tools["download_story"].inputSchema["properties"]) == {
        "chat_id",
        "story_id",
        "file_path",
        "account",
    }
