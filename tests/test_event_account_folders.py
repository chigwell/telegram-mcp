"""TELEGRAM_ALLOWED_FOLDERS for incoming events: each account uses its own folders."""

import json
from collections import deque
from types import SimpleNamespace

import pytest
from telethon.tl import types

from telegram_mcp import event_source, folder_allowlist, runtime
from telegram_mcp.tools import events

GROUP_ID = -1000000000100
GROUP = types.Channel(
    id=100, title="Group", photo=types.ChatPhotoEmpty(), date=None, megagroup=True
)
PERSON_ID = 111
PERSON = types.User(id=PERSON_ID, first_name="Vera")
SUBSCRIPTION = {"all_chats": True, "include_outgoing": False, "include_own_reads": False}


@pytest.fixture(autouse=True)
def two_accounts(monkeypatch):
    """Only the folder of the account "home" holds the two chats."""
    monkeypatch.setenv("TELEGRAM_ALLOWED_FOLDERS", "7")
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS", raising=False)
    monkeypatch.setattr(runtime, "ALLOWED_CHAT_IDS", None)
    members = {"work": frozenset({222}), "home": frozenset({PERSON_ID, GROUP_ID})}
    monkeypatch.setattr(folder_allowlist, "_members", members)
    monkeypatch.setattr(folder_allowlist, "_failed_reads", {})
    monkeypatch.setattr(runtime, "clients", {"work": object(), "home": object()})
    for name in ("_pending_msgs", "_pending_group_msgs"):
        monkeypatch.setattr(events, name, {})
    for name in ("_event_log", "_read_log"):
        monkeypatch.setattr(events, name, deque(maxlen=20))
    monkeypatch.setattr(events, "_event_seq", 0)
    monkeypatch.setattr(events, "_event_signal", None)
    monkeypatch.setattr(events, "_activity_event", None)
    return members


async def _receive(account, chat_id, chat):
    sender = chat if chat_id > 0 else types.User(id=5, first_name="Writer")

    async def get_sender():
        return sender

    async def get_chat():
        return chat

    update = SimpleNamespace(
        chat_id=chat_id,
        chat=chat,
        sender=sender,
        is_private=chat_id > 0,
        is_group=chat_id < 0,
        is_channel=chat_id < 0,
        message=types.Message(id=3, peer_id=None, message="hello"),
        max_id=3,
        outbox=True,
        get_sender=get_sender,
        get_chat=get_chat,
    )
    await events._incoming_handler(account)(update)
    await events._message_event_handler(account)(update)
    await events._read_event_handler(account)(update)


async def _shown(account):
    """Chats that wait_for_events shows, and those in the account's two subscriptions."""
    result = json.loads(await events.wait_for_events(timeout=0))
    messages = {**SUBSCRIPTION, "account": account}
    reads = {**messages, "_event": event_source.READ_EVENT_NAME}
    return (
        [event["chat_id"] for event in result["events"]],
        [r["chat_id"] for r in events._event_log if event_source.event_allowed(messages, r)],
        [r["chat_id"] for r in events._read_log if event_source.event_allowed(reads, r)],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("account, allowed", [("work", False), ("home", True)])
@pytest.mark.parametrize("chat_id, chat", [(PERSON_ID, PERSON), (GROUP_ID, GROUP)])
async def test_an_update_is_checked_with_the_folders_of_its_account(
    account, allowed, chat_id, chat
):
    await _receive(account, chat_id, chat)

    queued = [*events._pending_msgs, *(chat for _, chat in events._pending_group_msgs)]
    assert queued == ([chat_id] if allowed else [])
    assert await _shown(account) == (([chat_id],) * 3 if allowed else ([], [], []))


@pytest.mark.asyncio
async def test_events_are_hidden_when_the_chat_leaves_the_folder_of_their_account(two_accounts):
    await _receive("home", PERSON_ID, PERSON)
    two_accounts.update(home=frozenset(), work=frozenset({PERSON_ID}))

    assert await _shown("home") == ([], [], [])


@pytest.mark.asyncio
async def test_a_subscription_to_a_chat_uses_the_folders_of_its_account(monkeypatch):
    async def resolve_entity(chat_id, client):
        return PERSON

    monkeypatch.setattr(runtime, "resolve_entity", resolve_entity)
    arguments = {"account": "home", "chat_id": PERSON_ID}
    args = await event_source.normalize_arguments(arguments)
    event_source.require_scope(args)

    with pytest.raises(event_source.EventError):
        await event_source.normalize_arguments({**arguments, "account": "work"})
    with pytest.raises(event_source.EventError):
        event_source.require_scope({**args, "account": "work"})


@pytest.mark.asyncio
async def test_a_feed_started_by_an_update_serves_every_account(monkeypatch):
    accounts = []

    async def feed_loop(settle_ms):
        accounts.append(runtime._CURRENT_ACCOUNT.get())

    monkeypatch.setattr(events, "_feed_loop", feed_loop)
    monkeypatch.setattr(events, "_feed_task", None)
    monkeypatch.setattr(events, "_feed_autostart_done", False)
    monkeypatch.setattr(events, "_touch_feed_file", lambda: None)
    monkeypatch.setenv("TELEGRAM_EVENT_FEED", "1")

    await _receive("home", PERSON_ID, PERSON)
    await events._feed_task

    assert accounts == [None]
