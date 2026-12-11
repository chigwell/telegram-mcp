"""Unit tests for the channel and message statistics tools."""

import inspect
import json
import math
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon import functions, types, utils
from telethon.errors.rpcerrorlist import (
    ChannelPrivateError,
    ChatAdminRequiredError,
    FloodWaitError,
    GraphExpiredReloadError,
    StatsMigrateError,
)
from telethon.tl.types import stats as stats_types

from telegram_mcp.runtime import mcp
from telegram_mcp.tools import stats
from telegram_mcp.tools.stats import get_channel_stats, get_message_stats

_get_channel_stats = inspect.unwrap(get_channel_stats)
_get_message_stats = inspect.unwrap(get_message_stats)

CHANNEL = types.Channel(
    id=1234567890,
    title="Example channel",
    photo=types.ChatPhotoEmpty(),
    date=None,
    broadcast=True,
    access_hash=111,
)
CHANNEL_ID = -1001234567890
SUPERGROUP = types.Channel(
    id=1234567891,
    title="Example group",
    photo=types.ChatPhotoEmpty(),
    date=None,
    megagroup=True,
    access_hash=222,
)
USER = types.User(id=5, first_name="Someone")

HOME_DC = 2
DAY = 86_400_000
NOV_1 = int(datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp() * 1000)
FLOOD_PREFIX = "Rate limit exceeded (FloodWait)"


def graph(columns, names, kinds=None, **flags):
    data = {"columns": columns, "names": names, "types": kinds or {}, **flags}
    return types.StatsGraph(json=types.DataJSON(data=json.dumps(data)))


def abs_value(current, previous):
    return types.StatsAbsValueAndPrev(current=current, previous=previous)


def broadcast_stats():
    empty = abs_value(0.0, 0.0)
    return stats_types.BroadcastStats(
        period=types.StatsDateRangeDays(
            min_date=datetime(2026, 11, 1, tzinfo=timezone.utc),
            max_date=datetime(2026, 11, 7, tzinfo=timezone.utc),
        ),
        followers=abs_value(5000.0, 4900.0),
        views_per_post=abs_value(800.0, 1000.0),
        shares_per_post=abs_value(10.0, 12.5),
        reactions_per_post=abs_value(30.0, 25.0),
        views_per_story=empty,
        shares_per_story=empty,
        reactions_per_story=empty,
        enabled_notifications=types.StatsPercentValue(part=600.0, total=5000.0),
        growth_graph=graph(
            [["x", NOV_1, NOV_1 + DAY], ["y0", 4990, 5000]],
            {"y0": "Total followers"},
            {"x": "x", "y0": "line"},
        ),
        followers_graph=graph(
            [["x", NOV_1, NOV_1 + DAY], ["y0", 12, 8], ["y1", 3, 7]],
            {"y0": "Joined", "y1": "Left"},
            {"x": "x", "y0": "line", "y1": "line"},
        ),
        mute_graph=types.StatsGraphAsync(token="mute-token"),
        top_hours_graph=graph(
            [["x", 0, 1, 2], ["y0", 5, 3, 1]], {"y0": "Views"}, {"x": "x", "y0": "line"}
        ),
        interactions_graph=types.StatsGraphError(error="Not enough data to display."),
        iv_interactions_graph=types.StatsGraphAsync(token="iv-token"),
        views_by_source_graph=types.StatsGraphAsync(token="sources-token"),
        new_followers_by_source_graph=types.StatsGraphAsync(token="new-token"),
        languages_graph=types.StatsGraphAsync(token="languages-token"),
        reactions_by_emotion_graph=types.StatsGraphAsync(token="reactions-token"),
        story_interactions_graph=types.StatsGraphAsync(token="story-token"),
        story_reactions_by_emotion_graph=types.StatsGraphAsync(token="story-reactions-token"),
        recent_posts_interactions=[
            types.PostInteractionCountersMessage(msg_id=42, views=900, forwards=7, reactions=15),
            types.PostInteractionCountersStory(story_id=3, views=100, forwards=1, reactions=2),
        ],
    )


