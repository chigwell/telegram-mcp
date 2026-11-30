"""topic_id on create_poll, send_contact and send_scheduled_message.

The media send tools take topic_id since #187; these three had no way to reach a
forum topic, so a poll, a contact or a scheduled message always landed in General.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from telethon.tl import functions, types

from telegram_mcp import runtime
from telegram_mcp.tools import contacts, messages

TOPIC = 7


def _media_client(monkeypatch, module):
    """A client that records the raw requests a tool sends."""
    client = MagicMock()
    sent = []

    async def fake_call(request):
        sent.append(request)
        return MagicMock()

    async def fake_ensure(cl=None):
        pass

    async def fake_resolve(chat_id, cl=None):
        return "entity"

    client.side_effect = fake_call
    monkeypatch.setattr(module, "get_client", lambda account=None: client)
    monkeypatch.setattr(module, "ensure_connected", fake_ensure)
    monkeypatch.setattr(module, "resolve_entity", fake_resolve)
    monkeypatch.setattr(module, "is_chat_allowlist_enabled", lambda: False)
    return sent


class _ScheduleClient:
    def __init__(self):
        self.calls = []

    async def send_message(self, entity, message, **kwargs):
        self.calls.append(kwargs)
        result = MagicMock()
        result.id = 42
        return result


@pytest.fixture
def schedule_client(monkeypatch):
    cl = _ScheduleClient()

    async def fake_ensure(cl=None):
        pass

    async def fake_resolve(chat_id, cl=None):
        return "entity"

    monkeypatch.setattr(messages, "get_client", lambda account=None: cl)
    monkeypatch.setattr(messages, "ensure_connected", fake_ensure)
    monkeypatch.setattr(messages, "resolve_entity", fake_resolve)
    return cl


def _future():
    return (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()


def _assert_topic_reply(request):
    assert isinstance(request, functions.messages.SendMediaRequest)
    assert isinstance(request.reply_to, types.InputReplyToMessage)
    assert request.reply_to.reply_to_msg_id == TOPIC


@pytest.mark.asyncio
async def test_create_poll_into_topic(monkeypatch):
    sent = _media_client(monkeypatch, messages)

    result = await messages.create_poll(
        chat_id=-1001234567890, question="Lunch?", options=["Yes", "No"], topic_id=TOPIC
    )

    assert result.startswith("Poll created successfully in chat -1001234567890.")
    assert len(sent) == 1
    _assert_topic_reply(sent[0])
    assert isinstance(sent[0].media, types.InputMediaPoll)


@pytest.mark.asyncio
async def test_create_poll_without_topic_is_unchanged(monkeypatch):
    sent = _media_client(monkeypatch, messages)

    await messages.create_poll(chat_id=12345678, question="Lunch?", options=["Yes", "No"])

    assert sent[0].reply_to is None


@pytest.mark.asyncio
async def test_send_contact_into_topic(monkeypatch):
    sent = _media_client(monkeypatch, contacts)

    result = await contacts.send_contact(
        chat_id=-1001234567890, phone_number="+10000000000", first_name="Ann", topic_id=TOPIC
    )

    assert result.startswith("Contact sent to chat -1001234567890.")
    assert len(sent) == 1
    _assert_topic_reply(sent[0])
    assert isinstance(sent[0].media, types.InputMediaContact)


@pytest.mark.asyncio
async def test_send_contact_without_topic_is_unchanged(monkeypatch):
    sent = _media_client(monkeypatch, contacts)

    await contacts.send_contact(chat_id=12345678, phone_number="+10000000000", first_name="Ann")

    assert sent[0].reply_to is None


@pytest.mark.asyncio
async def test_scheduled_message_into_topic(schedule_client):
    result = await messages.send_scheduled_message(
        -1001234567890, "Reminder", _future(), topic_id=TOPIC
    )

    assert result.startswith("Scheduled message 42 for ")
    assert schedule_client.calls[0]["reply_to"] == TOPIC
    assert schedule_client.calls[0]["schedule"] is not None


@pytest.mark.asyncio
async def test_scheduled_message_without_topic_is_unchanged(schedule_client):
    await messages.send_scheduled_message(12345678, "Reminder", _future())

    assert "reply_to" not in schedule_client.calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["create_poll", "send_contact", "send_scheduled_message"])
async def test_schema_exposes_optional_topic_id(tool):
    tools = {t.name: t for t in await runtime.mcp.list_tools()}
    prop = tools[tool].inputSchema["properties"]["topic_id"]

    assert prop["default"] is None
    assert {"type": "integer"} in prop["anyOf"]
    assert {"type": "null"} in prop["anyOf"]
    assert "topic_id" not in tools[tool].inputSchema.get("required", [])
