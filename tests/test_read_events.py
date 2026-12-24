"""The telegram.message.read event: read markers in the shared event log."""

import asyncio
import base64
import json
from datetime import datetime, timezone
from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.server.fastmcp import FastMCP
from telethon.tl.types import Channel, ChatPhotoEmpty, User

from telegram_mcp import event_source as source, event_webhooks as hooks, runtime as rt
from telegram_mcp.event_protocol import install_events
from telegram_mcp.tools import events

SECRET = "whsec_" + base64.b64encode(b"s" * 32).decode()


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for key in ("TELEGRAM_ALLOWED_CHAT_IDS", "TELEGRAM_BLOCKED_CHAT_IDS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(rt, "clients", {"default": object()})
    monkeypatch.setattr(events, "_EVENT_LOG_SIZE", 100)
    monkeypatch.setattr(events, "_event_log", deque(maxlen=100))
    monkeypatch.setattr(events, "_read_log", deque(maxlen=100))
    monkeypatch.setattr(events, "_event_seq", 0)
    monkeypatch.setattr(events, "_event_signal", None)
    monkeypatch.setattr(rt, "resolve_entity", AsyncMock(return_value=User(id=123)))
    monkeypatch.setattr(rt, "get_client", lambda account: object())


def message(message_id, **kwargs):
    return {
        "account": "default",
        "chat_id": 123,
        "message_id": message_id,
        "out": False,
        "date": "2026-11-25T10:00:00Z",
        **kwargs,
    }


def read(max_id, outgoing=True, **kwargs):
    return {
        "type": "read",
        "account": "default",
        "chat_id": 123,
        "chat_type": "private",
        "max_id": max_id,
        "outgoing": outgoing,
        "date": "2026-11-25T10:05:00Z",
        **kwargs,
    }


def fill():
    events._append_event(message(1, out=True))
    events._append_event(read(1))
    events._append_event(read(7, outgoing=False))
    events._append_event(read(2, chat_id=999))


async def poll(name, **arguments):
    protocol = install_events(FastMCP("read-events"))
    return await protocol.poll(
        {"name": name, "arguments": {"chat_id": 123, **arguments}, "cursor": source.cursor(0)}
    )


def test_catalog_lists_both_events():
    names = [d["name"] for d in install_events(FastMCP("catalog")).catalog()["events"]]
    assert names == [source.EVENT_NAME, source.READ_EVENT_NAME]


@pytest.mark.asyncio
async def test_read_poll_returns_outgoing_reads_of_the_chat():
    fill()

    result = await poll(source.READ_EVENT_NAME)

    assert [e["data"] for e in result["events"]] == [
        {
            "account": "default",
            "chat_id": 123,
            "max_id": 1,
            "outgoing": True,
            "timestamp": "2026-11-25T10:05:00Z",
        }
    ]
    assert result["events"][0]["name"] == source.READ_EVENT_NAME


@pytest.mark.asyncio
async def test_include_own_reads_adds_reads_from_other_devices():
    fill()

    result = await poll(source.READ_EVENT_NAME, include_own_reads=True)

    assert [(e["data"]["max_id"], e["data"]["outgoing"]) for e in result["events"]] == [
        (1, True),
        (7, False),
    ]
    ids = {e["eventId"] for e in result["events"]}
    assert len(ids) == 2


@pytest.mark.asyncio
async def test_message_subscribers_and_wait_for_events_skip_reads():
    fill()

    result = await poll(source.EVENT_NAME, include_outgoing=True)
    assert [e["data"]["message_id"] for e in result["events"]] == [1]

    waited = json.loads(await events.wait_for_events(after_seq=0, timeout=0))
    assert [e["message_id"] for e in waited["events"]] == [1]


@pytest.mark.asyncio
async def test_arguments_are_checked_per_event():
    with pytest.raises(source.EventError):
        await poll(source.READ_EVENT_NAME, include_outgoing=True)
    with pytest.raises(source.EventError):
        await poll(source.EVENT_NAME, include_own_reads=True)
    with pytest.raises(source.EventError) as unknown:
        await poll("telegram.message.deleted")
    assert unknown.value.code == -32023


def test_stored_subscription_without_event_name_stays_on_messages():
    legacy = {"account": "default", "all_chats": True, "include_outgoing": True}

    assert source.event_allowed(legacy, message(1))
    assert not source.event_allowed(legacy, read(1))


@pytest.mark.asyncio
async def test_webhook_subscription_delivers_reads(tmp_path, monkeypatch):
    received = []

    async def post(url, sub_id, event_id, body, secrets):
        data = json.loads(body)
        if data.get("type") == "verification":
            return 200, json.dumps({"challenge": data["challenge"]}).encode()
        if data.get("type") not in ("gap", "terminated"):
            received.append(data)
        return 200, b"{}"

    monkeypatch.setattr(hooks, "post_webhook", post)
    manager = hooks.MessageSubscriptions(tmp_path / "private" / "subscriptions.json")
    params = {
        "name": source.READ_EVENT_NAME,
        "arguments": {"chat_id": 123},
        "delivery": {"mode": "webhook", "url": "https://r.example/cb", "secret": SECRET},
    }
    subscribed = await manager.subscribe(params, "owner")
    message_params = dict(params, name=source.EVENT_NAME)
    assert (await manager.subscribe(message_params, "owner"))["id"] != subscribed["id"]
    await manager.start()
    try:
        fill()
        for _ in range(200):
            if len(received) >= 1:
                break
            await asyncio.sleep(0.005)
        reads = [d for d in received if d["name"] == source.READ_EVENT_NAME]
        assert [d["data"]["max_id"] for d in reads] == [1]
    finally:
        await manager.close()


def read_update(chat_id, max_id=5, outbox=True, contents=False, chat=None):
    async def get_chat():
        return chat

    return SimpleNamespace(
        chat_id=chat_id,
        max_id=max_id,
        outbox=outbox,
        contents=contents,
        chat=chat,
        get_chat=get_chat,
    )


PHOTO = ChatPhotoEmpty()
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_handler_records_reads_and_skips_unsupported_chats():
    supergroup = Channel(id=5, title="T", photo=PHOTO, date=NOW, megagroup=True, access_hash=1)
    channel = Channel(id=6, title="N", photo=PHOTO, date=NOW, broadcast=True, access_hash=1)
    forum = Channel(id=7, title="F", photo=PHOTO, date=NOW, megagroup=True, forum=True)

    await events._on_read_event(read_update(123), "default")
    await events._on_read_event(read_update(-10, outbox=False), "default")
    await events._on_read_event(read_update(-1000000000005, chat=supergroup), "default")
    await events._on_read_event(read_update(-1000000000006, chat=channel), "default")
    await events._on_read_event(read_update(-1000000000007, chat=forum), "default")
    await events._on_read_event(read_update(123, outbox=False, contents=True), "default")

    recorded = [(r["chat_id"], r["chat_type"], r["outgoing"]) for r in events._read_log]
    assert recorded == [
        (123, "private", True),
        (-10, "group", False),
        (-1000000000005, "supergroup", True),
    ]
    assert all(r["type"] == "read" and r["max_id"] == 5 for r in events._read_log)


@pytest.mark.asyncio
async def test_handler_respects_blocklist(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", "123")

    await events._on_read_event(read_update(123), "default")

    assert not events._read_log


@pytest.mark.asyncio
async def test_reads_do_not_evict_message_events(monkeypatch):
    monkeypatch.setattr(events, "_event_log", deque(maxlen=3))
    monkeypatch.setattr(events, "_read_log", deque(maxlen=3))
    events._append_event(message(1))
    events._append_event(message(2))
    for max_id in range(1, 7):
        events._append_event(read(max_id))

    messages = await poll(source.EVENT_NAME)
    assert [e["data"]["message_id"] for e in messages["events"]] == [1, 2]
    assert messages["truncated"] is False
    waited = json.loads(await events.wait_for_events(after_seq=0, timeout=0))
    assert [e["message_id"] for e in waited["events"]] == [1, 2]
    assert waited["gap"] is False

    reads = await poll(source.READ_EVENT_NAME)
    assert [e["data"]["max_id"] for e in reads["events"]] == [4, 5, 6]
    assert reads["truncated"] is True


@pytest.mark.asyncio
async def test_messages_do_not_evict_read_events(monkeypatch):
    monkeypatch.setattr(events, "_event_log", deque(maxlen=3))
    monkeypatch.setattr(events, "_read_log", deque(maxlen=3))
    events._append_event(read(1))
    for message_id in range(1, 7):
        events._append_event(message(message_id))

    reads = await poll(source.READ_EVENT_NAME)
    assert [e["data"]["max_id"] for e in reads["events"]] == [1]
    assert reads["truncated"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("first_read", [True, False])
async def test_interleaved_types_only_report_real_eviction(monkeypatch, first_read):
    monkeypatch.setattr(events, "_event_log", deque(maxlen=2))
    monkeypatch.setattr(events, "_read_log", deque(maxlen=2))
    first = read(1) if first_read else message(1)
    second = message(1) if first_read else read(1)
    name = source.EVENT_NAME if first_read else source.READ_EVENT_NAME
    events._append_event(first)
    events._append_event(second)

    result = await poll(name)
    assert len(result["events"]) == 1 and not result["truncated"]
    waited = json.loads(await events.wait_for_events(after_seq=0, timeout=0))
    assert not waited["gap"]

    events._append_event(message(2) if first_read else read(2))
    events._append_event(message(3) if first_read else read(3))
    result = await poll(name)
    assert len(result["events"]) == 2 and result["truncated"]
    if first_read:
        waited = json.loads(await events.wait_for_events(after_seq=0, timeout=0))
        assert waited["gap"]
