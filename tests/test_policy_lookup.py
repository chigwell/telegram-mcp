"""Lookups for access rules that name a chat by username."""

import pytest
from telethon import functions, types
from telethon.errors import FloodWaitError
from telethon.sessions import MemorySession

from telegram_mcp import folder_allowlist, policy_lookup, runtime

CHANNEL_MARK = -1000000000000


def make_user(user_id, username=None, **fields):
    return types.User(id=user_id, username=username, access_hash=user_id, **fields)


def make_channel(channel_id, username=None, **fields):
    return types.Channel(
        id=channel_id,
        title="Channel",
        photo=types.ChatPhotoEmpty(),
        date=None,
        username=username,
        access_hash=channel_id,
        **fields,
    )


class FakeClient:
    """Answers users.getUsers and channels.getChannels, and records what was asked."""

    def __init__(self, *entities, known=None, error=None, error_after=0):
        self.entities = entities
        self.session = MemorySession()
        self.session.process_entities(list(entities if known is None else known))
        self.error = error
        self.error_after = error_after
        self.requests = []

    async def __call__(self, request):
        self.requests.append(request)
        if self.error and len(self.requests) > self.error_after:
            raise self.error
        if isinstance(request, functions.users.GetUsersRequest):
            users = {e.id: e for e in self.entities if isinstance(e, types.User)}
            return [users.get(i.user_id, types.UserEmpty(i.user_id)) for i in request.id]
        assert isinstance(request, functions.channels.GetChannelsRequest)
        ids = {i.channel_id for i in request.id}
        chats = [e for e in self.entities if not isinstance(e, types.User) and e.id in ids]
        return types.messages.Chats(chats=chats)


@pytest.fixture(autouse=True)
def policy(monkeypatch):
    for name in ("ALLOWED_CHAT_IDS", "BLOCKED_CHAT_IDS", "ALLOWED_FOLDERS"):
        monkeypatch.delenv(f"TELEGRAM_{name}", raising=False)
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", None)
    monkeypatch.setattr(folder_allowlist, "_members", {})

    async def connected(client):
        return None

    monkeypatch.setattr(runtime, "ensure_connected", connected)

    def set_policy(allowed=None, blocked=None):
        for name, value in (("ALLOWED", allowed), ("BLOCKED", blocked)):
            if value:
                monkeypatch.setenv(f"TELEGRAM_{name}_CHAT_IDS", value)

    return set_policy


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allowed", "blocked", "looked_up", "shown"),
    [
        (None, None, [], {1, 2, 3, -5}),
        ("1,-5", None, [], {1, -5}),
        (None, "1", [], {2, 3, -5}),
        # Only a username can decide about the others. A basic group (-5) has none.
        ("1,@Bob", None, [2, 3], {1, 2}),
        (None, "1,@bob", [2, 3], {3, -5}),
        ("1,2", "@bob", [1, 2], {1}),
    ],
)
async def test_only_chats_a_username_decides_about_are_looked_up(
    policy, allowed, blocked, looked_up, shown
):
    policy(allowed, blocked)
    client = FakeClient(make_user(1, "alice"), make_user(2, "bob"), make_user(3, "carol"))

    assert await policy_lookup.shown_chat_ids(client, [1, 2, 3, -5], "main") == shown
    assert [i.user_id for request in client.requests for i in request.id] == looked_up


@pytest.mark.asyncio
async def test_a_user_and_a_channel_with_the_same_bare_id_are_told_apart(policy):
    policy(blocked="@bob")
    user, channel = make_user(7, "alice"), make_channel(7, "bob")
    client = FakeClient(user, channel)
    ids = [7, CHANNEL_MARK - 7]

    found = await policy_lookup.look_up(client, ids, "main")

    assert found == {7: user, CHANNEL_MARK - 7: channel}
    assert await policy_lookup.shown_chat_ids(client, ids, "main") == {7}


@pytest.mark.asyncio
async def test_a_saved_user_is_not_taken_for_a_known_channel(policy):
    # Only the channel is in the session, so a bare 7 would resolve to it.
    policy(allowed="@team")
    client = FakeClient(make_channel(7, "team"))

    assert await policy_lookup.shown_chat_ids(client, [7], "main") == set()
    assert [type(request) for request in client.requests] == [functions.users.GetUsersRequest]


@pytest.mark.asyncio
async def test_an_entity_with_another_marked_id_is_not_used(policy):
    class WrongPeer(FakeClient):
        async def __call__(self, request):
            return [make_user(8, "team"), make_channel(7, "team")]

    policy(allowed="@team")

    assert await policy_lookup.shown_chat_ids(WrongPeer(), [7], "main") == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entity",
    [
        make_channel(7, "team", min=True),
        types.ChannelForbidden(id=7, access_hash=7, title="Channel"),
        None,
    ],
)
@pytest.mark.parametrize("rules", [{"blocked": "@other"}, {"allowed": "@team"}])
async def test_a_chat_without_a_complete_entity_is_hidden(policy, entity, rules):
    policy(**rules)
    client = FakeClient(*[entity] if entity else [], known=[make_channel(7)])

    assert await policy_lookup.shown_chat_ids(client, [CHANNEL_MARK - 7], "main") == set()
    assert len(client.requests) == 1


@pytest.mark.asyncio
async def test_a_failed_request_hides_only_the_chats_it_asked_for(policy):
    policy(allowed="1,@bob")
    client = FakeClient(make_user(1), make_user(2, "bob"), error=ConnectionError())

    assert await policy_lookup.shown_chat_ids(client, [1, 2], "main") == {1}


@pytest.mark.asyncio
async def test_a_large_list_is_looked_up_in_batches(policy):
    policy(blocked="@user7")
    client = FakeClient(*[make_user(n, f"user{n}") for n in range(1, 1001)])

    shown = await policy_lookup.shown_chat_ids(client, range(1, 1001), "main")

    assert shown == set(range(1, 1001)) - {7}
    assert [len(request.id) for request in client.requests] == [100] * 10


@pytest.mark.asyncio
async def test_no_request_follows_a_spent_budget(policy, monkeypatch):
    policy(blocked="@bob")
    asked = []

    def admit(account, category):
        asked.append((account, category))
        return 30.0 if len(asked) > 2 else None

    monkeypatch.setattr(runtime, "try_floodgate_budget_admission", admit)
    client = FakeClient(*[make_user(n) for n in range(1, 1001)])

    with pytest.raises(runtime.TelegramRateLimitedError) as caught:
        await policy_lookup.shown_chat_ids(client, range(1, 1001), "main")

    assert caught.value.retry_after_sec == 30.0
    assert asked == [("main", "default")] * 3
    assert len(client.requests) == 2


@pytest.mark.asyncio
async def test_no_request_follows_a_flood_wait(policy):
    policy(blocked="@bob")
    flood = FloodWaitError(request=None, capture=600)
    client = FakeClient(*[make_user(n) for n in range(1, 1001)], error=flood, error_after=1)

    with pytest.raises(FloodWaitError):
        await policy_lookup.shown_chat_ids(client, range(1, 1001), "main")

    assert len(client.requests) == 2
