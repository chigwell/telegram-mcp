"""Both export entry points apply access checks before resuming or reading."""

import json
from types import SimpleNamespace

import pytest

from telegram_mcp import runtime
from telegram_mcp.tools import messages


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["export_chat_history", "export_unread_messages"])
@pytest.mark.parametrize("case", ["allowed", "denied", "topic"])
async def test_export_checks_access_before_resume(monkeypatch, tmp_path, tool, case):
    calls = []
    entity = SimpleNamespace(id=42)
    client = SimpleNamespace()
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
    exported = json.loads(out.read_text(encoding="utf-8"))["chats"]["42"]
    assert calls == [("resolve", 42), ("allowed", 42)] + (
        [] if case == "denied" else [("topics", 42)]
    )
    if case == "allowed":
        assert exported == {"previous": True}
        assert result["chats_skipped"] == 1
    elif case == "denied":
        assert exported == {"error": "access denied"}
    else:
        assert exported == {"error": messages.topic_limited_tool_message(42, {7}, tool)}
    assert result["messages_exported"] == 0
