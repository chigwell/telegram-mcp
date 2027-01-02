import base64
import io
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolRequest, CallToolRequestParams
from PIL import Image
from telethon import utils
from telethon.errors import rpcerrorlist
from telethon.tl import functions, types

from telegram_mcp import runtime
from telegram_mcp.tools import groups

SUPERGROUP = types.Channel(
    id=777, title="Test group", photo=None, date=None, megagroup=True, access_hash=67890
)
PHOTO = types.UserProfilePhoto(photo_id=9001, dc_id=2)


def _requester(user_id, *, photo=None, about=None, **flags):
    user = types.User(
        id=user_id,
        access_hash=user_id * 10,
        first_name=f"Person {user_id}",
        username=f"person{user_id}",
        photo=photo,
        **flags,
    )
    importer = types.ChatInviteImporter(
        user_id=user_id,
        date=datetime(2026, 12, 1, 12, user_id % 60, tzinfo=timezone.utc),
        requested=True,
        about=about,
    )
    return importer, user


REQUESTERS = [
    _requester(41, photo=PHOTO, about="AI engineer", premium=True),
    _requester(42, scam=True),
    _requester(43, photo=PHOTO),
]


class FakeJoinRequestClient:
    def __init__(self, requesters=REQUESTERS, cached_ids=(), errors=None):
        self.requesters = list(requesters)
        self.cached_ids = set(cached_ids)
        self.errors = errors or {}
        self.requests = []

    async def __call__(self, request):
        await request.resolve(self, utils)
        self.requests.append(request)
        if isinstance(request, functions.messages.GetChatInviteImportersRequest):
            start = 0
            if isinstance(request.offset_user, types.InputUser):
                ids = [importer.user_id for importer, _ in self.requesters]
                start = ids.index(request.offset_user.user_id) + 1
            page = self.requesters[start : start + request.limit]
            return types.messages.ChatInviteImporters(
                count=len(self.requesters),
                importers=[importer for importer, _ in page],
                users=[user for _, user in reversed(page)],
            )
        if isinstance(request, functions.messages.HideChatJoinRequestRequest):
            if error := self.errors.get(request.user_id.user_id):
                raise error(request)
            return types.Updates(updates=[], users=[], chats=[], date=None, seq=0)
        raise AssertionError(f"unexpected request: {request!r}")

    async def get_input_entity(self, peer):
        if not isinstance(peer, types.PeerUser):
            return utils.get_input_peer(peer)
        if peer.user_id not in self.cached_ids:
            raise ValueError("not cached")
        return types.InputPeerUser(user_id=peer.user_id, access_hash=peer.user_id * 10)

    async def download_profile_photo(self, user, file):
        if user.id == 43:
            raise rpcerrorlist.FileReferenceExpiredError(None)
        output = io.BytesIO()
        Image.new("RGB", (20, 20), "red").save(output, "JPEG")
        return output.getvalue()


@pytest.fixture
def patch_client(monkeypatch, tmp_path):
    def install(client):
        monkeypatch.setattr(runtime, "clients", {"fixture": client})
        monkeypatch.setattr(groups, "ensure_connected", AsyncMock())
        monkeypatch.setenv("TELEGRAM_ALIASES_FILE", str(tmp_path / "aliases.json"))
        monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)

        async def resolve(identifier, cl=None):
            return SUPERGROUP

        monkeypatch.setattr(groups, "resolve_entity", resolve)
        return client

    return install


async def call_tool(name, **arguments):
    request = CallToolRequest(
        method="tools/call",
        params=CallToolRequestParams(name=name, arguments={"chat_id": 777, **arguments}),
    )
    handler = runtime.mcp._mcp_server.request_handlers[CallToolRequest]
    return (await handler(request)).root


@pytest.mark.asyncio
async def test_listing_reports_requesters_and_cursor_continues_after_last(patch_client):
    client = patch_client(FakeJoinRequestClient())

    first = json.loads(await groups.list_join_requests(chat_id=777, limit=2))
    second = json.loads(
        await groups.list_join_requests(chat_id=777, limit=2, cursor=first["next_cursor"])
    )

    assert first["pending_total"] == 3
    assert first["results"][0] == {
        "user_id": 41,
        "requested_at": "2026-12-01T12:41:00+00:00",
        "name": "Person 41",
        "username": "person41",
        "current_avatar_id": 9001,
        "premium": True,
        "bio": "AI engineer",
    }
    assert first["results"][1]["scam"] is True
    assert [r["user_id"] for r in second["results"]] == [43]
    assert second["next_cursor"] is None
    sent = client.requests
    assert all(r.requested for r in sent)
    assert sent[0].offset_user == types.InputUserEmpty()
    assert sent[1].offset_user == types.InputUser(user_id=42, access_hash=420)
    assert sent[1].offset_date == REQUESTERS[1][0].date


