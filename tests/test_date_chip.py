"""Formatted date chips on outgoing plain-text messages, without Telegram connections."""

from unittest.mock import AsyncMock

import pytest
from telethon.extensions import BinaryReader
from telethon.tl import functions, types

from telegram_mcp import runtime
from telegram_mcp.tools import messages


def _utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


def _chip(text, format_date):
    entity, error = messages._date_entity(text, format_date)
    assert error is None
    return entity


def _chip_error(text, format_date):
    entity, error = messages._date_entity(text, format_date)
    assert entity is None
    return error


@pytest.mark.parametrize(
    "message, format_date, flags",
    [
        ("Lunch 13/09 17:00", "13/09 17:00", {"short_date", "short_time"}),
        ("13/09", "13/09", {"short_date"}),
        ("13/09/2026 11:00", "13/09/2026 11:00", {"long_date", "short_time"}),
        ("13/09/2026", "13/09/2026", {"long_date"}),
        ("1/2 3:45", "1/2 3:45", {"short_date", "short_time"}),
    ],
)
def test_date_entity_maps_flags_and_local_fields(message, format_date, flags):
    entity = _chip(message, format_date)
    assert isinstance(entity, types.MessageEntityFormattedDate)
    prefix = message[: message.find(format_date)]
    assert (entity.offset, entity.length) == (_utf16_length(prefix), _utf16_length(format_date))
    date = entity.date
    assert date.tzinfo is not None
    tokens = format_date.split()
    parts = tokens[0].split("/")
    assert date.day == int(parts[0])
    assert date.month == int(parts[1])
    if len(parts) == 3:
        assert date.year == int(parts[2])
    if len(tokens) == 2:
        clock = tokens[1].split(":")
        assert date.hour == int(clock[0])
        assert date.minute == int(clock[1])
    assert {
        flag for flag in ("short_date", "long_date", "short_time") if getattr(entity, flag)
    } == flags


def test_offsets_are_utf16_code_units():
    message = "😀 13/09 17:00"
    format_date = "13/09 17:00"
    entity = _chip(message, format_date)
    prefix = message[: -len(format_date)]
    assert entity.offset == _utf16_length(prefix)
    assert entity.length == _utf16_length(format_date)


@pytest.mark.parametrize(
    "message, format_date",
    [
        ("Lunch tomorrow", "13/09"),
        ("Lunch 13/09 17:00", "14/09 17:00"),
        ("Lunch foo", "13/09 17:00"),
    ],
)
def test_missing_format_date_is_reported(message, format_date):
    assert _chip_error(message, format_date).startswith("format_date")


@pytest.mark.parametrize(
    "format_date",
    [
        "13",
        "13/09/2036/1",
        "13/09 foo",
        "13/09 17:00:00",
        "32/01 17:00",
        "13/13",
        "13/09 25:00",
        "13/09 17:61",
        "13/09/26",
        "13/09/26 17:00",
        "13/09/126",
    ],
)
def test_malformed_format_date_is_reported(format_date):
    error = _chip_error("Lunch " + format_date, format_date)
    assert "valid date" in error or "must look like" in error


@pytest.mark.parametrize("format_date", ["13/09/1900", "13/09/2038", "13/09/2040 17:00"])
def test_date_outside_telegrams_range_is_reported(format_date):
    assert "outside Telegram's range" in _chip_error("Due " + format_date, format_date)


@pytest.mark.parametrize("format_date", ["13/09/2026", "01/01/2038", "31/12/1901"])
def test_chip_date_survives_serialization(format_date):
    entity = _chip("Due " + format_date, format_date)
    assert BinaryReader(bytes(entity)).tgread_object().date == entity.date


@pytest.mark.asyncio
@pytest.mark.parametrize("format_date", ["13/09/26", "13/09/2040"])
async def test_wrong_chip_date_is_not_sent(client, format_date):
    result = await messages.send_message(
        42, f"Due {format_date}", format_date=format_date, account="test"
    )
    assert result.startswith(f"format_date '{format_date}'")
    client.assert_not_awaited()


