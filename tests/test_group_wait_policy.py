"""Chat policies for group messages that are queued for wait_for_chat_message."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from telethon import functions
from telethon.errors import FloodWaitError
from telethon.sessions import MemorySession
from telethon.tl import types

from telegram_mcp import runtime
from telegram_mcp.tools import events


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    for name in (
        "_pending_group_msgs",
        "_group_lookups",
        "_group_lookup_locks",
        "_group_lookups_paused_until",
    ):
        monkeypatch.setattr(events, name, {})
    monkeypatch.setattr(events, "_activity_event", None)


def _channel(channel_id=100, username="MyTeam", **fields):
    return types.Channel(
        id=channel_id,
        title="Group",
        photo=types.ChatPhotoEmpty(),
        date=None,
        megagroup=True,
        access_hash=1,
        username=username,
        **fields,
    )


GROUP = _channel()
GROUP_ID = -1000000000100
# What an update may carry instead of the group: Telegram left out part of it, or access is gone.
MIN_GROUP = _channel(username=None, min=True)
FORBIDDEN_GROUP = types.ChannelForbidden(id=100, access_hash=1, title="Group")
VANYA = types.User(id=111, first_name="Ваня", username="vanya", access_hash=1)


class _GroupClient:
    """Knows the groups' access hashes, and answers channels.getChannels from ``chats``."""

    def __init__(self, *chats, error=None):
        self.chats = chats
        self.error = error
        self.asked = []
        self.session = MemorySession()
        self.session.process_entities([_channel(n) for n in range(100, 200)])

    async def __call__(self, request):
        assert isinstance(request, functions.channels.GetChannelsRequest)
        self.asked += [peer.channel_id for peer in request.id]
        await asyncio.sleep(0.01)
        if self.error:
            raise self.error
        return types.messages.Chats(chats=[c for c in self.chats if c.id in self.asked])


@pytest.fixture
def group_policy(monkeypatch):
    """Sets the chat policy, and the client that group lookups go to."""

    def set_policy(client, blocked=None, allowed=None):
        monkeypatch.setattr(events, "get_client", lambda account=None: client)
        monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", None)
        for name, value in (("BLOCKED", blocked), ("ALLOWED", allowed)):
            monkeypatch.delenv(f"TELEGRAM_{name}_CHAT_IDS", raising=False)
            if value:
                monkeypatch.setenv(f"TELEGRAM_{name}_CHAT_IDS", value)

    return set_policy


def _group_message(chat, message_id=5, chat_id=GROUP_ID, input_chat=None):
    """A new-message event from a group, as the handler gets it."""

    async def get_sender():
        return VANYA

    return SimpleNamespace(
        is_private=False,
        chat_id=chat_id,
        chat=chat,
        input_chat=input_chat,
        message=types.Message(id=message_id, peer_id=None, message="hello"),
        get_sender=get_sender,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocked, allowed, queued",
    [
        ("@myteam", None, False),
        (str(GROUP_ID), None, False),
        ("@other", None, True),
        ("@vanya", None, False),
        ("111", None, False),
        (None, "@myteam", True),
        (None, str(GROUP_ID), True),
        (None, "@vanya", False),
        (None, "111", False),
        ("@myteam", "@myteam", False),
    ],
)
async def test_chat_policy_is_applied_to_the_group_of_a_message(
    group_policy, blocked, allowed, queued
):
    client = _GroupClient()
    group_policy(client, blocked, allowed)

    await events._on_new_incoming(_group_message(GROUP), "main")

    assert (("main", GROUP_ID) in events._pending_group_msgs) is queued
    assert client.asked == []


@pytest.mark.asyncio
@pytest.mark.parametrize("in_update", [None, MIN_GROUP, FORBIDDEN_GROUP])
@pytest.mark.parametrize(
    "found, blocked, allowed, queued",
    [
        (GROUP, "@myteam", None, False),
        (GROUP, "@other", None, True),
        (GROUP, None, "@myteam", True),
        (GROUP, None, "@other", False),
        # Still incomplete, so a username rule cannot be checked.
        (MIN_GROUP, "@other", None, False),
        (MIN_GROUP, "@other", str(GROUP_ID), False),
        (MIN_GROUP, None, "@myteam", False),
        (FORBIDDEN_GROUP, "@other", None, False),
        (None, "@other", None, False),
    ],
)
async def test_incomplete_group_is_looked_up_for_a_username_rule(
    group_policy, in_update, found, blocked, allowed, queued
):
    client = _GroupClient(*[found] if found else [])
    group_policy(client, blocked, allowed)

    await events._on_new_incoming(_group_message(in_update), "main")

    assert client.asked == [100]
    assert (("main", GROUP_ID) in events._pending_group_msgs) is queued


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chat_id, blocked, allowed, queued",
    [
        (GROUP_ID, None, f"{GROUP_ID},@other", True),
        (GROUP_ID, None, "-42", False),
        (GROUP_ID, "-42", None, True),
        (-50, "@other", None, True),
        (-50, None, "-50,@other", True),
        (-50, None, "@other", False),
    ],
)
async def test_group_is_not_looked_up_when_its_id_decides(
    group_policy, chat_id, blocked, allowed, queued
):
    client = _GroupClient(GROUP)
    group_policy(client, blocked, allowed)

    await events._on_new_incoming(_group_message(None, chat_id=chat_id), "main")

    assert client.asked == []
    assert (("main", chat_id) in events._pending_group_msgs) is queued


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "input_chat, asked",
    [
        (types.InputPeerChannel(channel_id=500, access_hash=1), [500]),
        # The cache behind input_chat goes by the bare ID, which a user may have too.
        (types.InputPeerUser(user_id=500, access_hash=1), []),
        (None, []),
    ],
)
async def test_group_unknown_to_the_session_is_looked_up_by_its_input_peer(
    group_policy, input_chat, asked
):
    client = _GroupClient(_channel(500))
    group_policy(client, allowed="@myteam")
    chat_id = -1000000000500

    await events._on_new_incoming(
        _group_message(None, chat_id=chat_id, input_chat=input_chat), "main"
    )

    assert client.asked == asked
    assert (("main", chat_id) in events._pending_group_msgs) is bool(asked)