@pytest.mark.asyncio
async def test_sheet_shows_real_avatar_with_missing_and_failed_neighbors(patch_client):
    patch_client(FakeJoinRequestClient())

    response = await call_tool("list_join_requests", photo_sheet=True)

    assert not response.isError
    listing, sheet = response.content
    assert len(json.loads(listing.text)["results"]) == 3
    assert sheet.mimeType == "image/jpeg"
    with Image.open(io.BytesIO(base64.b64decode(sheet.data))) as image:
        assert image.getpixel((128, 128))[0] > 240
        assert image.getpixel((384, 128))[0] < 50
        assert image.getpixel((128, 410))[0] < 50


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"cursor": "page-2"}, {"photo_sheet": True, "limit": 17}])
async def test_invalid_page_does_not_fetch_requesters(patch_client, arguments):
    client = patch_client(FakeJoinRequestClient())

    result = await call_tool("list_join_requests", **arguments)

    assert result.isError
    assert client.requests == []


@pytest.mark.asyncio
async def test_cursor_cannot_skip_results_in_a_different_search(patch_client):
    client = patch_client(FakeJoinRequestClient())
    first = json.loads(await groups.list_join_requests(chat_id=777, limit=1))
    result = await call_tool("list_join_requests", cursor=first["next_cursor"], query="person")
    assert result.isError
    assert "same chat, account and query" in result.content[0].text
    assert len(client.requests) == 1


@pytest.mark.asyncio
async def test_empty_search_returns_no_image_or_cursor(patch_client):
    client = patch_client(FakeJoinRequestClient(requesters=[]))
    result = await call_tool("list_join_requests", query="nobody", photo_sheet=True)
    assert not result.isError
    assert client.requests[0].q == "nobody"
    (listing,) = result.content
    data = json.loads(listing.text)
    assert data["pending_total"] == 0
    assert data["results"] == []
    assert data["next_cursor"] is None


@pytest.mark.asyncio
async def test_resolving_finds_uncached_requesters_in_the_pending_list(patch_client):
    client = patch_client(
        FakeJoinRequestClient(cached_ids={41}, errors={43: rpcerrorlist.HideRequesterMissingError})
    )

    result = json.loads(
        await groups.resolve_join_requests(chat_id=777, user_ids=[41, 43, 99], approve=True)
    )

    assert [r["outcome"] for r in result["results"]] == [
        "approved",
        "no_pending_request",
        "no_pending_request",
    ]
    hidden = [
        r for r in client.requests if isinstance(r, functions.messages.HideChatJoinRequestRequest)
    ]
    assert [(r.user_id.user_id, r.user_id.access_hash, r.approved) for r in hidden] == [
        (41, 410, True),
        (43, 430, True),
    ]


@pytest.mark.asyncio
async def test_declining_sends_approved_false(patch_client):
    client = patch_client(FakeJoinRequestClient(cached_ids={42}))

    result = json.loads(
        await groups.resolve_join_requests(chat_id=777, user_ids=[42], approve=False)
    )

    assert result["results"] == [{"user_id": 42, "outcome": "declined"}]
    assert client.requests[-1].approved is False


@pytest.mark.asyncio
async def test_admin_budget_stops_a_batch_and_reports_only_completed_decisions(patch_client):
    ids = list(range(1, 17))
    client = patch_client(FakeJoinRequestClient(cached_ids=ids))

    with pytest.raises(ToolError) as error:
        await groups.resolve_join_requests(chat_id=777, user_ids=ids, approve=True)

    assert [r.user_id.user_id for r in client.requests] == ids[:10]
    result = json.loads(str(error.value))
    assert "FloodGate" in result["error"]
    assert result["results"] == [{"user_id": uid, "outcome": "approved"} for uid in ids[:10]]


@pytest.mark.asyncio
async def test_queue_scan_stops_before_fetching_an_over_budget_page(patch_client, monkeypatch):
    client = patch_client(FakeJoinRequestClient([_requester(i) for i in range(1, 101)]))
    gate = runtime.TelegramRateLimitGate(
        category_limits={"admin_action": runtime.RateLimitSpec(max_calls=2, window_sec=60)}
    )
    monkeypatch.setattr(runtime, "_floodgate_gate", gate)
    monkeypatch.setattr(runtime, "_floodgate_breaker", runtime.FloodCircuitBreaker())

    await groups.list_join_requests(chat_id=777)
    with pytest.raises(ToolError) as error:
        await groups.resolve_join_requests(
            chat_id=777, user_ids=[100], approve=False, account="fixture"
        )

    assert len(client.requests) == 2
    assert all(
        isinstance(r, functions.messages.GetChatInviteImportersRequest) for r in client.requests
    )
    result = json.loads(str(error.value))
    assert "FloodGate" in result["error"]
    assert result["results"] == []


@pytest.mark.asyncio
async def test_lost_admin_rights_report_completed_decisions_and_stop_the_batch(patch_client):
    client = patch_client(
        FakeJoinRequestClient(
            cached_ids={41, 42, 43}, errors={42: rpcerrorlist.ChatAdminRequiredError}
        )
    )

    result = await call_tool("resolve_join_requests", user_ids=[41, 42, 43], approve=True)

    assert result.isError
    assert "Admin rights" in result.content[0].text
    assert '"outcome": "approved"' in result.content[0].text
    assert [r.user_id.user_id for r in client.requests] == [41, 42]


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [[], [41, 41], [True], [-42], list(range(1, 18))])
async def test_invalid_batch_cannot_change_membership(patch_client, ids):
    client = patch_client(FakeJoinRequestClient())
    result = await call_tool("resolve_join_requests", user_ids=ids, approve=True)
    assert result.isError
    assert not client.requests