def megagroup_stats():
    return stats_types.MegagroupStats(
        period=types.StatsDateRangeDays(
            min_date=datetime(2026, 11, 1, tzinfo=timezone.utc),
            max_date=datetime(2026, 11, 7, tzinfo=timezone.utc),
        ),
        members=abs_value(900.0, 880.0),
        messages=abs_value(450.0, 400.0),
        viewers=abs_value(300.0, 310.0),
        posters=abs_value(40.0, 35.0),
        growth_graph=graph([["x", NOV_1], ["y0", 900]], {"y0": "Total members"}),
        members_graph=graph([["x", NOV_1], ["y0", 5], ["y1", 1]], {"y0": "Joined", "y1": "Left"}),
        new_members_by_source_graph=types.StatsGraphAsync(token="new-members-token"),
        languages_graph=types.StatsGraphAsync(token="languages-token"),
        messages_graph=graph([["x", NOV_1], ["y0", 60]], {"y0": "Messages"}),
        actions_graph=types.StatsGraphAsync(token="actions-token"),
        top_hours_graph=types.StatsGraphAsync(token="hours-token"),
        weekdays_graph=types.StatsGraphAsync(token="weekdays-token"),
        top_posters=[
            types.StatsGroupTopPoster(user_id=7, messages=120, avg_chars=48),
            types.StatsGroupTopPoster(user_id=10, messages=3, avg_chars=20),
        ],
        top_admins=[types.StatsGroupTopAdmin(user_id=8, deleted=3, kicked=1, banned=0)],
        top_inviters=[types.StatsGroupTopInviter(user_id=9, invitations=4)],
        users=[
            types.User(id=7, first_name="Ann", last_name="Lee"),
            types.User(id=8, deleted=True),
            types.User(id=9),
        ],
    )


class FakeSender:
    def __init__(self, client):
        self.client = client

    async def send(self, request):
        self.client.stats_dc_requests.append(request)
        return self.client.answer(request)


class FakeStatsClient:
    """Telegram stand-in: answers getFullChannel, the stats requests and
    loadAsyncGraph, and records which DC each request went to."""

    def __init__(
        self,
        stats_result,
        *,
        async_graphs=None,
        can_view_stats=True,
        stats_dc=HOME_DC,
        migrate_to=None,
        lost_borrowed_senders=False,
    ):
        self.session = SimpleNamespace(dc_id=HOME_DC)
        self.full_chat = SimpleNamespace(can_view_stats=can_view_stats, stats_dc=stats_dc)
        self.stats_result = stats_result
        self.async_graphs = async_graphs or {}
        self.migrate_to = migrate_to
        self.home_requests = []
        self.stats_dc_requests = []
        self.borrowed = []
        self.returned = 0
        self.lost_borrowed_senders = lost_borrowed_senders

    def answer(self, request):
        if isinstance(request, functions.stats.LoadAsyncGraphRequest):
            result = self.async_graphs[request.token]
        else:
            result = self.stats_result
        if isinstance(result, Exception):
            raise result
        return result

    async def __call__(self, request):
        self.home_requests.append(request)
        if isinstance(request, functions.channels.GetFullChannelRequest):
            return SimpleNamespace(full_chat=self.full_chat)
        if self.migrate_to is not None:
            raise StatsMigrateError(request=request, capture=self.migrate_to)
        return self.answer(request)

    async def get_input_entity(self, entity):
        return utils.get_input_peer(entity)

    async def _borrow_exported_sender(self, dc):
        self.borrowed.append(dc)
        return FakeSender(self)

    async def _return_exported_sender(self, sender):
        self.returned += 1
        if self.lost_borrowed_senders:
            # Telethon drops its borrowed senders when the client disconnects.
            raise KeyError(4)

    def stats_requests(self):
        return [
            type(r).__name__
            for r in self.home_requests + self.stats_dc_requests
            if not isinstance(r, functions.channels.GetFullChannelRequest)
        ]


@pytest.fixture
def use_client(monkeypatch):
    # A developer's .env must not restrict which chats these tests may read.
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS", raising=False)

    def install(client, entity=CHANNEL):
        async def resolve(chat_id, cl):
            return entity

        async def connected(cl):
            return None

        monkeypatch.setattr(stats, "get_client", lambda account=None: client)
        monkeypatch.setattr(stats, "ensure_connected", connected)
        monkeypatch.setattr(stats, "resolve_entity", resolve)
        return client

    return install


