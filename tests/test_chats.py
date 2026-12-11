"""Tests for chats tools, specifically list_topics chat_id validation and resolution."""

import json
from types import SimpleNamespace

import pytest
from telethon.tl.types import Channel

from telegram_mcp.tools import chats


def _supergroup(*, forum=True):
    return Channel(
        id=12345,
        title="Forum Group",
        photo=None,
        date=None,
        creator=True,
        left=False,
        broadcast=False,
        verified=False,
        megagroup=True,
        restricted=False,
        signatures=False,
        min=False,
        scam=False,
        has_link=False,
        has_geo=False,
        slowmode_enabled=False,
        call_active=False,
        call_not_empty=False,
        fake=False,
        gigagroup=False,
        noforwards=False,
        join_to_send=False,
        join_request=False,
        forum=forum,
        stories_hidden=False,
        stories_hidden_min=False,
        stories_unavailable=False,
        access_hash=67890,
    )


class RecordingClient:
    def __init__(self, result=None):
        self.requests = []
        self.result = result or SimpleNamespace(
            topics=[
                SimpleNamespace(
                    id=1,
                    title="General",
                    total_messages=10,
                    unread_count=2,
                    closed=False,
                    hidden=False,
                    top_message=None,
                )
            ],
            messages=[],
        )

    async def __call__(self, request):
        self.requests.append(request)
        return self.result


@pytest.mark.asyncio
async def test_list_topics_int_chat_id(monkeypatch):
    entity = _supergroup(forum=True)
    client = RecordingClient()
    resolved_ids = []

    async def fake_resolve(chat_id, cl):
        resolved_ids.append(chat_id)
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)

    result = await chats.list_topics(chat_id=12345)
    data = json.loads(result)
    assert data["results"][0]["title"] == "General"
    assert resolved_ids == [12345]
    assert len(client.requests) == 1
    assert isinstance(client.requests[0], chats.GetForumTopicsRequest)


@pytest.mark.asyncio
async def test_list_topics_string_int_chat_id(monkeypatch):
    entity = _supergroup(forum=True)
    client = RecordingClient()
    resolved_ids = []

    async def fake_resolve(chat_id, cl):
        resolved_ids.append(chat_id)
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)

    result = await chats.list_topics(chat_id="-1001234567890")
    data = json.loads(result)
    assert data["results"][0]["title"] == "General"
    assert resolved_ids == [-1001234567890]


@pytest.mark.asyncio
async def test_list_topics_username_chat_id(monkeypatch):
    entity = _supergroup(forum=True)
    client = RecordingClient()
    resolved_ids = []

    async def fake_resolve(chat_id, cl):
        resolved_ids.append(chat_id)
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)

    result = await chats.list_topics(chat_id="@myforum")
    data = json.loads(result)
    assert data["results"][0]["title"] == "General"
    assert resolved_ids == ["@myforum"]


@pytest.mark.asyncio
async def test_list_topics_invalid_chat_id():
    result = await chats.list_topics(chat_id=123.45)
    assert "Invalid chat_id" in result
    assert "Type must be an integer or a string" in result


class DialogListClient:
    """Async client stub exposing only get_dialogs for get_chats."""

    def __init__(self, dialogs):
        self._dialogs = dialogs

    async def get_dialogs(self, **kwargs):
        return list(self._dialogs)


@pytest.mark.asyncio
async def test_get_chats_titles_users_with_last_name(monkeypatch):
    """Issue #303: get_chats titles users by first + last name, like list_chats."""
    from telethon.tl.types import User

    dialogs = [
        SimpleNamespace(entity=User(id=555, first_name="", last_name="Ivanov"), unread_count=0),
        SimpleNamespace(
            entity=User(id=556, first_name="Alice", last_name="Smith"), unread_count=0
        ),
        SimpleNamespace(entity=User(id=557, first_name="Bob"), unread_count=0),
    ]
    client = DialogListClient(dialogs)

    async def fake_connected(cl):
        return None

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "ensure_connected", fake_connected)
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)

    result = await chats.get_chats()
    data = json.loads(result)

    titles = {r["chat_id"]: r["title"] for r in data["results"]}
    assert all(set(row) == {"chat_id", "title"} for row in data["results"])
    assert titles[555] == "Ivanov"
    assert titles[556] == "Alice Smith"
    assert titles[557] == "Bob"


