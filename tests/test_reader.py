import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from telethon import types, utils

import main
import telegram_mcp
from telegram_mcp import server as api
from telegram_mcp import reader, runner, runtime
from telegram_mcp.event_protocol import EventRequest, install_events

pytestmark = pytest.mark.asyncio


def dialog(uid, archive=False):
    user = types.User(uid, username=f"user{uid}", access_hash=100)
    return NS(
        id=uid,
        entity=user,
        input_entity=utils.get_input_peer(user),
        title=f"Title{uid}",
        folder_id=1 if archive else None,
        unread_count=0,
        dialog=NS(unread_mark=False),
    )


@pytest.fixture
def client(monkeypatch):
    edu = types.DialogFilter(
        2,
        types.TextWithEntities("Edu", []),
        [types.InputPeerUser(1, 100)],
        [types.InputPeerUser(2, 100)],
        [types.InputPeerUser(3, 100)],
    )
    cl = AsyncMock(return_value=NS(filters=[edu]))
    cl.dialogs = [dialog(4), dialog(1), dialog(2), dialog(3), dialog(5, True)]

    async def dialogs():
        for d in cl.dialogs:
            yield d

    cl.iter_dialogs = dialogs
    monkeypatch.setattr(runtime, "clients", {"default": cl})
    for key in (
        "TELEGRAM_ALLOWED_FOLDERS",
        "TELEGRAM_ALLOWED_CHAT_IDS",
        "TELEGRAM_BLOCKED_CHAT_IDS",
    ):
        monkeypatch.delenv(key, raising=False)
    return cl


async def test_fixed_surface(monkeypatch):
    monkeypatch.setenv("TELEGRAM_EXPOSED_TOOLS", "all")
    monkeypatch.setenv("TELEGRAM_MCP_HTTP_TOKEN", "a" * 40)
    server = main.mcp
    assert server is runner.mcp is reader.mcp
    assert server is api.get_server() is telegram_mcp.mcp
    assert server is not runtime.mcp
    server.streamable_http_app()
    server.sse_app()
    install_events(server)
    assert EventRequest not in server._mcp_server.request_handlers
    tools = await server.list_tools()
    assert {t.name for t in tools} == {
        "list_chats",
        "get_chats",
        "get_chat",
        "list_messages",
        "search_messages",
        "get_messages",
    }
    assert all(t.annotations.readOnlyHint for t in tools)
    assert not await server.list_resources()
    for name in ("send_message", "search_global", "resolve_username", "wait_for_events"):
        with pytest.raises(ToolError):
            await server.call_tool(name, {})


async def test_union_pagination_and_revocation(client):
    assert [r["id"] for r in json.loads(await reader.list_chats())] == [1, 2, 5]
    assert json.loads(await reader.get_chats(page=3, page_size=1))[0]["id"] == 5
    assert json.loads(await reader.get_chat("@USER2"))["id"] == 2
    assert json.loads(await reader.get_chat("5"))["archived"]
    client.dialogs[-1].folder_id = None
    client.return_value.filters.clear()
    assert json.loads(await reader.list_chats()) == []
    with pytest.raises(ToolError):
        await reader.get_chat(5)


@pytest.mark.parametrize(
    "target", [4, "4", "user4", "@USER4", "https://t.me/user4", -1, -1000000000001, 3]
)
async def test_direct_denied(client, target):
    for name, extra in [
        ("get_chat", {}),
        ("get_messages", {"message_ids": [1]}),
        ("list_messages", {}),
        ("search_messages", {"query": "foo"}),
    ]:
        with pytest.raises(ToolError, match="Chat unavailable"):
            await reader.mcp.call_tool(name, {"chat_id": target, **extra})
    client.get_entity.assert_not_called()
    client.iter_messages.assert_not_called()


async def test_categories_exclusions_and_missing_folder(client):
    f = client.return_value.filters[0]
    f.non_contacts = True
    assert {r["id"] for r in json.loads(await reader.list_chats())} == {1, 2, 4, 5}
    f.exclude_read = True
    assert {r["id"] for r in json.loads(await reader.list_chats())} == {1, 2, 5}
    client.return_value.filters.append(f)
    assert [r["id"] for r in json.loads(await reader.list_chats())] == [5]
    client.side_effect = RuntimeError("offline")
    with pytest.raises(RuntimeError):
        await reader.get_chat(5)


async def test_foreign_message_id(client):
    async def history(peer, **kwargs):
        assert utils.get_peer_id(peer) == 1
        for cid in (4, 1):
            yield NS(
                chat_id=cid,
                id=cid,
                date=datetime.now(timezone.utc),
                message=str(cid),
                sender_id=cid,
                media=None,
            )

    client.iter_messages = history
    rows = json.loads(await reader.get_messages("@user1", message_ids=[4, 1]))
    assert [r["id"] for r in rows] == [1]


async def test_http_reader(client, monkeypatch):
    from starlette.testclient import TestClient

    token = "x" * 40
    monkeypatch.setenv("TELEGRAM_MCP_HTTP_TOKEN", token)
    with TestClient(api.get_http_app(), base_url="http://localhost:8765") as http:

        def call(name, args):
            return http.post(
                "/mcp",
                headers={
                    "MCP-Protocol-Version": "2026-07-28",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": args},
                },
            )

        assert call("list_chats", {}).status_code == 401
        http.headers["Authorization"] = "Bearer " + token
        listing = call("list_chats", {})
        assert listing.status_code == 200
        assert "Title5" in listing.text and "Title4" not in listing.text
        assert "Chat unavailable" in call("get_chat", {"chat_id": "@user4"}).text
        assert '"isError":true' in call("send_message", {}).text
        client.send_message.assert_not_called()


async def test_archive_independent_of_exclusions(client):
    client.dialogs[3].folder_id = 1
    assert json.loads(await reader.get_chat(3))["archived"]
    client.return_value.filters.clear()
    assert json.loads(await reader.get_chat(3))["archived"]
    client.dialogs[3].input_entity = None
    with pytest.raises(ToolError):
        await reader.search_messages(3, "private")
    client.iter_messages.assert_not_called()
