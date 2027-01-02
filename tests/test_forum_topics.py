import json
from types import SimpleNamespace

import pytest
from telethon.tl import functions
from telethon.tl.types import Channel

from telegram_mcp.tools import chats


def _supergroup(*, forum=False):
    return Channel(
        id=12345,
        title="Hermes Topics",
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
        self.result = result or SimpleNamespace(updates=[])

    async def __call__(self, request):
        self.requests.append(request)
        return self.result


@pytest.mark.asyncio
async def test_enable_forum_topics_sends_toggle_forum_request(monkeypatch):
    entity = _supergroup(forum=False)
    client = RecordingClient()

    async def fake_resolve(chat_id, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)

    result = await chats.enable_forum_topics(chat_id=12345)

    assert result == "Forum topics enabled for Hermes Topics."
    assert len(client.requests) == 1
    request = client.requests[0]
    assert isinstance(request, functions.channels.ToggleForumRequest)
    assert request.channel is entity
    assert request.enabled is True
    assert request.tabs is True
    if hasattr(request, "sidebar"):
        assert request.sidebar is False
    assert entity.forum is True


class _ToggleForumRequestWithoutSidebar:
    def __init__(self, channel, enabled, tabs):
        self.channel = channel
        self.enabled = enabled
        self.tabs = tabs


class _ToggleForumRequestWithSidebar:
    def __init__(self, channel, enabled, tabs, sidebar=None):
        self.channel = channel
        self.enabled = enabled
        self.tabs = tabs
        self.sidebar = sidebar


@pytest.mark.asyncio
async def test_enable_forum_topics_rejects_sidebar_when_telethon_lacks_support(monkeypatch):
    entity = _supergroup(forum=False)
    client = RecordingClient()

    async def fake_resolve(chat_id, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)
    monkeypatch.setattr(
        functions.channels, "ToggleForumRequest", _ToggleForumRequestWithoutSidebar
    )

    result = await chats.enable_forum_topics(chat_id=12345, sidebar=True)

    assert result == (
        "sidebar=True is not supported by the installed Telethon version. "
        "Upgrade Telethon or omit sidebar."
    )
    assert client.requests == []
    assert entity.forum is False


@pytest.mark.asyncio
async def test_enable_forum_topics_omits_sidebar_when_telethon_lacks_support(monkeypatch):
    entity = _supergroup(forum=False)
    client = RecordingClient()

    async def fake_resolve(chat_id, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)
    monkeypatch.setattr(
        functions.channels, "ToggleForumRequest", _ToggleForumRequestWithoutSidebar
    )

    result = await chats.enable_forum_topics(chat_id=12345)

    assert result == "Forum topics enabled for Hermes Topics."
    assert len(client.requests) == 1
    request = client.requests[0]
    assert isinstance(request, _ToggleForumRequestWithoutSidebar)
    assert not hasattr(request, "sidebar")


@pytest.mark.asyncio
@pytest.mark.parametrize("sidebar", [True, False])
async def test_enable_forum_topics_passes_sidebar_when_supported(monkeypatch, sidebar):
    entity = _supergroup(forum=False)
    client = RecordingClient()

    async def fake_resolve(chat_id, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)
    monkeypatch.setattr(functions.channels, "ToggleForumRequest", _ToggleForumRequestWithSidebar)

    result = await chats.enable_forum_topics(chat_id=12345, sidebar=sidebar)

    assert result == "Forum topics enabled for Hermes Topics."
    assert len(client.requests) == 1
    request = client.requests[0]
    assert request.tabs is True
    assert request.sidebar is sidebar


@pytest.mark.asyncio
async def test_create_forum_topic_sends_raw_create_forum_topic_request(monkeypatch):
    entity = _supergroup(forum=True)
    client = RecordingClient(SimpleNamespace(updates=[SimpleNamespace(id=777)]))

    async def fake_resolve(chat_id, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)

    result = await chats.create_forum_topic(chat_id=12345, title="Dev", icon_color=0x6FB9F0)

    payload = json.loads(result)
    assert payload["results"] == [{"chat_id": -1000000012345, "topic_id": 777, "title": "Dev"}]
    assert len(client.requests) == 1
    request = client.requests[0]
    assert isinstance(request, chats.CreateForumTopicRequest)
    assert request.peer is entity
    assert request.title == "Dev"
    assert request.icon_color == 0x6FB9F0
    assert isinstance(request.random_id, int)


@pytest.mark.asyncio
async def test_create_forum_topic_requires_forum_enabled(monkeypatch):
    entity = _supergroup(forum=False)
    client = RecordingClient()

    async def fake_resolve(chat_id, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)

    result = await chats.create_forum_topic(chat_id=12345, title="Dev")

    assert result == (
        "The specified supergroup does not have forum topics enabled. "
        "Use enable_forum_topics first."
    )
    assert client.requests == []


class SequenceClient:
    def __init__(self, results):
        self.requests = []
        self.results = list(results)

    async def __call__(self, request):
        self.requests.append(request)
        return self.results.pop(0)


def _patch_client(monkeypatch, entity, client):
    async def fake_resolve(chat_id, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)


@pytest.mark.asyncio
async def test_edit_forum_topic_sends_only_changed_fields(monkeypatch):
    entity = _supergroup(forum=True)
    client = RecordingClient()
    _patch_client(monkeypatch, entity, client)

    result = await chats.edit_forum_topic(chat_id=12345, topic_id=42, title="Renamed", closed=True)

    payload = json.loads(result)
    assert payload["results"] == [
        {"chat_id": -1000000012345, "topic_id": 42, "title": "Renamed", "closed": True}
    ]
    assert len(client.requests) == 1
    request = client.requests[0]
    assert isinstance(request, functions.messages.EditForumTopicRequest)
    assert request.peer is entity
    assert request.topic_id == 42
    assert request.title == "Renamed"
    assert request.closed is True
    assert request.icon_emoji_id is None
    assert request.hidden is None


@pytest.mark.asyncio
async def test_edit_forum_topic_without_changes_sends_nothing(monkeypatch):
    entity = _supergroup(forum=True)
    client = RecordingClient()
    _patch_client(monkeypatch, entity, client)

    result = await chats.edit_forum_topic(chat_id=12345, topic_id=42)

    assert result == "Nothing to change: pass title, icon_emoji_id, closed or hidden."
    assert client.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, arguments",
    [("create_forum_topic", {"title": "Dev"}), ("edit_forum_topic", {"topic_id": 42})],
)
async def test_topic_icon_accepts_the_string_id_list_forum_topic_icons_returns(
    monkeypatch, tool, arguments
):
    client = RecordingClient(SimpleNamespace(updates=[]))
    _patch_client(monkeypatch, _supergroup(forum=True), client)

    await getattr(chats, tool)(chat_id=12345, icon_emoji_id="5368324170671202286", **arguments)

    (request,) = client.requests
    assert request.icon_emoji_id == 5368324170671202286


