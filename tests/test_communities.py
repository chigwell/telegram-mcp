"""Communities MCP tools on synthetic data (no network)."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon import functions, types

from telegram_mcp import runtime
from telegram_mcp.tools import communities


def community(id=1095183913239, title="Нейросельди и все-все-все", creator=True):
    return types.Community(
        id=id,
        title=title,
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 11, 14, 21, 49, 57, tzinfo=timezone.utc),
        creator=creator,
        left=False,
        min=False,
        access_hash=123,
    )


def channel(id=4400960484, title="Нейросельди - саммари", broadcast=True, megagroup=False):
    return types.Channel(
        id=id,
        title=title,
        photo=types.ChatPhotoEmpty(),
        date=datetime(2026, 11, 9, 11, 22, 50, tzinfo=timezone.utc),
        creator=True,
        left=False,
        broadcast=broadcast,
        megagroup=megagroup,
        access_hash=456,
        username="onec_neurofish_summary",
        linked_community_id=1095183913239,
    )


def participant(chats, creator_ids=None, joined_ids=None):
    return types.communities.ParticipantJoinedChats(
        creator_chat_ids=creator_ids or [],
        joined_chat_ids=joined_ids or [],
        chats=chats,
        users=[],
    )


class FakeClient:
    def __init__(self, joined, participant):
        self.joined = joined
        self.participant = participant
        self.participant_calls = 0

    async def get_me(self):
        return SimpleNamespace(id=99)

    async def __call__(self, request):
        if isinstance(request, functions.communities.GetJoinedCommunitiesRequest):
            return SimpleNamespace(chats=self.joined)
        if isinstance(request, functions.communities.GetParticipantJoinedChatsRequest):
            self.participant_calls += 1
            return self.participant
        raise AssertionError(f"unexpected request {request!r}")


@pytest.fixture
def client(monkeypatch):
    cl = FakeClient(
        joined=[community()],
        participant=participant(
            chats=[
                channel(),
                channel(2844399029, "Нейросельди в жёлтой банке (1С)", False, True),
                community(),
            ],
            creator_ids=[4400960484, 2844399029],
        ),
    )
    monkeypatch.setattr(communities, "get_client", lambda account=None: cl)

    async def connected(cl=None):
        return None

    monkeypatch.setattr(communities, "ensure_connected", connected)
    return cl


def parsed(result):
    # With an explicit account the wrapper returns the bare JSON payload.
    return json.loads(result)


@pytest.mark.asyncio
async def test_list_communities_marks_and_sanitizes(client):
    result = parsed(await communities.list_communities(account="default"))
    assert result["count"] == 1
    item = result["communities"][0]
    # Community ids are bare channel-like ids (no -100 marker).
    assert item["id"] == 1095183913239
    assert item["title"] == "Нейросельди и все-все-все"
    assert item["creator"] is True
    assert item["created"].startswith("2026-11-14")
    assert item["has_photo"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("photo", "has_photo"),
    [
        (types.ChatPhoto(photo_id=123, dc_id=2), True),
        (types.ChatPhotoEmpty(), False),
        (None, False),
    ],
)
async def test_community_tools_report_photo_presence(client, photo, has_photo):
    target = client.joined[0]
    target.photo = photo
    client.participant.chats[0].photo = photo

    _, listing = await communities.mcp.call_tool("list_communities", {"account": "default"})
    _, details = await communities.mcp.call_tool(
        "get_community_chats", {"community": target.id, "account": "default"}
    )

    assert parsed(listing["result"])["communities"][0]["has_photo"] is has_photo
    result = parsed(details["result"])
    assert result["has_photo"] is has_photo
    assert [chat["has_photo"] for chat in result["chats"]] == [has_photo, False]


@pytest.mark.asyncio
async def test_tools_handle_empty_joined_communities_response(client):
    client.joined = None

    _, listing = await communities.mcp.call_tool("list_communities", {"account": "default"})
    _, lookup = await communities.mcp.call_tool(
        "get_community_chats", {"community": 1095183913239, "account": "default"}
    )

    assert parsed(listing["result"]) == {"count": 0, "privacy_skipped": 0, "communities": []}
    assert lookup["result"].startswith("An error occurred (code: CHAT-ERR-")
    assert client.participant_calls == 0


@pytest.mark.asyncio
async def test_listed_community_id_opens_same_community_with_allowlist(client, monkeypatch):
    target = client.joined[0]
    hidden = community(id=target.id + 1, title="Hidden community")
    client.joined.insert(0, hidden)
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", {target.id, -1004400960484})

    _, listing = await communities.mcp.call_tool("list_communities", {"account": "default"})

    result = parsed(listing["result"])
    assert result["count"] == result["privacy_skipped"] == 1
    (listed,) = result["communities"]
    assert listed["id"] == target.id

    _, details = await communities.mcp.call_tool(
        "get_community_chats", {"community": listed["id"], "account": "default"}
    )

    opened = parsed(details["result"])
    assert {key: opened[key] for key in listed} == listed
    assert [chat["id"] for chat in opened["chats"]] == [-1004400960484]
    assert client.participant_calls == 1


@pytest.mark.asyncio
async def test_get_community_chats_lists_member_chats_without_umbrella(client):
    result = parsed(await communities.get_community_chats("Нейросельди", account="default"))
    assert result["title"] == "Нейросельди и все-все-все"
    ids = [chat["id"] for chat in result["chats"]]
    # The Community umbrella object must not appear as its own chat entry.
    assert 1095183913239 not in ids
    assert ids == [-1004400960484, -1002844399029]
    roles = {chat["id"]: chat["role_in_community"] for chat in result["chats"]}
    assert roles[-1004400960484] == "creator"
    assert roles[-1002844399029] == "creator"
    kinds = {chat["id"]: chat["type"] for chat in result["chats"]}
    assert kinds[-1004400960484] == "channel"
    assert kinds[-1002844399029] == "group"


@pytest.mark.asyncio
async def test_get_community_chats_reports_roles_in_chat_order(client):
    chats = client.participant.chats
    first, second = chats[:2]
    third = channel(1234567890, "Role unknown")
    chats.insert(2, third)
    client.participant.creator_chat_ids = [second.id, second.id]
    client.participant.joined_chat_ids = [first.id, second.id]

    result = parsed(await communities.get_community_chats(1095183913239, account="default"))

    assert [(chat["raw_id"], chat["role_in_community"]) for chat in result["chats"]] == [
        (first.id, "member"),
        (second.id, "creator"),
        (third.id, "unknown"),
    ]
    assert client.participant_calls == 1


@pytest.mark.asyncio
async def test_get_community_chats_skips_tagged_umbrella_without_counting_it(client):
    client.participant.chats.insert(0, SimpleNamespace(id=123, _="Community"))

    result = parsed(await communities.get_community_chats(1095183913239, account="default"))

    assert [chat["id"] for chat in result["chats"]] == [-1004400960484, -1002844399029]
    assert result["privacy_skipped"] == 0
    assert client.participant_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identifier",
    [1095183913239, -2095183913239, "  -1001095183913239  ", "  нЕЙРОСЕЛЬДИ  "],
)
async def test_get_community_chats_accepts_marked_and_bare_ids_and_titles(client, identifier):
    result = parsed(await communities.get_community_chats(identifier, account="default"))
    assert result["title"] == "Нейросельди и все-все-все"
    assert client.participant_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "titles, wanted, expected",
    [
        (["Workshop", "Work"], "Work", "Work"),
        (["Workshop", " WORK "], "  work ", "WORK"),
        (["Work", "Workshop"], "Work", "Work"),
        (["Homework", "Workshop"], "work", "Homework"),
    ],
    ids=["exact-second", "case-and-spaces", "exact-first", "substring-only"],
)
async def test_get_community_chats_prefers_an_exact_title(client, titles, wanted, expected):
    client.joined = [community(id=10 + i, title=title) for i, title in enumerate(titles)]

    result = parsed(await communities.get_community_chats(wanted, account="default"))

    assert result["title"].strip() == expected
    assert client.participant_calls == 1


@pytest.mark.asyncio
async def test_get_community_chats_reports_unknown_community(client):
    result = await communities.get_community_chats("Нет такого сообщества", account="default")
    # Errors are redacted to stable codes, e.g. CHAT-ERR-225.
    assert result.startswith("An error occurred (code: CHAT-ERR-")


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["", "  нЕЙРОСЕЛЬДИ  "])
async def test_get_community_chats_generic_refusal_for_title_lookup(
    client, monkeypatch, identifier
):
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", {9999})

    # Title queries, including the empty prefix, must never reveal a restricted community's id.
    refused = await communities.get_community_chats(identifier, account="default")
    assert "restricted by privacy policy" in refused
    assert "TELEGRAM_ALLOWED_CHAT_IDS" in refused
    assert "1095183913239" not in refused
    assert client.participant_calls == 0

    # The numeric form may name the id: the caller already supplied it.
    refused_by_id = await communities.get_community_chats(
        "  -1001095183913239  ", account="default"
    )
    assert "restricted by privacy policy" in refused_by_id
    assert "1095183913239" in refused_by_id
    assert client.participant_calls == 0


@pytest.mark.asyncio
async def test_get_community_chats_respects_privacy_filters(client, monkeypatch):
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)

    # The community is not in the allowlist: refuse before any chat is fetched.
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", {9999})
    refused = await communities.get_community_chats(1095183913239, account="default")
    assert "restricted by privacy policy" in refused
    assert "TELEGRAM_ALLOWED_CHAT_IDS" in refused
    assert client.participant_calls == 0

    # With the community allowed, the chats are fetched; member chats outside the
    # allowlist are still skipped one by one.
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", {1095183913239, -1004400960484})
    result = parsed(await communities.get_community_chats(1095183913239, account="default"))
    assert result["title"] == "Нейросельди и все-все-все"
    assert result["privacy_skipped"] == 1
    assert [chat["id"] for chat in result["chats"]] == [-1004400960484]
    assert client.participant_calls == 1