# ---------------------------------------------------------------------------
# get_channel_stats: result shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_stats_summary_and_default_graphs(use_client):
    mute = graph(
        [["x", NOV_1], ["y0", 3], ["y1", 1]],
        {"y0": "Muted", "y1": "Unmuted"},
        {"x": "x", "y0": "bar", "y1": "bar"},
        stacked=True,
    )
    client = use_client(FakeStatsClient(broadcast_stats(), async_graphs={"mute-token": mute}))

    _, response = await mcp.call_tool("get_channel_stats", {"chat_id": CHANNEL_ID})
    result = json.loads(response["result"])

    assert result["chat_id"] == CHANNEL_ID
    assert result["type"] == "channel"
    assert result["period"] == {
        "min_date": "2026-11-01T00:00:00+00:00",
        "max_date": "2026-11-07T00:00:00+00:00",
    }
    assert result["values"]["followers"] == {"current": 5000, "previous": 4900}
    assert result["values"]["shares_per_post"] == {"current": 10, "previous": 12.5}
    assert result["enabled_notifications"] == {"part": 600, "total": 5000, "percent": 12.0}

    assert list(result["graphs"]) == ["growth", "followers", "mute", "interactions"]
    assert result["graphs"]["followers"] == {
        "type": "line",
        "x": ["2026-11-01T00:00:00+00:00", "2026-11-02T00:00:00+00:00"],
        "series": [{"name": "Joined", "values": [12, 8]}, {"name": "Left", "values": [3, 7]}],
    }
    assert result["graphs"]["mute"]["stacked"] is True
    assert result["graphs"]["mute"]["type"] == "bar"
    assert result["graphs"]["interactions"] == {"error": "Not enough data to display."}
    assert "languages" in result["available_graphs"]

    assert result["recent_posts"] == [
        {"message_id": 42, "views": 900, "forwards": 7, "reactions": 15}
    ]
    assert result["recent_stories"] == [
        {"story_id": 3, "views": 100, "forwards": 1, "reactions": 2}
    ]
    # Only the deferred graph among the defaults costs a request.
    assert client.stats_requests() == ["GetBroadcastStatsRequest", "LoadAsyncGraphRequest"]
    assert client.borrowed == []


@pytest.mark.asyncio
async def test_channel_stats_keeps_recent_interactions_in_order_by_type(use_client):
    telegram_stats = broadcast_stats()
    post, story = telegram_stats.recent_posts_interactions
    telegram_stats.recent_posts_interactions = [
        story,
        post,
        object(),
        types.PostInteractionCountersStory(story_id=1, views=50, forwards=0, reactions=0),
        types.PostInteractionCountersMessage(msg_id=2, views=75, forwards=0, reactions=1),
    ]
    client = use_client(FakeStatsClient(telegram_stats))

    _, response = await mcp.call_tool("get_channel_stats", {"chat_id": CHANNEL_ID, "graphs": []})
    result = json.loads(response["result"])

    assert [entry["message_id"] for entry in result["recent_posts"]] == [42, 2]
    assert [entry["story_id"] for entry in result["recent_stories"]] == [3, 1]
    assert client.stats_requests() == ["GetBroadcastStatsRequest"]


@pytest.mark.asyncio
async def test_supergroup_stats_use_megagroup_request(use_client):
    client = use_client(FakeStatsClient(megagroup_stats()), entity=SUPERGROUP)

    _, response = await mcp.call_tool("get_channel_stats", {"chat_id": SUPERGROUP.id})
    result = json.loads(response["result"])

    assert client.stats_requests() == ["GetMegagroupStatsRequest"]
    assert result["type"] == "supergroup"
    assert result["values"]["members"] == {"current": 900, "previous": 880}
    assert "enabled_notifications" not in result
    assert list(result["graphs"]) == ["growth", "members", "messages"]
    assert result["top_posters"] == [
        {"user_id": 7, "name": "Ann Lee", "messages": 120, "avg_chars": 48},
        {"user_id": 10, "name": None, "messages": 3, "avg_chars": 20},
    ]
    assert result["top_admins"][0]["name"] == "Deleted Account"
    assert result["top_inviters"] == [{"user_id": 9, "name": None, "invitations": 4}]


