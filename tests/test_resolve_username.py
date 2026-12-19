"""Unit tests for resolve_username tool and normalize_username helper."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import functions, types

from telegram_mcp.tools import chats
from telegram_mcp.tools.chats import normalize_username, resolve_username


def test_normalize_username_variants():
    assert normalize_username("durov") == "durov"
    assert normalize_username("@durov") == "durov"
    assert normalize_username("  @durov  ") == "durov"
    assert normalize_username("https://t.me/durov") == "durov"
    assert normalize_username("http://t.me/durov/") == "durov"
    assert normalize_username("t.me/durov") == "durov"
    assert normalize_username("https://t.me/durov?start=ref") == "durov"
    assert normalize_username("") == ""
    assert normalize_username("   ") == ""


@pytest.mark.parametrize(
    "link",
    [
        "https://t.me/durov/123",
        "t.me/durov/123?single",
        "https://t.me/s/durov",
        "https://t.me/s/durov/123",
        "https://telegram.me/durov",
        "telegram.me/durov/123",
        "HTTPS://T.ME/durov",
        "https://www.t.me/durov",
        "t.me/durov#x",
    ],
)
def test_normalize_username_post_and_preview_links(link):
    assert normalize_username(link) == "durov"


def test_normalize_username_preview_of_reserved_word_channel():
    assert normalize_username("https://t.me/s/share/123") == "share"


@pytest.mark.parametrize(
    "link, expected",
    [
        ("https://t.me/c/1626974925/42", "c/1626974925/42"),
        ("https://t.me/joinchat/AAAA", "joinchat/AAAA"),
        ("https://t.me/+AbCdEf", "+AbCdEf"),
        ("https://t.me/addstickers/Foo", "addstickers/Foo"),
        ("https://t.me/boost/durov", "boost/durov"),
        ("https://t.me/login/123", "login/123"),
        ("https://t.me/share/url", "share/url"),
        ("https://www.t.me/share?url=https%3A%2F%2Fexample.com", "https://www.t.me/share"),
        ("https://telegram.me/proxy?server=x&port=443&secret=abc", "https://telegram.me/proxy"),
        ("https://t.me/c/1626974925/42/?single", "c/1626974925/42/"),
        ("https://telegram.me/joinchat/AAAA", "https://telegram.me/joinchat/AAAA"),
        ("https://www.t.me/+AbC", "https://www.t.me/+AbC"),
        ("HTTPS://T.ME/c/1/2", "HTTPS://T.ME/c/1/2"),
        ("https://t.me/S/durov", "S/durov"),
        ("https://t.me/JoinChat/AAAA", "JoinChat/AAAA"),
        ("https://t.me/durov/\u0661\u0662\u0663", "durov/\u0661\u0662\u0663"),
        ("@durov#x", "durov#x"),
        ("durov/?x", "durov/"),
    ],
)
def test_normalize_username_keeps_other_link_paths(link, expected):
    """Inputs that are not a plain username link give the same result as before."""
    assert normalize_username(link) == expected


@pytest.mark.asyncio
async def test_resolve_username_accepts_post_link(monkeypatch):
    """A post_link from a forwarded message resolves its channel."""
    mock_response = SimpleNamespace(
        peer=types.PeerChannel(channel_id=987654321),
        users=[],
        chats=[SimpleNamespace(id=987654321, title="Durov's Channel", broadcast=True)],
    )
    cl = AsyncMock()
    cl.return_value = mock_response
    monkeypatch.setattr(chats, "get_client", lambda account=None: cl)
    monkeypatch.setattr(chats, "ensure_connected", AsyncMock())

    data = json.loads(await resolve_username("https://t.me/durov/123"))

    assert cl.call_args[0][0].username == "durov"
    assert data["username"] == "durov"
    assert data["peer_type"] == "channel"


@pytest.mark.asyncio
async def test_resolve_username_user_success(monkeypatch):
    mock_user = SimpleNamespace(
        id=1234567,
        first_name="Pavel",
        last_name="Durov",
        phone="+1234567890",
        bot=False,
        verified=True,
    )
    mock_response = SimpleNamespace(
        peer=types.PeerUser(user_id=1234567),
        users=[mock_user],
        chats=[],
    )

    cl = AsyncMock()
    cl.return_value = mock_response

    monkeypatch.setattr(chats, "get_client", lambda account=None: cl)
    monkeypatch.setattr(chats, "ensure_connected", AsyncMock())

    raw = await resolve_username("@durov")
    data = json.loads(raw)

    assert data["query"] == "@durov"
    assert data["username"] == "durov"
    assert data["peer_id"] == 1234567
    assert data["peer_type"] == "user"
    assert data["first_name"] == "Pavel"
    assert data["last_name"] == "Durov"
    assert data["verified"] is True
    assert data["is_bot"] is False

    # Verify request sent normalized username without '@'
    call_req = cl.call_args[0][0]
    assert isinstance(call_req, functions.contacts.ResolveUsernameRequest)
    assert call_req.username == "durov"


@pytest.mark.asyncio
async def test_resolve_username_channel_success(monkeypatch):
    mock_channel = SimpleNamespace(
        id=987654321,
        title="Telegram News",
        broadcast=True,
        megagroup=False,
        participants_count=50000,
    )
    mock_response = SimpleNamespace(
        peer=types.PeerChannel(channel_id=987654321),
        users=[],
        chats=[mock_channel],
    )

    cl = AsyncMock()
    cl.return_value = mock_response

    monkeypatch.setattr(chats, "get_client", lambda account=None: cl)
    monkeypatch.setattr(chats, "ensure_connected", AsyncMock())
    monkeypatch.setattr(chats, "get_marked_id", lambda c: -1000000000000 - c.id)

    raw = await resolve_username("https://t.me/telegram")
    data = json.loads(raw)

    assert data["username"] == "telegram"
    assert data["peer_id"] == -1000987654321
    assert data["peer_type"] == "channel"
    assert data["title"] == "Telegram News"
    assert data["broadcast"] is True
    assert data["participants_count"] == 50000


@pytest.mark.asyncio
async def test_resolve_username_invalid_empty():
    res = await resolve_username("   @@@   ")
    assert "Invalid username" in res


@pytest.mark.asyncio
async def test_resolve_username_error_handling(monkeypatch):
    cl = AsyncMock()
    cl.side_effect = ValueError("Username not found")

    monkeypatch.setattr(chats, "get_client", lambda account=None: cl)
    monkeypatch.setattr(chats, "ensure_connected", AsyncMock())

    res = await resolve_username("unknown_user_404")
    assert "error" in res.lower()


@pytest.mark.asyncio
async def test_resolve_username_reports_its_own_tool_and_keeps_the_exception_out(monkeypatch):
    """A failure must answer with this tool's own code, not with the transport's text.

    The handler was called with the sibling helper's name in the exception slot,
    so the caught exception landed in the error-code prefix: the reply carried
    the exception message inside its code and the tool name it answered under was
    `normalize_username` instead of `resolve_username`.
    """
    cl = AsyncMock()
    cl.side_effect = RuntimeError("network down")

    monkeypatch.setattr(chats, "get_client", lambda account=None: cl)
    monkeypatch.setattr(chats, "ensure_connected", AsyncMock())

    res = await resolve_username("@durov")

    assert "network down" not in res
    assert res.startswith("An error occurred (code: GEN-ERR-")
