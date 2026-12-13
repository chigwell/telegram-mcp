"""Offline compatibility of local tools with the updated Telegram SDK and MCP."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import errors, functions, types

from telegram_mcp.tools import messages


@pytest.mark.asyncio
@pytest.mark.parametrize("inline", [False, True])
async def test_mini_apps_still_open_with_the_right_request(inline, monkeypatch):
    url = "https://example.test/mini"
    if inline:
        button = types.KeyboardInlineButton(
            text="Start", type=types.InlineButtonTypeWebView(url=url)
        )
        markup = types.ReplyInlineMarkup(rows=[types.KeyboardInlineButtonRow(buttons=[button])])
        expected = functions.messages.RequestWebViewRequest
    else:
        button = types.KeyboardButton(text="Start", type=types.ButtonTypeSimpleWebView(url=url))
        markup = types.ReplyKeyboardMarkup(rows=[types.KeyboardButtonRow(buttons=[button])])
        expected = functions.messages.RequestSimpleWebViewRequest
    message = SimpleNamespace(id=1, date=datetime.now(timezone.utc), reply_markup=markup)
    query_id = -8765432109876543210
    client = AsyncMock(return_value=types.WebViewResultUrl(url=url, query_id=query_id))
    client.get_messages.return_value = [message]
    monkeypatch.setattr(messages, "get_client", lambda account: client)
    monkeypatch.setattr(messages, "resolve_entity", AsyncMock(return_value="bot"))
    monkeypatch.setattr(messages, "ensure_connected", AsyncMock())
    buttons = await messages.list_inline_buttons(chat_id=42, account="sample")
    assert json.loads(buttons)["results"][0]["web_app"] is True
    result = await messages.press_inline_button(chat_id=42, button_index=0, account="sample")
    data = json.loads(result)
    assert data["web_app_url"] == url
    assert isinstance(client.await_args.args[0], expected)
    assert client.await_count == 1
    if inline:
        assert data["web_app_query_id"] == str(query_id)
        client.return_value = True
        await messages.prolong_web_view(
            chat_id=42, query_id=data["web_app_query_id"], account="sample"
        )
        request = client.await_args.args[0]
        assert isinstance(request, functions.messages.ProlongWebViewRequest)
        assert request.peer == request.bot == "bot"
        assert request.query_id == query_id
    else:
        assert "web_app_query_id" not in data

    client.side_effect = errors.FloodWaitError(request=None, capture=90)
    refused = await messages.press_inline_button(chat_id=42, button_index=0, account="sample")
    assert "90 seconds" in refused
    calls = client.await_count
    deferred = await messages.press_inline_button(chat_id=42, button_index=0, account="sample")
    assert "FloodGate" in deferred
    assert client.await_count == calls


@pytest.mark.asyncio
async def test_expired_web_view_closes_without_reopening_the_bot(monkeypatch):
    client = AsyncMock(side_effect=errors.QueryIdInvalidError(request=None))
    monkeypatch.setattr(messages, "get_client", lambda account: client)
    monkeypatch.setattr(messages, "resolve_entity", AsyncMock(return_value="bot"))
    result = await messages.prolong_web_view(chat_id=42, query_id="6543", account="sample")
    assert "close" in result.lower()
    assert client.await_count == 1
    assert isinstance(client.await_args.args[0], functions.messages.ProlongWebViewRequest)