# ---------------------------------------------------------------------------
# get_channel_stats: choosing graphs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_stats_loads_only_requested_graphs(use_client):
    client = use_client(FakeStatsClient(broadcast_stats()))

    result = json.loads(
        await _get_channel_stats(chat_id=CHANNEL_ID, graphs=["top_hours", "top_hours"])
    )

    assert list(result["graphs"]) == ["top_hours"]
    # Hours of the day are not timestamps and stay as Telegram sent them.
    assert result["graphs"]["top_hours"]["x"] == [0, 1, 2]
    assert client.stats_requests() == ["GetBroadcastStatsRequest"]


@pytest.mark.asyncio
async def test_channel_stats_empty_graph_list_loads_none(use_client):
    client = use_client(FakeStatsClient(broadcast_stats()))

    result = json.loads(await _get_channel_stats(chat_id=CHANNEL_ID, graphs=[]))

    assert result["graphs"] == {}
    assert client.stats_requests() == ["GetBroadcastStatsRequest"]


@pytest.mark.asyncio
async def test_unknown_graph_is_refused_before_any_request(use_client):
    client = use_client(FakeStatsClient(broadcast_stats()))

    result = await _get_channel_stats(chat_id=CHANNEL_ID, graphs=["followers", "nope"])

    assert result.startswith("Error: no graph(s) nope for channels.")
    assert "growth, followers, mute" in result
    assert client.home_requests == []


@pytest.mark.asyncio
async def test_requested_graph_telegram_did_not_send(use_client):
    result_stats = megagroup_stats()
    result_stats.languages_graph = None
    client = use_client(FakeStatsClient(result_stats), entity=SUPERGROUP)

    _, rejected = await mcp.call_tool(
        "get_channel_stats", {"chat_id": SUPERGROUP.id, "graphs": ["unknown"]}
    )
    assert rejected["result"] == (
        "Error: no graph(s) unknown for supergroups. Available: growth, members, "
        "new_members_by_source, languages, messages, actions, top_hours, weekdays."
    )
    assert client.home_requests == []

    _, accepted = await mcp.call_tool(
        "get_channel_stats", {"chat_id": SUPERGROUP.id, "graphs": ["languages"]}
    )
    result = json.loads(accepted["result"])
    assert result["graphs"]["languages"] == {"error": "Telegram did not return this graph."}
    assert result["available_graphs"] == [
        "growth",
        "members",
        "new_members_by_source",
        "messages",
        "actions",
        "top_hours",
        "weekdays",
    ]
    assert client.stats_requests() == ["GetMegagroupStatsRequest"]


# ---------------------------------------------------------------------------
# Graph decoding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_graph_lines_with_the_same_name_both_survive(use_client):
    result_stats = broadcast_stats()
    result_stats.languages_graph = graph(
        [["x", NOV_1], ["y0", 70], ["y1", 30]],
        {"y0": "Other", "y1": "Other"},
        {"x": "x", "y0": "area", "y1": "area"},
        percentage=True,
        stacked=True,
    )
    use_client(FakeStatsClient(result_stats))

    result = json.loads(await _get_channel_stats(chat_id=CHANNEL_ID, graphs=["languages"]))

    languages = result["graphs"]["languages"]
    assert languages["series"] == [
        {"name": "Other", "values": [70]},
        {"name": "Other", "values": [30]},
    ]
    assert languages["type"] == "area"
    assert languages["percentage"] is True


@pytest.mark.asyncio
async def test_non_finite_numbers_become_null(use_client):
    result_stats = broadcast_stats()
    result_stats.followers = abs_value(math.nan, math.inf)
    result_stats.growth_graph = graph([["x", NOV_1], ["y0", 1.5]], {"y0": "Total"})
    result_stats.growth_graph.json.data = result_stats.growth_graph.json.data.replace("1.5", "NaN")
    use_client(FakeStatsClient(result_stats))

    raw = await _get_channel_stats(chat_id=CHANNEL_ID, graphs=["growth"])

    assert "NaN" not in raw and "Infinity" not in raw
    result = json.loads(raw)
    assert result["values"]["followers"] == {"current": None, "previous": None}
    assert result["graphs"]["growth"]["series"] == [{"name": "Total", "values": [None]}]