@pytest.mark.asyncio
@pytest.mark.parametrize("include_last_message", [False, True])
@pytest.mark.parametrize(
    ("page", "page_size", "message"),
    [
        (0, 2, "page must be at least 1."),
        (-1, 2, "page must be at least 1."),
        (1, 0, "page_size must be at least 1."),
        (1, -2, "page_size must be at least 1."),
    ],
)
async def test_get_chats_rejects_non_positive_page_and_page_size(
    monkeypatch, include_last_message, page, page_size, message
):
    """A negative slice start must not return a page from the end of the list."""
    from telethon.tl.types import User

    dialogs = [
        SimpleNamespace(entity=User(id=i, first_name=f"User {i}"), unread_count=0, message=None)
        for i in range(1, 6)
    ]

    class Client(DialogListClient):
        async def iter_dialogs(self, **kwargs):
            for dialog in self._dialogs:
                yield dialog

    async def fake_connected(cl):
        return None

    monkeypatch.setattr(chats, "get_client", lambda account=None: Client(dialogs))
    monkeypatch.setattr(chats, "ensure_connected", fake_connected)
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)
    monkeypatch.setattr(chats, "is_chat_blocklist_enabled", lambda: False)

    result = await chats.get_chats(
        page=page, page_size=page_size, include_last_message=include_last_message
    )

    assert message in result
    assert '"results"' not in result


@pytest.mark.asyncio
async def test_get_chats_opt_in_includes_snapshot_without_message_text(monkeypatch):
    from datetime import datetime, timezone
    from telethon.tl.types import User

    entity = User(id=1, first_name="Chat", access_hash=10, phone=None, username=None)
    msg = SimpleNamespace(
        id=7, date=datetime(2026, 1, 1, tzinfo=timezone.utc), out=True, message="secret"
    )
    dialog = SimpleNamespace(entity=entity, message=msg)

    class IterClient(DialogListClient):
        async def iter_dialogs(self):
            yield dialog

    client = IterClient([dialog])
    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "ensure_connected", lambda cl: _async_none())
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)
    result = json.loads(await chats.get_chats(include_last_message=True))
    rec = result["results"][0]
    assert rec["last_message"] == {"id": 7, "date": "2026-01-01T00:00:00Z", "out": True}
    assert "message" not in rec["last_message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("option", [{}, {"include_last_message": False}])
async def test_get_chats_opt_out_exact_legacy_shape_and_no_metadata_rpcs(monkeypatch, option):
    from telethon.tl.types import User

    entity = User(id=42, first_name="Alice", access_hash=42, phone=None, username=None)
    dialog = SimpleNamespace(entity=entity, message=SimpleNamespace(id=12, date=None))

    class Client:
        def __init__(self):
            self.dialog_calls = 0

        async def get_dialogs(self):
            self.dialog_calls += 1
            return [dialog]

        def iter_dialogs(self):
            raise AssertionError("opt-out must not iterate dialog snapshots")

        async def get_messages(self, *args, **kwargs):
            raise AssertionError("opt-out must not make history requests")

        async def __call__(self, request):
            raise AssertionError("opt-out must not query topics/read markers")

    client = Client()
    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "ensure_connected", lambda cl: _async_none())
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)
    data = json.loads(await chats.get_chats(**option))
    assert data == {"results": [{"chat_id": 42, "title": "Alice"}]}
    assert client.dialog_calls == 1


async def _async_none():
    return None


@pytest.mark.asyncio
async def test_get_chats_topic_snapshot_queries_once_and_selects_newest_allowed(
    monkeypatch,
):
    from datetime import datetime, timezone

    entity = _supergroup()
    global_top = SimpleNamespace(id=999, date=datetime(2026, 1, 1, tzinfo=timezone.utc), out=False)
    from telethon.tl import types

    general_top = SimpleNamespace(
        id=100, date=datetime(2025, 1, 1, tzinfo=timezone.utc), out=False
    )
    newer_top = SimpleNamespace(
        id=200,
        date=datetime(2026, 2, 1, tzinfo=timezone.utc),
        out=True,
        reply_to=SimpleNamespace(forum_topic=True, reply_to_top_id=2, reply_to_msg_id=2),
    )
    created_top = SimpleNamespace(
        id=300,
        date=datetime(2026, 3, 1, tzinfo=timezone.utc),
        out=False,
        action=types.MessageActionTopicCreate(title="Created", icon_color=0),
    )
    tied_top = SimpleNamespace(
        id=301,
        date=datetime(2026, 3, 1, tzinfo=timezone.utc),
        out=False,
        action=types.MessageActionTopicCreate(title="Created tie", icon_color=0),
    )
    assert chats.message_topic_id(general_top, True) == 1
    assert chats.message_topic_id(newer_top, True) == 2
    assert chats.message_topic_id(created_top, True) == 300
    assert chats.message_topic_id(tied_top, True) == 301

    class Client(DialogListClient):
        calls = 0

        async def iter_dialogs(self):
            yield SimpleNamespace(entity=entity, message=global_top)

        async def __call__(self, request):
            self.calls += 1
            return SimpleNamespace(
                topics=[
                    SimpleNamespace(id=1, top_message=100),
                    SimpleNamespace(id=2, top_message=200),
                    SimpleNamespace(id=300, top_message=300),
                    SimpleNamespace(id=301, top_message=301),
                ],
                messages=[general_top, newer_top, created_top, tied_top],
            )

    client = Client([])
    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "ensure_connected", lambda cl: _async_none())
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)
    monkeypatch.setattr(chats, "get_allowed_topics", lambda *args: frozenset({1, 2, 300, 301}))
    monkeypatch.setattr(
        chats.functions.messages,
        "GetForumTopicsByIDRequest",
        lambda peer, topics: (peer, topics),
    )
    data = json.loads(await chats.get_chats(include_last_message=True))
    assert data["results"][0]["last_message"]["id"] == 301
    assert client.calls == 1