@pytest.mark.asyncio
async def test_edit_forum_topic_removes_the_icon_with_a_string_zero(monkeypatch):
    client = RecordingClient()
    _patch_client(monkeypatch, _supergroup(forum=True), client)

    await chats.edit_forum_topic(chat_id=12345, topic_id=42, icon_emoji_id="0")

    (request,) = client.requests
    assert request.icon_emoji_id == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, arguments",
    [("create_forum_topic", {"title": "Dev"}), ("edit_forum_topic", {"topic_id": 42})],
)
async def test_topic_icon_rejects_a_non_numeric_id(monkeypatch, tool, arguments):
    client = RecordingClient()
    _patch_client(monkeypatch, _supergroup(forum=True), client)

    result = await getattr(chats, tool)(chat_id=12345, icon_emoji_id="📰", **arguments)

    assert "Invalid icon_emoji_id" in result
    assert client.requests == []


@pytest.mark.asyncio
async def test_delete_forum_topic_repeats_until_history_is_gone(monkeypatch):
    entity = _supergroup(forum=True)
    client = SequenceClient(
        [
            SimpleNamespace(pts=1, pts_count=100, offset=7),
            SimpleNamespace(pts=2, pts_count=3, offset=0),
        ]
    )
    _patch_client(monkeypatch, entity, client)

    result = await chats.delete_forum_topic(chat_id=12345, topic_id=42)

    payload = json.loads(result)
    assert payload["results"] == [
        {"chat_id": -1000000012345, "topic_id": 42, "deleted": True, "batches": 2}
    ]
    assert len(client.requests) == 2
    for request in client.requests:
        assert isinstance(request, functions.messages.DeleteTopicHistoryRequest)
        assert request.peer is entity
        assert request.top_msg_id == 42


