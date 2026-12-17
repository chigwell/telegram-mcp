"""Tests for get_post_comments and set_discussion_group."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.errors import rpcerrorlist
from telethon.helpers import TotalList
from telethon.tl import functions, types

from telegram_mcp import runtime
from telegram_mcp.floodgate import RateLimitSpec, TelegramRateLimitGate
from telegram_mcp.tools import groups, messages

CHANNEL_ID = 1001
GROUP_ID = 2002
POST_ID = 42


def _channel(**kwargs):
    fields = dict(
        id=CHANNEL_ID,
        title="Channel",
        photo=types.ChatPhotoEmpty(),
        date=None,
        broadcast=True,
        access_hash=111,
    )
    fields.update(kwargs)
    return types.Channel(**fields)


def _group(**kwargs):
    fields = dict(
        id=GROUP_ID,
        title="Discussion",
        photo=types.ChatPhotoEmpty(),
        date=None,
        megagroup=True,
        access_hash=222,
    )
    fields.update(kwargs)
    return types.Channel(**fields)


def _comment(msg_id, text):
    return types.Message(
        id=msg_id,
        peer_id=types.PeerChannel(GROUP_ID),
        date=datetime(2026, 12, 16, tzinfo=timezone.utc),
        message=text,
    )


class FakeClient:
    def __init__(self, linked_chat_id=GROUP_ID, comments=(), fail=None):
        self.linked_chat_id = linked_chat_id
        self.comments = list(comments)
        self.fail = fail
        self.requests = []
        self.get_messages_calls = []

    async def __call__(self, request):
        self.requests.append(request)
        if self.fail:
            raise self.fail
        if isinstance(request, functions.channels.GetFullChannelRequest):
            return SimpleNamespace(
                full_chat=SimpleNamespace(linked_chat_id=self.linked_chat_id),
                chats=[request.channel, _group()],
            )
        return SimpleNamespace()

    async def get_messages(self, entity, **kwargs):
        self.get_messages_calls.append((entity, kwargs))
        if self.fail:
            raise self.fail
        offset_id = kwargs.get("offset_id")
        older = [c for c in self.comments if not offset_id or c.id < offset_id]
        result = TotalList(older[: kwargs["limit"]])
        result.total = 7
        return result


def _patch(monkeypatch, module, client, *entities):
    """Resolve each chat by its bare id or marked id."""
    by_id = {}
    for entity in entities:
        by_id[entity.id] = entity
        by_id[-1000000000000 - entity.id] = entity

    async def fake_resolve(identifier, cl):
        return by_id[int(identifier)]

    async def fake_connected(cl):
        return None

    monkeypatch.setattr(module, "get_client", lambda account=None: client)
    monkeypatch.setattr(module, "resolve_entity", fake_resolve)
    monkeypatch.setattr(module, "ensure_connected", fake_connected, raising=False)


# get_post_comments


@pytest.mark.asyncio
async def test_reads_comments_from_the_discussion_thread(monkeypatch):
    client = FakeClient(comments=[_comment(11, "second"), _comment(10, "first")])
    channel = _channel()
    _patch(monkeypatch, messages, client, channel)

    result = json.loads(
        await messages.get_post_comments(chat_id=CHANNEL_ID, message_id=POST_ID, limit=2)
    )

    ((entity, kwargs),) = client.get_messages_calls
    assert entity is channel
    assert kwargs == {"limit": 2, "reply_to": POST_ID, "offset_id": 0}
    assert [r["id"] for r in result["results"]] == [11, 10]
    assert [r["text"] for r in result["results"]] == ["second", "first"]
    assert result["discussion_chat_id"] == -1000000000000 - GROUP_ID
    assert result["total"] == 7


@pytest.mark.asyncio
async def test_offset_id_pages_back(monkeypatch):
    client = FakeClient()
    _patch(monkeypatch, messages, client, _channel())

    await messages.get_post_comments(chat_id=CHANNEL_ID, message_id=POST_ID, offset_id=10)

    ((_, kwargs),) = client.get_messages_calls
    assert kwargs["offset_id"] == 10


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


def _many_comments(count):
    return [_comment(msg_id, f"c{msg_id}") for msg_id in range(count, 0, -1)]


@pytest.mark.asyncio
async def test_each_comment_page_spends_a_history_slot(monkeypatch, history_budget):
    history_budget(3)  # the call itself plus two pages
    client = FakeClient(comments=_many_comments(150))
    _patch(monkeypatch, messages, client, _channel())

    result = json.loads(
        await messages.get_post_comments(chat_id=CHANNEL_ID, message_id=POST_ID, limit=150)
    )

    assert [(kw["limit"], kw["offset_id"]) for _, kw in client.get_messages_calls] == [
        (100, 0),
        (50, 51),
    ]
    assert [r["id"] for r in result["results"]] == list(range(150, 0, -1))
    assert "retry_after_seconds" not in result
    # All three slots are spent, so the next call is refused before any request.
    refused = await messages.get_post_comments(chat_id=CHANNEL_ID, message_id=POST_ID)
    assert "Rate limit exceeded (FloodGate)" in refused
    assert len(client.requests) == 1
    assert len(client.get_messages_calls) == 2


@pytest.mark.asyncio
async def test_comment_pagination_stops_when_the_budget_runs_out(monkeypatch, history_budget):
    history_budget(2)  # the call itself plus one page
    client = FakeClient(comments=_many_comments(150))
    _patch(monkeypatch, messages, client, _channel())

    result = json.loads(
        await messages.get_post_comments(chat_id=CHANNEL_ID, message_id=POST_ID, limit=150)
    )

    assert len(client.get_messages_calls) == 1
    assert [r["id"] for r in result["results"]] == list(range(150, 50, -1))
    assert result["total"] == 7
    assert 0 < result["retry_after_seconds"] <= 30


@pytest.mark.asyncio
async def test_first_comment_page_waits_for_the_budget(monkeypatch, history_budget):
    history_budget(1)  # spent by GetFullChannel, none left for the comments
    client = FakeClient(comments=_many_comments(3))
    _patch(monkeypatch, messages, client, _channel())

    result = json.loads(await messages.get_post_comments(chat_id=CHANNEL_ID, message_id=POST_ID))

    assert [type(r) for r in client.requests] == [functions.channels.GetFullChannelRequest]
    assert client.get_messages_calls == []
    assert result["results"] == []
    assert "total" not in result
    assert 0 < result["retry_after_seconds"] <= 30


@pytest.mark.asyncio
async def test_channel_without_discussion_group(monkeypatch):
    client = FakeClient(linked_chat_id=None)
    _patch(monkeypatch, messages, client, _channel())

    result = await messages.get_post_comments(chat_id=CHANNEL_ID, message_id=POST_ID)

    assert "has no discussion group" in result
    assert client.get_messages_calls == []


@pytest.mark.asyncio
async def test_supergroup_is_not_a_channel_post(monkeypatch):
    client = FakeClient()
    _patch(monkeypatch, messages, client, _group())

    result = await messages.get_post_comments(chat_id=GROUP_ID, message_id=POST_ID)

    assert result == "Error: only channel posts have comments."
    assert client.requests == []


@pytest.mark.asyncio
async def test_unknown_post(monkeypatch):
    client = FakeClient()

    async def fail(entity, **kwargs):
        raise rpcerrorlist.MsgIdInvalidError(request=None)

    client.get_messages = fail
    _patch(monkeypatch, messages, client, _channel())

    result = await messages.get_post_comments(chat_id=CHANNEL_ID, message_id=POST_ID)

    assert "was not found" in result


@pytest.mark.asyncio
async def test_discussion_group_outside_the_allowlist_is_refused(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", str(-1000000000000 - CHANNEL_ID))
    client = FakeClient(comments=[_comment(10, "secret")])
    _patch(monkeypatch, messages, client, _channel())

    result = await messages.get_post_comments(
        chat_id=-1000000000000 - CHANNEL_ID, message_id=POST_ID
    )

    assert "restricted by privacy policy" in result
    assert str(-1000000000000 - GROUP_ID) in result
    assert client.get_messages_calls == []


@pytest.mark.asyncio
async def test_blocked_discussion_group_is_refused(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", str(-1000000000000 - GROUP_ID))
    client = FakeClient(comments=[_comment(10, "secret")])
    _patch(monkeypatch, messages, client, _channel())

    result = await messages.get_post_comments(
        chat_id=-1000000000000 - CHANNEL_ID, message_id=POST_ID
    )

    assert "restricted by privacy policy" in result
    assert str(-1000000000000 - GROUP_ID) in result
    assert client.get_messages_calls == []


@pytest.mark.asyncio
async def test_allowed_discussion_group_is_read(monkeypatch):
    allowed = f"{-1000000000000 - CHANNEL_ID},{-1000000000000 - GROUP_ID}"
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", allowed)
    client = FakeClient(comments=[_comment(10, "hello")])
    _patch(monkeypatch, messages, client, _channel())

    result = json.loads(
        await messages.get_post_comments(chat_id=-1000000000000 - CHANNEL_ID, message_id=POST_ID)
    )

    assert [r["text"] for r in result["results"]] == ["hello"]


# set_discussion_group


@pytest.mark.asyncio
async def test_links_a_supergroup(monkeypatch):
    client = FakeClient()
    channel, group = _channel(), _group()
    _patch(monkeypatch, groups, client, channel, group)

    result = await groups.set_discussion_group(chat_id=CHANNEL_ID, group_id=GROUP_ID)

    (request,) = client.requests
    assert isinstance(request, functions.channels.SetDiscussionGroupRequest)
    assert request.broadcast is channel
    assert request.group is group
    assert "is now the discussion group" in result


@pytest.mark.asyncio
async def test_unlinks_without_group_id(monkeypatch):
    client = FakeClient()
    _patch(monkeypatch, groups, client, _channel())

    result = await groups.set_discussion_group(chat_id=CHANNEL_ID)

    (request,) = client.requests
    assert isinstance(request.group, types.InputChannelEmpty)
    assert "Comments are off" in result


@pytest.mark.asyncio
async def test_rejects_a_non_channel(monkeypatch):
    client = FakeClient()
    _patch(monkeypatch, groups, client, _group())

    result = await groups.set_discussion_group(chat_id=GROUP_ID)

    assert result == "Error: chat_id must be a channel."
    assert client.requests == []


@pytest.mark.asyncio
async def test_rejects_a_basic_group_as_discussion(monkeypatch):
    client = FakeClient()
    basic = types.Chat(
        id=GROUP_ID,
        title="Basic",
        photo=types.ChatPhotoEmpty(),
        participants_count=3,
        date=None,
        version=1,
    )
    _patch(monkeypatch, groups, client, _channel(), basic)

    result = await groups.set_discussion_group(chat_id=CHANNEL_ID, group_id=GROUP_ID)

    assert "must be a supergroup" in result
    assert client.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, expected",
    [
        (rpcerrorlist.LinkNotModifiedError(request=None), "Nothing changed"),
        (rpcerrorlist.MegagroupPrehistoryHiddenError(request=None), "hides its history"),
        (rpcerrorlist.ChatAdminRequiredError(request=None), "admin rights"),
    ],
)
async def test_set_discussion_group_errors_are_explained(monkeypatch, error, expected):
    _patch(monkeypatch, groups, FakeClient(fail=error), _channel(), _group())

    result = await groups.set_discussion_group(chat_id=CHANNEL_ID, group_id=GROUP_ID)

    assert expected in result