@pytest.mark.asyncio
async def test_non_time_x_values_are_cleaned_too(use_client):
    result_stats = broadcast_stats()
    result_stats.top_hours_graph.json.data = json.dumps(
        {"columns": [["x", 0, 1.0, 2], ["y0", 5, 3, 1]], "names": {"y0": "Views"}}
    ).replace("2]", "NaN]")
    use_client(FakeStatsClient(result_stats))

    raw = await _get_channel_stats(chat_id=CHANNEL_ID, graphs=["top_hours"])

    assert "NaN" not in raw
    assert json.loads(raw)["graphs"]["top_hours"]["x"] == [0, 1, None]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken",
    [
        types.StatsGraph(json=types.DataJSON(data="not json")),
        graph([["x", 10**20], ["y0", 1]], {"y0": "Total"}),  # past any datetime
        graph([{"x": 1}], {}),
        graph([["x", NOV_1], ["y0", 1], "garbage"], {"y0": "Total"}),
    ],
)
async def test_unreadable_graph_fails_only_that_graph(use_client, broken):
    result_stats = broadcast_stats()
    result_stats.growth_graph = broken
    use_client(FakeStatsClient(result_stats))

    result = json.loads(
        await _get_channel_stats(chat_id=CHANNEL_ID, graphs=["growth", "followers"])
    )

    assert set(result["graphs"]["growth"]) == {"error"}
    assert result["graphs"]["followers"]["series"][0]["values"] == [12, 8]


# ---------------------------------------------------------------------------
# Statistics DC
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stats_requests_go_to_the_stats_dc_on_one_sender(use_client):
    mute = graph([["x", NOV_1], ["y0", 3]], {"y0": "Muted"})
    client = use_client(
        FakeStatsClient(broadcast_stats(), async_graphs={"mute-token": mute}, stats_dc=4)
    )

    result = json.loads(await _get_channel_stats(chat_id=CHANNEL_ID))

    assert result["graphs"]["mute"]["series"] == [{"name": "Muted", "values": [3]}]
    assert client.borrowed == [4]
    assert [type(r).__name__ for r in client.stats_dc_requests] == [
        "GetBroadcastStatsRequest",
        "LoadAsyncGraphRequest",
    ]
    assert [type(r).__name__ for r in client.home_requests] == ["GetFullChannelRequest"]
    assert client.returned == 1


@pytest.mark.asyncio
async def test_stats_migrate_error_moves_the_call_to_that_dc(use_client):
    mute = graph([["x", NOV_1], ["y0", 3]], {"y0": "Muted"})
    client = use_client(
        FakeStatsClient(
            broadcast_stats(), async_graphs={"mute-token": mute}, stats_dc=None, migrate_to=5
        )
    )

    result = json.loads(await _get_channel_stats(chat_id=CHANNEL_ID, graphs=["mute"]))

    assert result["values"]["followers"]["current"] == 5000
    assert result["graphs"]["mute"]["series"] == [{"name": "Muted", "values": [3]}]
    # Later requests in the call reuse the one sender the migration borrowed.
    assert client.borrowed == [5]
    assert [type(r).__name__ for r in client.stats_dc_requests] == [
        "GetBroadcastStatsRequest",
        "LoadAsyncGraphRequest",
    ]
    assert client.returned == 1


@pytest.mark.asyncio
async def test_stats_dc_requests_carry_a_resolved_input_channel(use_client):
    client = use_client(FakeStatsClient(broadcast_stats(), stats_dc=4))

    await _get_channel_stats(chat_id=CHANNEL_ID, graphs=[])

    request = client.stats_dc_requests[0]
    assert isinstance(request.channel, types.InputChannel)
    assert (request.channel.channel_id, request.channel.access_hash) == (1234567890, 111)


@pytest.mark.asyncio
async def test_result_survives_a_client_that_dropped_its_senders(use_client):
    use_client(FakeStatsClient(broadcast_stats(), stats_dc=4, lost_borrowed_senders=True))

    result = json.loads(await _get_channel_stats(chat_id=CHANNEL_ID, graphs=[]))

    assert result["values"]["followers"]["current"] == 5000