@pytest.mark.asyncio
async def test_delete_forum_topic_requires_forum_enabled(monkeypatch):
    entity = _supergroup(forum=False)
    client = RecordingClient()
    _patch_client(monkeypatch, entity, client)

    result = await chats.delete_forum_topic(chat_id=12345, topic_id=42)

    assert result == (
        "The specified supergroup does not have forum topics enabled. "
        "Use enable_forum_topics first."
    )
    assert client.requests == []


@pytest.mark.asyncio
async def test_list_topics_sends_get_forum_topics_request(monkeypatch):
    entity = _supergroup(forum=True)
    topic = SimpleNamespace(
        id=10,
        title="Engineering",
        total_messages=42,
        unread_count=3,
        closed=False,
        hidden=False,
        top_message=None,
    )
    client = RecordingClient(SimpleNamespace(topics=[topic], messages=[]))
    _patch_client(monkeypatch, entity, client)

    result = await chats.list_topics(chat_id=12345, limit=50, offset_topic=5, search_query="Eng")

    payload = json.loads(result)
    assert payload["results"] == [
        {
            "id": 10,
            "title": "Engineering",
            "total_messages": 42,
            "unread": 3,
            "closed": False,
            "hidden": False,
        }
    ]
    # The stub answers every page with the same single topic, so the read stops
    # on the first page that does not advance the offset.
    assert client.requests
    request = client.requests[0]
    assert isinstance(request, chats.GetForumTopicsRequest)
    assert request.channel is entity
    assert request.limit == 50
    assert request.offset_topic == 5
    assert request.q == "Eng"


@pytest.mark.asyncio
async def test_list_topics_requires_forum_enabled(monkeypatch):
    entity = _supergroup(forum=False)
    client = RecordingClient()
    _patch_client(monkeypatch, entity, client)

    result = await chats.list_topics(chat_id=12345)

    assert result == "The specified supergroup does not have forum topics enabled."
    assert client.requests == []


@pytest.mark.asyncio
async def test_list_topics_requires_supergroup(monkeypatch):
    entity = Channel(
        id=99999,
        title="Broadcast Channel",
        photo=None,
        date=None,
        creator=True,
        left=False,
        broadcast=True,
        verified=False,
        megagroup=False,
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
        forum=False,
        stories_hidden=False,
        stories_hidden_min=False,
        stories_unavailable=False,
        access_hash=67890,
    )
    client = RecordingClient()
    _patch_client(monkeypatch, entity, client)

    result = await chats.list_topics(chat_id=99999)

    assert result == "The specified chat is not a supergroup."
    assert client.requests == []


