"""Both history exports write the same file and return the same summary."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from telegram_mcp import runtime
from telegram_mcp.tools import messages

SUMMARY_KEYS = {
    "status",
    "output_path",
    "chats_processed",
    "chats_skipped",
    "messages_exported",
}


def _fake_message(msg_id):
    """Minimal Telethon-like message that message_to_dict can serialize."""
    return SimpleNamespace(
        id=msg_id,
        date=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        message="hello",
        sender=SimpleNamespace(
            first_name="Alice", last_name="Smith", title=None, username="alice"
        ),
        sender_id=42,
        out=False,
        reply_to=None,
        fwd_from=None,
        media=None,
        photo=SimpleNamespace(id=1),
        document=None,
        web_preview=None,
        grouped_id=None,
        reactions=None,
        entities=None,
        rich_message=None,
        sticker=None,
        voice=None,
        video_note=None,
        video=None,
        audio=None,
        gif=None,
        file=None,
        via_bot_id=None,
        edit_date=None,
        pinned=False,
        views=None,
        forwards=None,
        replies=None,
        buttons=None,
        action=None,
        ttl_period=None,
        forward=None,
    )


class FakeExportClient:
    """Async Telethon client stub covering both export entry points."""

    def __init__(self, chat_id, unread_count=1):
        self._chat_id = chat_id
        self._unread_count = unread_count

    async def get_dialogs(self, limit=500):
        return [
            SimpleNamespace(
                entity=SimpleNamespace(id=self._chat_id), unread_count=self._unread_count
            )
        ]

    async def get_messages(
        self, entity, limit=100, offset_id=0, offset_date=None, add_offset=0, **kwargs
    ):
        start = add_offset if add_offset else 0
        return [_fake_message(self._chat_id)][start : start + limit]


def _patch_export(monkeypatch, client, root):
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root.resolve()])
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "is_chat_allowlist_enabled", lambda: False)
    monkeypatch.setattr(messages, "get_marked_id", lambda entity: entity.id)

    async def fake_resolve(raw_id, cl):
        assert cl is client
        return SimpleNamespace(id=int(raw_id), title=f"Chat {raw_id}")

    monkeypatch.setattr(messages, "resolve_entity", fake_resolve)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["export_chat_history", "export_unread_messages"])
async def test_export_summary_and_records_are_the_same_for_both_tools(monkeypatch, tmp_path, tool):
    chat_id = 4242
    client = FakeExportClient(chat_id)
    _patch_export(monkeypatch, client, tmp_path)

    out = tmp_path / "export.json"
    kwargs = {"output_path": str(out)}
    kwargs.update(
        {"chat_id": chat_id} if tool == "export_chat_history" else {"chat_ids": [chat_id]}
    )

    summary = json.loads(await getattr(messages, tool)(**kwargs))

    assert set(summary) == SUMMARY_KEYS
    assert summary["status"] == "ok"
    assert summary["output_path"] == str(out.resolve())
    assert summary["chats_processed"] == 1
    assert summary["chats_skipped"] == 0
    assert summary["messages_exported"] == 1

    exported = json.loads(out.read_text(encoding="utf-8"))
    assert set(exported) == {"chats"}
    record = exported["chats"][str(chat_id)]["messages"][0]
    assert record["id"] == chat_id
    assert record["media"] == "photo"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["export_chat_history", "export_unread_messages"])
@pytest.mark.parametrize("count", [0, 1])
async def test_export_resume_skips_an_alias_for_a_chat_exported_in_the_same_run(
    monkeypatch, tmp_path, tool, count
):
    chat_id = 4242
    # The dialog count may exceed the number of messages actually returned.
    client = FakeExportClient(chat_id, unread_count=2)
    _patch_export(monkeypatch, client, tmp_path)
    read_messages = AsyncMock(return_value=[_fake_message(7)] if count else [])
    monkeypatch.setattr(client, "get_messages", read_messages)
    monkeypatch.setattr(messages, "message_to_dict", lambda msg, chat_id: {"id": msg.id})

    async def resolve(identifier, cl):
        assert identifier in (chat_id, "@alias")
        assert cl is client
        return SimpleNamespace(id=chat_id, title="Shared chat")

    monkeypatch.setattr(messages, "resolve_entity", resolve)
    out = tmp_path / "export.json"
    identifiers = [str(chat_id), "@alias"]
    chat_parameter = "chat_id" if tool == "export_chat_history" else "chat_ids"

    summary = json.loads(
        await getattr(messages, tool)(output_path=str(out), **{chat_parameter: identifiers})
    )

    assert summary == {
        "status": "ok",
        "output_path": str(out.resolve()),
        "chats_processed": 1,
        "chats_skipped": 1,
        "messages_exported": count,
    }
    metadata = (
        {"chat_title": "Shared chat"}
        if tool == "export_chat_history"
        else {"unread_count_at_export": 2}
    )
    entry = {
        "chat_id": chat_id,
        **metadata,
        "messages_exported": count,
        "messages": [{"id": 7, "media": "photo"}] if count else [],
    }
    assert out.read_text(encoding="utf-8") == json.dumps(
        {"chats": {str(chat_id): entry}}, indent=2
    )
    read_messages.assert_awaited_once()