@pytest.mark.asyncio
async def test_borrowed_sender_is_returned_when_the_request_fails(use_client):
    client = use_client(FakeStatsClient(ChannelPrivateError(request=None), stats_dc=4))

    result = await _get_channel_stats(chat_id=CHANNEL_ID)

    assert result.startswith("An error occurred")
    assert client.borrowed == [4]
    assert client.returned == 1


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        GraphExpiredReloadError(request=None),
        ConnectionError("dropped"),
        ChatAdminRequiredError(request=None),
    ],
)
async def test_graph_that_fails_to_load_fails_only_that_graph(use_client, failure):
    use_client(FakeStatsClient(broadcast_stats(), async_graphs={"mute-token": failure}))

    result = json.loads(await _get_channel_stats(chat_id=CHANNEL_ID))

    assert result["graphs"]["mute"]["error"].startswith("An error occurred")
    assert "dropped" not in result["graphs"]["mute"]["error"]
    assert result["graphs"]["followers"]["series"][0]["values"] == [12, 8]


@pytest.mark.asyncio
async def test_flood_wait_while_loading_a_graph_is_reported(use_client):
    flood = FloodWaitError(request=None, capture=30)
    use_client(FakeStatsClient(broadcast_stats(), async_graphs={"mute-token": flood}))

    result = await _get_channel_stats(chat_id=CHANNEL_ID)

    assert result.startswith(FLOOD_PREFIX)


@pytest.mark.asyncio
async def test_flood_wait_on_the_stats_request_is_reported(use_client):
    use_client(FakeStatsClient(FloodWaitError(request=None, capture=30)))

    result = await _get_channel_stats(chat_id=CHANNEL_ID)

    assert result.startswith(FLOOD_PREFIX)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("get_channel_stats", {}), ("get_message_stats", {"message_id": 42})],
)
async def test_missing_stats_access_stops_after_full_channel(use_client, tool, arguments):
    client = use_client(FakeStatsClient(None, can_view_stats=False, stats_dc=4))

    _, response = await mcp.call_tool(tool, {"chat_id": CHANNEL_ID, **arguments})

    assert response["result"].startswith(
        f"Error: this account cannot view statistics for {CHANNEL_ID}."
    )
    assert [type(request) for request in client.home_requests] == [
        functions.channels.GetFullChannelRequest
    ]
    assert client.stats_requests() == []
    assert client.borrowed == []


@pytest.mark.asyncio
async def test_channel_stats_admin_required(use_client):
    client = use_client(FakeStatsClient(ChatAdminRequiredError(request=None), stats_dc=4))

    result = await get_channel_stats(chat_id=CHANNEL_ID)

    assert result.startswith("Error: this account cannot view statistics")
    assert client.stats_requests() == ["GetBroadcastStatsRequest"]
    assert client.returned == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entity",
    [
        USER,
        types.Channel(id=1234567892, title="Neither", photo=types.ChatPhotoEmpty(), date=None),
    ],
)
async def test_channel_stats_rejects_other_chats(use_client, entity):
    client = use_client(FakeStatsClient(broadcast_stats()), entity=entity)

    _, response = await mcp.call_tool(
        "get_channel_stats", {"chat_id": entity.id, "graphs": ["unknown"]}
    )

    assert (
        response["result"] == "Error: statistics are only available for channels and supergroups."
    )
    assert client.home_requests == []