@pytest.mark.asyncio
async def test_list_topics_empty(monkeypatch):
    entity = _supergroup(forum=True)
    client = RecordingClient(SimpleNamespace(topics=[], messages=[]))
    _patch_client(monkeypatch, entity, client)

    result = await chats.list_topics(chat_id=12345)

    assert result == "No topics found for this chat."
    assert len(client.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tabs,layout", [(True, "tabs"), (False, "list")])
async def test_set_forum_layout_sends_toggle_forum_request(monkeypatch, tabs, layout):
    entity = _supergroup(forum=True)
    client = RecordingClient()

    async def fake_resolve(chat_id, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)

    result = await chats.set_forum_layout(chat_id=12345, tabs=tabs)

    assert result == f"Forum layout for Hermes Topics set to {layout}."
    assert len(client.requests) == 1
    request = client.requests[0]
    assert isinstance(request, functions.channels.ToggleForumRequest)
    assert request.channel is entity
    assert request.enabled is True
    assert request.tabs is tabs
    assert entity.forum is True
    assert entity.forum_tabs is tabs


@pytest.mark.asyncio
async def test_set_forum_layout_requires_forum(monkeypatch):
    entity = _supergroup(forum=False)
    client = RecordingClient()

    async def fake_resolve(chat_id, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)

    result = await chats.set_forum_layout(chat_id=12345, tabs=False)

    assert result == (
        "Forum topics are not enabled for Hermes Topics. " "Use enable_forum_topics first."
    )
    assert client.requests == []


@pytest.mark.asyncio
async def test_set_forum_layout_reports_unchanged_layout(monkeypatch):
    from telethon.errors import ChatNotModifiedError

    entity = _supergroup(forum=True)

    class NotModifiedClient(RecordingClient):
        async def __call__(self, request):
            self.requests.append(request)
            raise ChatNotModifiedError(request=request)

    client = NotModifiedClient()

    async def fake_resolve(chat_id, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)

    result = await chats.set_forum_layout(chat_id=12345, tabs=False)

    assert result == "Forum layout for Hermes Topics is already list."
    assert len(client.requests) == 1


@pytest.mark.asyncio
async def test_set_forum_layout_rejects_non_supergroup(monkeypatch):
    entity = _supergroup(forum=True)
    entity.megagroup = False
    client = RecordingClient()

    async def fake_resolve(chat_id, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)

    result = await chats.set_forum_layout(chat_id=12345, tabs=False)

    assert result == "The specified chat is not a supergroup."
    assert client.requests == []


@pytest.mark.asyncio
async def test_set_forum_layout_rejects_sidebar_when_telethon_lacks_support(monkeypatch):
    entity = _supergroup(forum=True)
    client = RecordingClient()

    async def fake_resolve(chat_id, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)
    monkeypatch.setattr(
        functions.channels, "ToggleForumRequest", _ToggleForumRequestWithoutSidebar
    )

    result = await chats.set_forum_layout(chat_id=12345, tabs=False, sidebar=True)

    assert result == (
        "sidebar=True is not supported by the installed Telethon version. "
        "Upgrade Telethon or omit sidebar."
    )
    assert client.requests == []


@pytest.mark.asyncio
async def test_set_forum_layout_sidebar_implies_tabs(monkeypatch):
    entity = _supergroup(forum=True)
    client = RecordingClient()

    async def fake_resolve(chat_id, cl):
        return entity

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "resolve_entity", fake_resolve)
    monkeypatch.setattr(functions.channels, "ToggleForumRequest", _ToggleForumRequestWithSidebar)

    result = await chats.set_forum_layout(chat_id=12345, tabs=False, sidebar=True)

    assert result == "Forum layout for Hermes Topics set to sidebar."
    request = client.requests[0]
    assert request.tabs is True
    assert request.sidebar is True
    assert entity.forum_tabs is True


@pytest.mark.asyncio
async def test_edit_forum_topic_reports_the_icon_id_as_a_string(monkeypatch, javascript_client):
    _patch_client(monkeypatch, _supergroup(forum=True), RecordingClient())

    result = await javascript_client(
        "edit_forum_topic", chat_id=12345, topic_id=42, icon_emoji_id="5390871221226233431"
    )

    assert result["results"][0]["icon_emoji_id"] == "5390871221226233431"