@pytest.mark.asyncio
@pytest.mark.parametrize("error, queued", [(None, 50), (ConnectionError(), 0)])
async def test_burst_in_a_group_shares_one_lookup(group_policy, monkeypatch, error, queued):
    client = _GroupClient(GROUP, error=error)
    group_policy(client, blocked="@other")

    async def burst(first_id):
        messages = [_group_message(MIN_GROUP, first_id + n) for n in range(25)]
        await asyncio.gather(*(events._on_new_incoming(m, "main") for m in messages))

    await burst(1)
    await burst(26)  # After the lookup is over, its answer is used, also a failure.

    assert client.asked == [100]
    records = events._pending_group_msgs.get(("main", GROUP_ID), [])
    assert [record["message_id"] for record in records] == list(range(1, queued + 1))

    monkeypatch.setattr(events, "_GROUP_LOOKUP_SECONDS", 0.0)
    events._group_lookups.clear()
    await burst(51)
    await burst(76)
    assert client.asked == [100] * 3  # An old answer is not used for ever.


@pytest.mark.asyncio
async def test_no_group_is_looked_up_after_a_flood_wait(group_policy, monkeypatch):
    floods = []
    monkeypatch.setattr(events, "_record_account_flood", lambda *args, **kw: floods.append(args))
    client = _GroupClient(error=FloodWaitError(request=None, capture=600))
    group_policy(client, blocked="@other")

    messages = [_group_message(None, chat_id=-1000000000000 - n) for n in range(100, 120)]
    await asyncio.gather(*(events._on_new_incoming(m, "main") for m in messages[:10]))
    for message in messages[10:]:
        await events._on_new_incoming(message, "main")

    assert client.asked == [100]
    assert floods == [("look_up_group", "main", 600)]
    assert events._group_lookups_paused_until["main"] > time.monotonic() + 590
    assert events._pending_group_msgs == {}

    await events._on_new_incoming(_group_message(None), "other")
    assert client.asked == [100, 100]  # The wait belongs to one account.


@pytest.mark.asyncio
async def test_burst_over_many_groups_stays_within_the_floodgate_budget(group_policy, monkeypatch):
    admitted = []

    def admit(account, category):
        if len(admitted) == 5:
            return 30.0
        admitted.append((account, category))

    monkeypatch.setattr(runtime, "try_floodgate_budget_admission", admit)
    client = _GroupClient(*[_channel(n) for n in range(100, 150)])
    group_policy(client, allowed="@myteam")

    messages = [_group_message(None, chat_id=-1000000000000 - n) for n in range(100, 150)]
    await asyncio.gather(*(events._on_new_incoming(m, "main") for m in messages))

    assert client.asked == [100, 101, 102, 103, 104]
    assert admitted == [("main", "default")] * 5
    assert len(events._pending_group_msgs) == 5


@pytest.mark.asyncio
async def test_cancelled_lookup_is_not_kept(group_policy):
    # Telethon cancels the requests under way when the server reconnects.
    client = _GroupClient(GROUP, error=asyncio.CancelledError())
    group_policy(client, blocked="@other")

    await events._on_new_incoming(_group_message(None, 1), "main")
    assert events._pending_group_msgs == {}

    client.error = None
    await events._on_new_incoming(_group_message(None, 2), "main")
    assert client.asked == [100, 100]
    assert len(events._pending_group_msgs[("main", GROUP_ID)]) == 1


@pytest.mark.asyncio
async def test_messages_stay_in_order_while_a_group_is_looked_up(group_policy):
    client = _GroupClient(GROUP)
    group_policy(client, blocked="@other")

    messages = [_group_message(chat, n) for n, chat in enumerate((MIN_GROUP, GROUP, None), 1)]
    await asyncio.gather(*(events._on_new_incoming(m, "main") for m in messages))

    records = events._pending_group_msgs[("main", GROUP_ID)]
    assert [record["message_id"] for record in records] == [1, 2, 3]
    assert client.asked == [100]


@pytest.mark.asyncio
async def test_messages_stay_in_order_after_a_group_is_looked_up(group_policy):
    client = _GroupClient(GROUP)
    group_policy(client, blocked="@other")

    async def receive_when_the_lookup_is_over(message):
        while not (events._group_lookups and events._group_lookups["main", GROUP_ID][1].done()):
            await asyncio.sleep(0)
        await events._on_new_incoming(message, "main")

    await asyncio.gather(
        receive_when_the_lookup_is_over(_group_message(GROUP, 3)),
        *(events._on_new_incoming(_group_message(MIN_GROUP, n), "main") for n in (1, 2)),
    )
    later = [_group_message(chat, n) for n, chat in enumerate((MIN_GROUP, GROUP, None, GROUP), 4)]
    await asyncio.gather(*(events._on_new_incoming(m, "main") for m in later))

    records = events._pending_group_msgs[("main", GROUP_ID)]
    assert [record["message_id"] for record in records] == [1, 2, 3, 4, 5, 6, 7]

    key, (_, lookup) = events._group_lookups.popitem()
    events._group_lookups[key] = (0.0, lookup)
    await events._on_new_incoming(_group_message(GROUP, 8), "main")
    assert client.asked == [100]  # A complete group needs no new lookup.
