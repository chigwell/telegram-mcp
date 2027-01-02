"""A user and a channel can have the same bare ID; an ID must reach the one it names.

These tests use Telethon's own entity cache and session. Only the requests are faked.
"""

import pytest
from telethon import TelegramClient, functions, types, utils
from telethon.errors import BotMethodInvalidError
from telethon.sessions import StringSession

from telegram_mcp import runtime
from telegram_mcp.tools import messages

USER_ID = 202
CHANNEL_ID = -1000000000202
USER = types.User(id=202, first_name="Bob", access_hash=11)
CHANNEL = types.Channel(
    id=202, title="Team", photo=types.ChatPhotoEmpty(), date=None, access_hash=22, megagroup=True
)
GROUP = types.Chat(
    id=202, title="Old", photo=types.ChatPhotoEmpty(), participants_count=2, date=None, version=1
)

SEEN = {
    "user": [USER],
    "channel": [CHANNEL],
    "channel last": [USER, CHANNEL],
    "user last": [CHANNEL, USER],
}
TO_USER = ["big boss", USER_ID, str(USER_ID)]
TO_CHANNEL = ["my team", CHANNEL_ID, str(CHANNEL_ID)]


class Client(TelegramClient):
    """A real client whose requests are answered here."""

    def __init__(self, seen, *, restarted=False, dialogs=()):
        super().__init__(StringSession(), 1, "x")
        self.requests = []
        self.sent_to = []
        self.dialogs = dialogs
        self.dialogs_read = 0
        for entity in seen:
            self.see(entity, restarted=restarted)

    def see(self, entity, *, restarted=False):
        self.session.process_entities([entity])
        if not restarted:
            is_user = isinstance(entity, types.User)
            self._mb_entity_cache.extend([entity] * is_user, [entity] * (not is_user))

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        self.requests.append(type(request).__name__)
        if isinstance(request, functions.users.GetUsersRequest):
            return [USER]
        if isinstance(request, functions.channels.GetChannelsRequest):
            return types.messages.Chats(chats=[CHANNEL])
        if isinstance(request, functions.messages.GetChatsRequest):
            return types.messages.Chats(chats=[GROUP])
        assert isinstance(request, functions.messages.SendMessageRequest)
        self.sent_to.append(utils.get_peer_id(request.peer))
        raise ValueError("the target is known, nothing more is needed")

    async def get_dialogs(self, *args, **kwargs):
        self.dialogs_read += 1
        if self.dialogs is None:
            raise BotMethodInvalidError(request=None)
        for entity in self.dialogs:
            self.see(entity)
        return []


@pytest.fixture
def connect(monkeypatch, tmp_path):
    async def connected(client=None):
        return None

    monkeypatch.setenv("TELEGRAM_ALIASES_FILE", str(tmp_path / "aliases.json"))
    monkeypatch.setenv("TELEGRAM_FLOODGATE", "0")
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS", raising=False)
    monkeypatch.setattr(runtime, "ensure_connected", connected)
    monkeypatch.setattr(messages, "ensure_connected", connected, raising=False)
    runtime.save_aliases(
        {
            "big boss": {"id": USER_ID, "name": "Bob"},
            "my team": {"id": CHANNEL_ID, "name": "Team"},
        }
    )

    def use(*args, **kwargs):
        client = Client(*args, **kwargs)
        monkeypatch.setattr(runtime, "clients", {"default": client})
        return client

    return use


@pytest.mark.asyncio
@pytest.mark.parametrize("allowlist", [None, f"{USER_ID},{CHANNEL_ID}"])
@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("seen", ["channel last", "user last"])
@pytest.mark.parametrize(
    ("chat_id", "expected"),
    [(chat_id, USER_ID) for chat_id in TO_USER]
    + [(chat_id, CHANNEL_ID) for chat_id in TO_CHANNEL],
)
async def test_a_message_goes_to_the_chat_the_id_names(
    connect, monkeypatch, chat_id, expected, seen, restarted, allowlist
):
    if allowlist:
        monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", allowlist)
    client = connect(SEEN[seen], restarted=restarted)

    await messages.send_message(chat_id=chat_id, message="hi")

    assert client.sent_to == [expected]
    assert client.dialogs_read == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chat_id", "seen"),
    [("big boss", "channel")] + [(chat_id, "user") for chat_id in TO_CHANNEL],
)
async def test_nothing_is_sent_when_only_the_other_chat_is_known(connect, chat_id, seen):
    client = connect(SEEN[seen])

    await messages.send_message(chat_id=chat_id, message="hi")

    assert client.sent_to == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chat_id", "seen", "in_dialogs", "expected"),
    [(chat_id, "channel", USER, USER_ID) for chat_id in TO_USER]
    + [(chat_id, "user", CHANNEL, CHANNEL_ID) for chat_id in TO_CHANNEL],
)
async def test_the_dialogs_are_read_to_find_the_right_chat(
    connect, chat_id, seen, in_dialogs, expected
):
    client = connect(SEEN[seen], dialogs=[in_dialogs])

    await messages.send_message(chat_id=chat_id, message="hi")

    assert client.sent_to == [expected]
    assert client.dialogs_read == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_id", [USER_ID, str(USER_ID)])
async def test_a_channel_is_still_found_by_its_bare_id(connect, chat_id):
    client = connect(SEEN["channel"])

    for _ in range(2):
        await messages.send_message(chat_id=chat_id, message="hi")

    assert client.sent_to == [CHANNEL_ID, CHANNEL_ID]
    assert client.dialogs_read == 1


@pytest.mark.asyncio
async def test_a_bot_that_cannot_read_dialogs_finds_a_channel_by_its_bare_id(connect):
    client = connect(SEEN["channel"], dialogs=None)

    await messages.send_message(chat_id=USER_ID, message="hi")

    assert client.sent_to == [CHANNEL_ID]


@pytest.mark.asyncio
@pytest.mark.parametrize("seen", SEEN)
async def test_a_basic_group_is_not_taken_for_a_user_or_channel(connect, seen):
    client = connect(SEEN[seen])

    assert utils.get_peer_id(await runtime.resolve_input_entity(-202, client)) == -202
    assert await runtime.resolve_entity(-202, client) is GROUP


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chat_id", "seen", "request_name"),
    [(USER_ID, "user", "GetUsersRequest"), (CHANNEL_ID, "channel", "GetChannelsRequest")],
)
async def test_a_known_chat_takes_no_extra_request(connect, chat_id, seen, request_name):
    client = connect(SEEN[seen])

    await runtime.resolve_input_entity(chat_id, client)
    assert client.requests == []

    await runtime.resolve_entity(chat_id, client)
    assert client.requests == [request_name]
    assert client.dialogs_read == 0
