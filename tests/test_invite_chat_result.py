"""The two invite entry points must report membership without exposing blocked chats."""

from types import SimpleNamespace

import pytest
from telethon import functions, types
from telethon.errors import FloodWaitError

from telegram_mcp.tools import groups


class InviteClient:
    def __init__(self, check, joined=None):
        self.check = check
        self.joined = joined
        self.requests = []

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, functions.messages.CheckChatInviteRequest):
            result = self.check
        elif isinstance(request, functions.messages.ImportChatInviteRequest):
            result = self.joined
        else:
            pytest.fail(f"Unexpected request: {request!r}")
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def invite_call(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS", raising=False)

    async def connected(client):
        return None

    monkeypatch.setattr(groups, "ensure_connected", connected)

    async def call(tool_name, client):
        monkeypatch.setattr(groups, "get_client", lambda account=None: client)
        if tool_name == "join_chat_by_link":
            return await groups.join_chat_by_link("https://t.me/+example")
        return await groups.import_chat_invite("+example")

    return call


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["join_chat_by_link", "import_chat_invite"])
@pytest.mark.parametrize("already", [True, False], ids=["already-member", "joined"])
@pytest.mark.parametrize("blocked", [True, False], ids=["blocked", "visible"])
async def test_invite_chat_results_and_request_order(
    monkeypatch, invite_call, tool_name, already, blocked
):
    chat = types.Channel(id=42, title=" Hello\nWorld\u200b ", photo=None, date=None)
    if blocked:
        monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "-1000000000042")
    check = SimpleNamespace(chat=chat if already else None)
    client = InviteClient(check, SimpleNamespace(chats=[chat]))

    result = await invite_call(tool_name, client)

    expected = {
        (True, True): "Already a member of this chat.",
        (True, False): "You are already a member of this chat: Hello World",
        (False, True): "Joined chat via invite hash.",
        (False, False): "Successfully joined chat: Hello World",
    }
    assert result == expected[already, blocked]
    assert [type(request) for request in client.requests] == (
        [functions.messages.CheckChatInviteRequest]
        if already
        else [
            functions.messages.CheckChatInviteRequest,
            functions.messages.ImportChatInviteRequest,
        ]
    )
    assert all(request.hash == "example" for request in client.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["join_chat_by_link", "import_chat_invite"])
async def test_invite_that_allows_peeking_is_joined(invite_call, tool_name):
    chat = types.Channel(id=42, title="Book Club", photo=None, date=None)
    client = InviteClient(
        types.ChatInvitePeek(chat=chat, expires=None), SimpleNamespace(chats=[chat])
    )

    assert await invite_call(tool_name, client) == "Successfully joined chat: Book Club"
    assert [type(request) for request in client.requests] == [
        functions.messages.CheckChatInviteRequest,
        functions.messages.ImportChatInviteRequest,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["join_chat_by_link", "import_chat_invite"])
async def test_invite_of_a_joined_chat_is_not_imported_again(invite_call, tool_name):
    chat = types.Channel(id=42, title="Book Club", photo=None, date=None)
    client = InviteClient(types.ChatInviteAlready(chat=chat))

    assert await invite_call(tool_name, client) == (
        "You are already a member of this chat: Book Club"
    )
    assert [type(request) for request in client.requests] == [
        functions.messages.CheckChatInviteRequest
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["join_chat_by_link", "import_chat_invite"])
@pytest.mark.parametrize("already", [True, False], ids=["already-member", "joined"])
async def test_invite_chat_without_title_uses_default(invite_call, tool_name, already):
    chat = SimpleNamespace(id=42)
    client = InviteClient(
        SimpleNamespace(chat=chat if already else None), SimpleNamespace(chats=[chat])
    )

    result = await invite_call(tool_name, client)

    assert result == (
        "You are already a member of this chat: Unknown Chat"
        if already
        else "Successfully joined chat: Unknown Chat"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["join_chat_by_link", "import_chat_invite"])
@pytest.mark.parametrize("joined", [None, SimpleNamespace(), SimpleNamespace(chats=[])])
async def test_invite_empty_result_and_failed_check(invite_call, tool_name, joined):
    client = InviteClient(RuntimeError("check unavailable"), joined)

    result = await invite_call(tool_name, client)

    assert result == "Joined chat via invite hash."
    assert [type(request) for request in client.requests] == [
        functions.messages.CheckChatInviteRequest,
        functions.messages.ImportChatInviteRequest,
    ]
    assert all(request.hash == "example" for request in client.requests)


@pytest.mark.asyncio
async def test_import_chat_invite_continues_after_check_flood_wait(invite_call):
    check = functions.messages.CheckChatInviteRequest(hash="example")
    client = InviteClient(FloodWaitError(request=check, capture=1200))

    assert await invite_call("import_chat_invite", client) == "Joined chat via invite hash."
    assert [type(request) for request in client.requests] == [
        functions.messages.CheckChatInviteRequest,
        functions.messages.ImportChatInviteRequest,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["join_chat_by_link", "import_chat_invite"])
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("expired", "The invite hash has expired and is no longer valid."),
        ("invalid", "The invite hash is invalid or malformed."),
        ("already participant", "You are already a member of this chat."),
        ("INVALID and EXPIRED", "The invite hash has expired and is no longer valid."),
        ("already a participant, but invalid", "The invite hash is invalid or malformed."),
    ],
)
async def test_invite_errors_are_preserved(invite_call, tool_name, error, expected):
    client = InviteClient(SimpleNamespace(chat=None), RuntimeError(error))

    assert await invite_call(tool_name, client) == expected
    assert [type(request) for request in client.requests] == [
        functions.messages.CheckChatInviteRequest,
        functions.messages.ImportChatInviteRequest,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "import_reply"),
    [
        ("admin approval needed", "Cannot join this chat - requires admin approval."),
        (
            "too many participants",
            "Cannot join this chat - it has reached maximum number of participants.",
        ),
    ],
)
async def test_invite_import_keeps_its_additional_error_replies(invite_call, error, import_reply):
    client = InviteClient(SimpleNamespace(chat=None), RuntimeError(error))

    assert await invite_call("import_chat_invite", client) == import_reply
    assert (await invite_call("join_chat_by_link", client)).startswith("An error occurred (code: ")
