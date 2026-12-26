"""Both export entry points apply access checks before resuming or reading."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from telegram_mcp import runtime
from telegram_mcp.tools import messages


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["export_chat_history", "export_unread_messages"])
@pytest.mark.parametrize("case", ["allowed", "denied", "topic"])
async def test_export_checks_access_before_resume(monkeypatch, tmp_path, tool, case):
    calls = []
    entity = SimpleNamespace(id=42)
    client = SimpleNamespace(get_dialogs=AsyncMock(), get_messages=AsyncMock())
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [tmp_path.resolve()])
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)

    async def resolve(chat_id, selected_client):
        calls.append(("resolve", chat_id))
        assert selected_client is client
        return entity

    def allowed(chat_id, chat):
        calls.append(("allowed", chat_id))
        assert chat is entity
        return case != "denied"

    def topics(chat_id, chat):
        calls.append(("topics", chat_id))
        assert chat is entity
        return {7} if case == "topic" else None

    monkeypatch.setattr(messages, "resolve_entity", resolve)
    monkeypatch.setattr(messages, "is_chat_allowlist_enabled", lambda: True)
    monkeypatch.setattr(messages, "is_chat_allowed", allowed)
    monkeypatch.setattr(messages, "check_chat_access", lambda chat_id, chat: "access denied")
    monkeypatch.setattr(messages, "get_allowed_topics", topics)
    monkeypatch.setattr(messages, "get_marked_id", lambda chat: chat.id)
    out = tmp_path / "export.json"
    out.write_text(json.dumps({"chats": {"42": {"previous": True}}}), encoding="utf-8")
    kwargs = {"output_path": str(out), "resume": True}
    kwargs.update({"chat_id": "42"} if tool == "export_chat_history" else {"chat_ids": ["42"]})

    result = json.loads(await getattr(messages, tool)(**kwargs))
    client.get_dialogs.assert_not_awaited()
    client.get_messages.assert_not_awaited()
    assert calls == [("resolve", 42), ("allowed", 42)] + (
        [] if case == "denied" else [("topics", 42)]
    )
    if case == "allowed":
        expected = {"previous": True}
    elif case == "denied":
        expected = {"error": "access denied"}
    else:
        expected = {"error": messages.topic_limited_tool_message(42, {7}, tool)}
    assert json.loads(out.read_text(encoding="utf-8")) == {"chats": {"42": expected}}
    assert result == {
        "status": "ok",
        "output_path": str(out.resolve()),
        "chats_processed": 0,
        "chats_skipped": 1 if case == "allowed" else 0,
        "messages_exported": 0,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["export_chat_history", "export_unread_messages"])
@pytest.mark.parametrize("requested", ["42", "@alice"])
async def test_export_resume_retries_a_refused_chat(monkeypatch, tmp_path, tool, requested):
    entity = SimpleNamespace(id=42)
    client = SimpleNamespace(
        get_dialogs=AsyncMock(return_value=[]), get_messages=AsyncMock(return_value=[])
    )
    allowed = False
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [tmp_path.resolve()])
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", AsyncMock(return_value=entity))
    monkeypatch.setattr(messages, "is_chat_allowlist_enabled", lambda: True)
    monkeypatch.setattr(messages, "is_chat_allowed", lambda chat_id, chat: allowed)
    monkeypatch.setattr(messages, "check_chat_access", lambda chat_id, chat: "access denied")
    monkeypatch.setattr(messages, "get_allowed_topics", lambda chat_id, chat: None)
    monkeypatch.setattr(messages, "get_marked_id", lambda chat: chat.id)
    out = tmp_path / "export.json"
    out.write_text(json.dumps({"chats": {"7": {"previous": True}}}), encoding="utf-8")
    kwargs = {"output_path": str(out)}
    kwargs.update(
        {"chat_id": requested} if tool == "export_chat_history" else {"chat_ids": [requested]}
    )

    async def export():
        result = json.loads(await getattr(messages, tool)(**kwargs))
        chats = json.loads(out.read_text(encoding="utf-8"))["chats"]
        return chats, result["chats_processed"], result["chats_skipped"]

    refused = {"7": {"previous": True}, requested: {"error": "access denied"}}
    assert await export() == (refused, 0, 0)

    allowed = True
    chats, processed, skipped = await export()
    assert (processed, skipped) == (1, 0)
    assert set(chats) == {"7", "42"}
    assert chats["7"] == {"previous": True}
    assert chats["42"]["messages_exported"] == 0

    # The chat is exported now, so the next run skips it.
    assert await export() == (chats, 0, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", ["42", "@alice"])
@pytest.mark.parametrize("lookup", ["fails", "misses the chat"])
async def test_export_unread_keeps_the_refusal_when_the_unread_count_is_unknown(
    monkeypatch, tmp_path, requested, lookup
):
    entity = SimpleNamespace(id=42)
    # A full page of other dialogs says nothing about a chat that is not on it.
    others = [SimpleNamespace(entity=SimpleNamespace(id=1000 + i)) for i in range(500)]
    get_dialogs = AsyncMock(return_value=others)
    if lookup == "fails":
        get_dialogs = AsyncMock(side_effect=ConnectionError("lookup failed"))
    client = SimpleNamespace(get_dialogs=get_dialogs, get_messages=AsyncMock())
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [tmp_path.resolve()])
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", AsyncMock(return_value=entity))
    monkeypatch.setattr(messages, "_export_access_error", lambda *args: None)
    monkeypatch.setattr(messages, "get_marked_id", lambda chat: chat.id)
    out = tmp_path / "export.json"
    before = json.dumps({"chats": {requested: {"error": "access denied"}}})
    out.write_text(before, encoding="utf-8")

    result = await messages.export_unread_messages(chat_ids=[requested], output_path=str(out))

    assert "error" in result.lower()
    assert '"status": "ok"' not in result
    assert out.read_text(encoding="utf-8") == before
    get_dialogs.assert_awaited_once()
    client.get_messages.assert_not_awaited()
