"""search_public_posts: Telegram's global post search with its daily free-slot quota."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from telethon import TelegramClient, functions, types
from telethon.errors.rpcerrorlist import PremiumAccountRequiredError
from telethon.sessions import StringSession

from telegram_mcp.tools import messages

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
NEWS = types.Channel(
    id=1555000000,
    title="Новости",
    username="news",
    photo=types.ChatPhotoEmpty(),
    date=NOW,
    access_hash=5,
)
ADS = types.Channel(
    id=1666000000, title="Реклама", photo=types.ChatPhotoEmpty(), date=NOW, access_hash=6
)


def _posts():
    """Newest first, alternating between two channels; ids are per channel."""
    return [
        types.Message(
            id=1000 - n // 2,
            peer_id=types.PeerChannel((NEWS if n % 2 == 0 else ADS).id),
            date=NOW - timedelta(hours=n),
            message=f"наружная реклама {n}",
            views=100 + n,
            forwards=n,
        )
        for n in range(250)
    ]


class PostSearchServer(TelegramClient):
    """Answers channels.searchPosts like Telegram: from the cursor, `limit` at a time.

    The first page of a new query uses a free slot; its next pages are free.
    """

    def __init__(self, premium=True, remains=10):
        super().__init__(StringSession(), 12345, "dummy_hash")
        self.results = _posts()
        self.premium = premium
        self.remains = remains
        self.paid_queries = set()
        self.requests = []

    def _flood(self, query):
        return types.SearchPostsFlood(
            total_daily=10,
            remains=self.remains,
            stars_amount=10,
            query_is_free=query in self.paid_queries,
        )

    def _position(self, request):
        if not request.offset_id:
            return 0
        for index, msg in enumerate(self.results):
            if msg.id == request.offset_id and messages.utils.get_peer_id(
                msg.peer_id
            ) == messages.utils.get_peer_id(request.offset_peer):
                return index + 1
        raise AssertionError("cursor points at no result")

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        self.requests.append(request)
        if isinstance(request, functions.channels.CheckSearchPostsFloodRequest):
            return self._flood(request.query)
        assert isinstance(request, functions.channels.SearchPostsRequest)
        if not self.premium:
            raise PremiumAccountRequiredError(request=request)
        if request.query not in self.paid_queries:
            self.paid_queries.add(request.query)
            self.remains -= 1
        start = self._position(request)
        chunk = self.results[start : start + request.limit]
        return types.messages.MessagesSlice(
            count=len(self.results),
            messages=chunk,
            topics=[],
            chats=[NEWS, ADS],
            users=[],
            next_rate=int(chunk[-1].date.timestamp()) if chunk else None,
            search_flood=self._flood(request.query),
        )


@pytest.fixture
def make_server(monkeypatch):
    def make(**kwargs):
        client = PostSearchServer(**kwargs)

        async def connected(cl=None):
            return None

        monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
        monkeypatch.setattr(messages, "get_client", lambda account=None: client)
        monkeypatch.setattr(messages, "ensure_connected", connected)
        return client

    return make


def searches(server):
    return [r for r in server.requests if isinstance(r, functions.channels.SearchPostsRequest)]


@pytest.mark.asyncio
async def test_cursor_walks_every_post_once_for_one_slot(make_server):
    server = make_server()
    seen, cursor = [], None
    while True:
        result = json.loads(
            await messages.search_public_posts("наружная реклама", limit=100, cursor=cursor)
        )
        seen += [(r["chat_id"], r["id"]) for r in result["results"]]
        if result["exhausted"]:
            assert result["next_cursor"] is None
            break
        cursor = result["next_cursor"]
    assert seen == [(messages.utils.get_peer_id(m.peer_id), m.id) for m in server.results]
    assert result["quota"]["remains"] == 9  # the next pages were free


@pytest.mark.asyncio
async def test_records_carry_link_views_and_forwards(make_server):
    make_server()
    result = json.loads(await messages.search_public_posts("наружная реклама", limit=2))
    first, second = result["results"]
    assert first["link"] == "https://t.me/news/1000"
    assert first["channel_username"] == "news"
    assert (first["views"], first["forwards"]) == (100, 0)
    assert first["text"] == "наружная реклама 0"
    assert second["link"] is None  # a channel without a username has no public link
    assert second["chat_name"] == "Реклама"


@pytest.mark.asyncio
async def test_check_only_reports_quota_without_searching(make_server):
    server = make_server()
    result = json.loads(await messages.search_public_posts("наружная реклама", check_only=True))
    assert result["results"] == []
    assert result["quota"] == {
        "query_is_free": False,
        "total_daily": 10,
        "remains": 10,
        "wait_till": None,
        "stars_per_paid_search": 10,
    }
    assert searches(server) == []


@pytest.mark.asyncio
async def test_without_premium_returns_a_structured_reason(make_server):
    server = make_server(premium=False)
    result = json.loads(await messages.search_public_posts("наружная реклама"))
    assert result["reason"] == "telegram_premium_required"
    assert result["results"] == []
    assert server.remains == 10


@pytest.mark.asyncio
async def test_never_pays_stars_when_no_free_slot_is_left(make_server):
    server = make_server(remains=0)
    result = json.loads(await messages.search_public_posts("наружная реклама"))
    assert result["reason"] == "no_free_search_slots"
    assert searches(server) == []


@pytest.mark.asyncio
async def test_a_repeated_query_still_runs_with_no_slots_left(make_server):
    server = make_server(remains=0)
    server.paid_queries.add("наружная реклама")
    result = json.loads(await messages.search_public_posts("наружная реклама", limit=5))
    assert len(result["results"]) == 5


@pytest.mark.asyncio
async def test_allowlist_drops_posts_of_other_channels(make_server, monkeypatch):
    make_server()
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", f"-100{NEWS.id}")
    result = json.loads(await messages.search_public_posts("наружная реклама", limit=10))
    assert {r["chat_id"] for r in result["results"]} == {int(f"-100{NEWS.id}")}
    assert len(result["results"]) == 5
    assert result["next_cursor"] is not None  # a filtered page is not the end


@pytest.mark.asyncio
async def test_cursor_is_bound_to_its_query(make_server):
    make_server()
    first = json.loads(await messages.search_public_posts("наружная реклама", limit=10))
    result = await messages.search_public_posts("другое", cursor=first["next_cursor"])
    assert "results" not in result  # rejected, nothing searched


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 101])
async def test_limit_out_of_range_is_rejected(make_server, limit):
    server = make_server()
    result = await messages.search_public_posts("наружная реклама", limit=limit)
    assert "results" not in result
    assert server.requests == []
