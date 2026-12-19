"""silent on create_poll and send_contact.

#395 gave silent to the other send tools; these two build a raw SendMediaRequest
and had no way to set its silent flag, so a poll or a contact always rang.
"""

from unittest.mock import MagicMock

import pytest
from telethon.tl import functions

from telegram_mcp import runtime
from telegram_mcp.tools import contacts, messages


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


async def _poll(**kwargs):
    return await messages.create_poll(
        chat_id=-1001234567890, question="Lunch?", options=["Yes", "No"], **kwargs
    )


async def _contact(**kwargs):
    return await contacts.send_contact(
        chat_id=-1001234567890, phone_number="+10000000000", first_name="Ann", **kwargs
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("module, send", [(messages, _poll), (contacts, _contact)])
async def test_silent_reaches_the_request(monkeypatch, module, send):
    sent = _media_client(monkeypatch, module)

    await send(silent=True)

    assert len(sent) == 1
    assert isinstance(sent[0], functions.messages.SendMediaRequest)
    assert sent[0].silent is True


@pytest.mark.asyncio
@pytest.mark.parametrize("module, send", [(messages, _poll), (contacts, _contact)])
async def test_default_still_notifies(monkeypatch, module, send):
    sent = _media_client(monkeypatch, module)

    await send()

    assert not sent[0].silent


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["create_poll", "send_contact"])
async def test_schema_exposes_optional_silent(tool):
    tools = {t.name: t for t in await runtime.mcp.list_tools()}
    prop = tools[tool].inputSchema["properties"]["silent"]

    assert prop["type"] == "boolean"
    assert prop["default"] is False
    assert "silent" not in tools[tool].inputSchema.get("required", [])
