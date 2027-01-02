from unittest.mock import AsyncMock
from datetime import datetime, timezone
from types import SimpleNamespace
import pytest
from telethon import types as t
from telegram_mcp import runtime
from telegram_mcp.tools import messages
from telegram_mcp.rich_format import render_rich, response, MAX_RESPONSE


@pytest.fixture
def client(monkeypatch):
    msg = t.Message(
        id=7,
        peer_id=t.PeerUser(42),
        date=datetime.now(timezone.utc),
        message="",
        rich_message=t.RichMessage(
            [
                t.PageBlockHeading1(t.TextPlain("Test")),
                t.PageBlockPreformatted(t.TextPlain("  a\n\n\n  b\x00"), "py"),
            ],
            [],
            [],
        ),
    )
    c = SimpleNamespace(get_messages=AsyncMock(return_value=[msg]))
    monkeypatch.setattr(runtime, "clients", {"default": c})
    monkeypatch.setattr(messages, "get_client", lambda account=None: c)
    monkeypatch.setattr(
        messages, "resolve_entity", AsyncMock(return_value=t.User(id=42, first_name="Test"))
    )
    monkeypatch.setenv("TELEGRAM_TRANSCRIBE", "off")
    return c


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [None, [7, 9]])
async def test_formats(client, ids):
    call = messages.get_messages
    original = await call(42, message_ids=ids)
    assert original == await call(42, message_ids=ids, rich_format="plain")
    rendered = await call(42, message_ids=ids, rich_format="markdown")
    assert "# Test" in rendered and "ID: 7" in rendered and "# Test" not in original
    assert r"  a\n\n\n  b" in rendered and "\x00" not in rendered
    if ids:
        assert rendered.endswith("Not found: [9]")
    msg = client.get_messages.return_value[0]
    msg.message = "original"
    assert await call(42) == await call(42, rich_format="markdown")


@pytest.mark.asyncio
async def test_no_read_on_error(client, monkeypatch):
    assert "rich_format" in await messages.get_messages(42, rich_format="future")
    messages.resolve_entity.assert_not_awaited()
    monkeypatch.setattr(messages, "is_chat_allowlist_enabled", lambda: True)
    monkeypatch.setattr(messages, "is_chat_allowed", lambda *a: False)
    monkeypatch.setattr(messages, "check_chat_access", lambda *a: "Denied")
    result = await messages.get_messages(42, rich_format="markdown")
    assert "# Test" not in result
    client.get_messages.assert_not_awaited()


def test_response_limit():
    assert response(["a" * MAX_RESPONSE]) == "a" * MAX_RESPONSE
    for n in (-1, 0, 1):
        data = response(["a" * (MAX_RESPONSE - 10), "123", "x" * (5 + n)])
        assert len(data) <= MAX_RESPONSE
        assert ("truncated" in data) == (n > 0)


@pytest.mark.parametrize("extra", [-1, 0, 1])
def test_node_boundaries(extra):
    texts = [t.TextPlain("a") for _ in range(4094 + extra)]
    blocks = [t.PageBlockParagraph(t.TextConcat(texts))]

    def run():
        return render_rich(SimpleNamespace(rich_message=t.RichMessage(blocks, [], [])))

    assert run()["truncated"] == (extra > 0)
    node = t.TextPlain("end")
    for _ in range(30 + extra):
        node = t.TextConcat([node])
    blocks[:] = [t.PageBlockParagraph(node)]
    assert run()["truncated"] == (extra > 0)


@pytest.mark.asyncio
async def test_bad_mode_before_allowlist_lookup(client, monkeypatch):
    lookup = AsyncMock()
    monkeypatch.setattr(runtime, "is_chat_allowlist_enabled", lambda: True)
    monkeypatch.setattr(runtime, "is_chat_allowed", lambda *a: False)
    monkeypatch.setattr(runtime, "resolve_entity", lookup)
    assert "rich_format" in await messages.get_messages("example_user", rich_format="bad")
    lookup.assert_not_awaited()
    client.get_messages.assert_not_awaited()


def test_fence_after_cleanup():
    pre = t.PageBlockPreformatted(t.TextPlain("a\n``\x00`\nb"), "py")
    result = render_rich(SimpleNamespace(rich_message=t.RichMessage([pre], [], [])))
    assert result["text"] == "````py\na\n```\nb\n````"


def test_countdown_and_author():
    items = [t.PageListOrderedItemText(t.TextPlain(x)) for x in ("A", "B")]
    blocks = [
        t.PageBlockOrderedList(items, reversed=True, start=2),
        t.PageBlockAuthorDate(t.TextPlain("Alice"), 0),
    ]
    result = render_rich(SimpleNamespace(rich_message=t.RichMessage(blocks, [], [])))
    assert "2. A\n1. B" in result["text"]
    assert "Alice" in result["text"] and result["partial"]