@pytest.fixture
def client(monkeypatch):
    cl = AsyncMock()
    monkeypatch.setattr(messages, "get_client", lambda account=None: cl)
    monkeypatch.setattr(messages, "resolve_entity", AsyncMock(return_value=types.User(id=42)))
    return cl


@pytest.mark.asyncio
async def test_send_message_attaches_chip_entity(client):
    text = "TODO 13/09 17:00"
    result = await messages.send_message(
        42, text, format_date="13/09 17:00", account="test", silent=True
    )
    assert "successfully" in result
    req = client.await_args.args[0]
    assert isinstance(req, functions.messages.SendMessageRequest)
    assert req.message == text
    assert len(req.entities) == 1
    assert isinstance(req.entities[0], types.MessageEntityFormattedDate)
    assert (req.entities[0].offset, req.entities[0].length) == (5, _utf16_length("13/09 17:00"))
    assert req.silent is True


@pytest.mark.asyncio
async def test_send_message_without_chip_keeps_telethon_path(client):
    await messages.send_message(42, "plain", account="test")
    assert client.send_message.await_count == 1
    assert client.await_args is None


@pytest.mark.asyncio
async def test_send_message_passes_silent_to_telethon(client):
    await messages.send_message(42, "quiet", silent=True)

    assert client.send_message.await_args.kwargs["silent"] is True


@pytest.mark.asyncio
async def test_reply_to_message_attaches_chip_entity(client):
    result = await messages.reply_to_message(
        42,
        7,
        "At 13/09 17:00 ok",
        format_date="13/09 17:00",
        account="test",
        silent=True,
    )
    assert "Replied" in result
    req = client.await_args.args[0]
    assert isinstance(req, functions.messages.SendMessageRequest)
    assert isinstance(req.reply_to, types.InputReplyToMessage)
    assert req.reply_to.reply_to_msg_id == 7
    assert isinstance(req.entities[0], types.MessageEntityFormattedDate)
    assert req.silent is True


@pytest.mark.asyncio
async def test_reply_to_message_passes_silent_to_telethon(client):
    await messages.reply_to_message(42, 7, "quiet", silent=True)

    assert client.send_message.await_args.kwargs["silent"] is True


@pytest.mark.asyncio
async def test_edit_message_attaches_chip_entity(client):
    result = await messages.edit_message(
        42, 7, "Due 13/09 17:00", format_date="13/09 17:00", account="test"
    )
    assert "edited" in result
    req = client.await_args.args[0]
    assert isinstance(req, functions.messages.EditMessageRequest)
    assert req.id == 7
    assert isinstance(req.entities[0], types.MessageEntityFormattedDate)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, text_arg",
    [
        (messages.send_message, "message"),
        (messages.reply_to_message, "text"),
        (messages.edit_message, "new_text"),
    ],
)
async def test_chip_conflicts_with_parse_mode(client, tool, text_arg):
    kwargs = {"message_id": 7} if tool is not messages.send_message else {}
    result = await tool(
        42,
        **{text_arg: "13/09 17:00"},
        format_date="13/09 17:00",
        parse_mode="html",
        account="test",
        **kwargs,
    )
    assert "plain-text" in result
    client.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_chip_text_returns_error(client):
    result = await messages.send_message(42, "Lunch", format_date="13/09 17:00", account="test")
    assert result.startswith("format_date")
    client.assert_not_awaited()


@pytest.mark.parametrize("name", ["send_message", "reply_to_message", "edit_message"])
def test_mcp_descriptions_explain_format_date(name):
    description = runtime.mcp._tool_manager.get_tool(name).description
    assert "format_date" in description
    assert "'13/09', '13/09/2026', or '13/09 17:00'" in description