@pytest.mark.asyncio
async def test_get_chats_omits_inaccessible_global_topic_top(monkeypatch):
    from datetime import datetime, timezone

    entity = _supergroup()
    inaccessible = SimpleNamespace(
        id=999, topic_id=9, date=datetime(2026, 1, 1, tzinfo=timezone.utc), out=False
    )

    class Client(DialogListClient):
        async def iter_dialogs(self):
            yield SimpleNamespace(entity=entity, message=inaccessible)

        async def __call__(self, request):
            return SimpleNamespace(topics=[SimpleNamespace(id=1, top_message=123)], messages=[])

    client = Client([])
    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "ensure_connected", lambda cl: _async_none())
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)
    monkeypatch.setattr(chats, "get_allowed_topics", lambda *args: frozenset({1}))
    data = json.loads(await chats.get_chats(include_last_message=True))
    assert "last_message" not in data["results"][0]


@pytest.mark.asyncio
async def test_get_chats_topic_lookup_floodwait_reaches_formatter_and_flood_report(
    monkeypatch,
):
    from telethon.errors import FloodWaitError
    from telegram_mcp import runtime

    entity = _supergroup()
    dialog = SimpleNamespace(entity=entity, message=None)

    class Client(DialogListClient):
        async def iter_dialogs(self):
            yield dialog

        async def __call__(self, request):
            raise FloodWaitError(request=None, capture=7)

    client = Client([])
    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "ensure_connected", lambda cl: _async_none())
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)
    monkeypatch.setattr(chats, "get_allowed_topics", lambda *args: frozenset({1}))
    formatted, reported = [], []
    original_formatter = chats.log_and_format_error

    def formatter(name, error, *args, **kwargs):
        formatted.append((name, error))
        return original_formatter(name, error, *args, **kwargs)

    monkeypatch.setattr(chats, "log_and_format_error", formatter)
    monkeypatch.setattr(
        runtime,
        "_floodgate_report_flood",
        lambda name, seconds, error=None: reported.append((name, seconds)),
    )
    result = await chats.get_chats(include_last_message=True)
    assert result.startswith("Rate limit exceeded (FloodWait)")
    assert formatted[0][0] == "get_chats"
    assert isinstance(formatted[0][1], FloodWaitError)
    assert reported == [("get_chats", 7)]


@pytest.mark.asyncio
async def test_get_chats_filters_before_page_and_stops_after_target_count(monkeypatch):
    from datetime import datetime, timezone
    from telethon.tl.types import User

    dialogs = [
        SimpleNamespace(
            entity=User(id=i, first_name=str(i), access_hash=i, phone=None, username=None),
            message=SimpleNamespace(id=1, date=datetime(2026, 1, 1, tzinfo=timezone.utc)),
        )
        for i in range(1, 5)
    ]

    class Client(DialogListClient):
        consumed = 0

        async def iter_dialogs(self):
            for dialog in dialogs:
                self.consumed += 1
                yield dialog

    client = Client(dialogs)
    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "ensure_connected", lambda cl: _async_none())
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: True)
    monkeypatch.setattr(chats, "is_chat_allowed", lambda cid, entity: cid in (2, 4))
    data = json.loads(await chats.get_chats(page=2, page_size=1, include_last_message=True))
    assert [row["chat_id"] for row in data["results"]] == [4]
    assert client.consumed == 4


@pytest.mark.asyncio
async def test_get_chats_iterator_handles_pinned_order_and_stops_at_page_size(
    monkeypatch,
):
    from telethon.tl.types import User

    dialogs = [
        SimpleNamespace(
            entity=User(id=i, first_name=str(i), access_hash=i, phone=None, username=None),
            message=None,
        )
        for i in (9, 1, 2, 3)  # pinned-style order is not assumed to be chronological
    ]

    class Client(DialogListClient):
        consumed = 0

        async def iter_dialogs(self):
            for dialog in dialogs:
                self.consumed += 1
                yield dialog

    client = Client(dialogs)
    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "ensure_connected", lambda cl: _async_none())
    monkeypatch.setattr(chats, "is_chat_allowlist_enabled", lambda: False)
    data = json.loads(await chats.get_chats(page_size=2, include_last_message=True))
    assert [row["chat_id"] for row in data["results"]] == [9, 1]
    assert client.consumed == 2