# ---------------------------------------------------------------------------
# get_message_stats
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_message_stats_views_and_reactions(use_client):
    hour = 3_600_000
    client = use_client(
        FakeStatsClient(
            stats_types.MessageStats(
                views_graph=graph(
                    [["x", NOV_1 + 9 * hour, NOV_1 + 10 * hour], ["y0", 400, 150]],
                    {"y0": "Views"},
                    {"x": "x", "y0": "line"},
                ),
                reactions_by_emotion_graph=types.StatsGraphAsync(token="reactions-token"),
            ),
            async_graphs={"reactions-token": graph([["x", NOV_1], ["y0", 9]], {"y0": "👍"})},
            stats_dc=4,
        )
    )

    _, response = await mcp.call_tool(
        "get_message_stats", {"chat_id": CHANNEL_ID, "message_id": 42}
    )
    result = json.loads(response["result"])

    request = client.stats_dc_requests[0]
    assert isinstance(request, functions.stats.GetMessageStatsRequest)
    assert request.msg_id == 42
    assert result["message_id"] == 42
    assert result["graphs"]["views"] == {
        "type": "line",
        "x": ["2026-11-01T09:00:00+00:00", "2026-11-01T10:00:00+00:00"],
        "series": [{"name": "Views", "values": [400, 150]}],
    }
    assert result["graphs"]["reactions_by_emotion"]["series"] == [{"name": "👍", "values": [9]}]
    assert client.returned == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected_tokens"),
    [
        (GraphExpiredReloadError(request=None), ["views", "reactions"]),
        (FloodWaitError(request=None, capture=30), ["views"]),
    ],
)
async def test_message_stats_loads_graphs_in_order_after_failure(
    use_client, failure, expected_tokens
):
    client = use_client(
        FakeStatsClient(
            stats_types.MessageStats(
                views_graph=types.StatsGraphAsync(token="views"),
                reactions_by_emotion_graph=types.StatsGraphAsync(token="reactions"),
            ),
            async_graphs={
                "views": failure,
                "reactions": graph([["x", NOV_1], ["y0", 9]], {"y0": "👍"}),
            },
            stats_dc=4,
        )
    )

    _, response = await mcp.call_tool(
        "get_message_stats", {"chat_id": CHANNEL_ID, "message_id": 42}
    )

    assert [request.token for request in client.stats_dc_requests[1:]] == expected_tokens
    assert client.returned == 1
    if isinstance(failure, FloodWaitError):
        assert response["result"].startswith(FLOOD_PREFIX)
    else:
        graphs = json.loads(response["result"])["graphs"]
        assert list(graphs) == ["views", "reactions_by_emotion"]
        assert graphs["views"]["error"].startswith("An error occurred")
        assert graphs["reactions_by_emotion"]["series"] == [{"name": "👍", "values": [9]}]


@pytest.mark.asyncio
async def test_message_stats_rejects_a_supergroup(use_client):
    client = use_client(FakeStatsClient(None), entity=SUPERGROUP)

    _, response = await mcp.call_tool(
        "get_message_stats", {"chat_id": SUPERGROUP.id, "message_id": 42}
    )

    assert response["result"] == "Error: message statistics are only available for channel posts."
    assert client.home_requests == []


@pytest.mark.asyncio
async def test_message_stats_without_stats_access(use_client):
    client = use_client(FakeStatsClient(ChatAdminRequiredError(request=None), stats_dc=4))

    result = await get_message_stats(chat_id=CHANNEL_ID, message_id=42)

    assert result.startswith("Error: this account cannot view statistics")
    assert client.stats_requests() == ["GetMessageStatsRequest"]
    assert client.returned == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("message_id", [0, -5, True, 2**31])
async def test_message_stats_rejects_bad_message_id(use_client, message_id):
    client = use_client(FakeStatsClient(None))

    result = await _get_message_stats(chat_id=CHANNEL_ID, message_id=message_id)

    assert result == "Error: message_id must be a positive integer."
    assert client.home_requests == []


# ---------------------------------------------------------------------------
# Chat access and registration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_stats_respects_chat_allowlist(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "-100111")

    result = await get_channel_stats(chat_id=CHANNEL_ID)

    assert "restricted by privacy policy" in result


@pytest.mark.asyncio
async def test_blocked_chat_given_by_username_is_refused(use_client, monkeypatch):
    client = use_client(FakeStatsClient(broadcast_stats()))
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", str(CHANNEL_ID))

    result = await _get_message_stats(chat_id="example_channel", message_id=42)

    assert "restricted by privacy policy" in result
    assert client.home_requests == []


def test_stats_tools_are_registered_read_only():
    registered = {t.name: t for t in mcp._tool_manager.list_tools()}

    for name in ("get_channel_stats", "get_message_stats"):
        assert registered[name].annotations.readOnlyHint is True
        assert registered[name].annotations.idempotentHint is True
    assert stats.__all__ == ["get_channel_stats", "get_message_stats"]
