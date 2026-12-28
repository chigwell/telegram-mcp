"""Offline tests for export_unread_messages (Issue #162)."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from telegram_mcp import runtime
from telegram_mcp.tools import messages


def _fake_message(msg_id, text="hello"):
    """Minimal Telethon-like message that message_to_dict can serialize."""
    return SimpleNamespace(
        id=msg_id,
        date=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        message=text,
        sender=SimpleNamespace(
            first_name="Alice", last_name="Smith", title=None, username="alice"
        ),
        sender_id=42,
        out=False,
        reply_to=None,
        fwd_from=None,
        media=None,
        photo=None,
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
    """Async Telethon client stub: get_messages + get_dialogs only."""

    def __init__(self, dialogs=None, messages_by_chat=None):
        self._dialogs = list(dialogs or [])
        self._messages_by_chat = dict(messages_by_chat or {})
        self.get_messages_calls = []
        self.get_dialogs_calls = []

    async def get_dialogs(self, limit=500):
        self.get_dialogs_calls.append({"limit": limit})
        return list(self._dialogs)

    async def get_messages(self, entity, limit=100, add_offset=0, offset_id=0, **kwargs):
        self.get_messages_calls.append(
            {"entity": entity, "limit": limit, "add_offset": add_offset, "offset_id": offset_id}
        )
        chat_id = getattr(entity, "id", entity)
        msgs = self._messages_by_chat.get(chat_id, [])
        if offset_id:
            msgs = [msg for msg in msgs if msg.id < offset_id]
        return msgs[add_offset : add_offset + limit]


def _dialog(chat_id, unread_count):
    return SimpleNamespace(
        entity=SimpleNamespace(id=chat_id),
        unread_count=unread_count,
    )


def _patch_export(monkeypatch, client, root):
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root.resolve()])
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "is_chat_allowlist_enabled", lambda: False)
    monkeypatch.setattr(messages, "get_marked_id", lambda entity: entity.id)

    async def fake_resolve(raw_id, cl):
        assert cl is client
        return SimpleNamespace(id=int(raw_id))

    monkeypatch.setattr(messages, "resolve_entity", fake_resolve)


def _summary(result):
    payload = json.loads(result)
    assert "GEN-ERR" not in result
    return payload


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [True, False])
async def test_export_unread_replaces_invalid_previous_json(monkeypatch, tmp_path, resume):
    client = FakeExportClient()
    _patch_export(monkeypatch, client, tmp_path)
    out_file = tmp_path / "unread.json"
    out_file.write_text("{invalid", encoding="utf-8")

    result = await messages.export_unread_messages(
        chat_ids=[], output_path=str(out_file), resume=resume
    )

    assert _summary(result)["status"] == "ok"
    assert json.loads(out_file.read_text(encoding="utf-8")) == {"chats": {}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unread, available, calls",
    [
        (0, 150, []),  # Issue #296: never fetch the whole history for a read chat.
        (100, 150, [(100, 0)]),
        (101, 150, [(100, 0), (1, 51)]),
        (101, 7, [(100, 0)]),
        (101, 100, [(100, 0), (1, 1)]),
    ],
)
async def test_export_unread_pages(tmp_path, monkeypatch, unread, available, calls):
    chat_id = -100123
    history = [_fake_message(i) for i in range(available, 0, -1)]
    client = FakeExportClient(
        dialogs=[_dialog(chat_id, unread_count=unread)],
        messages_by_chat={chat_id: history},
    )
    client.send_read_acknowledge = AsyncMock()
    _patch_export(monkeypatch, client, tmp_path)

    out = tmp_path / "out.json"
    result = await messages.export_unread_messages(chat_ids=[chat_id], output_path=str(out))

    assert [(c["limit"], c["offset_id"]) for c in client.get_messages_calls] == calls
    assert all(c["add_offset"] == 0 for c in client.get_messages_calls)
    client.send_read_acknowledge.assert_not_awaited()
    expected_ids = [msg.id for msg in history[:unread]]
    summary = _summary(result)
    assert summary["chats_processed"] == 1
    assert summary["messages_exported"] == len(expected_ids)
    entry = json.loads(out.read_text(encoding="utf-8"))["chats"][str(chat_id)]
    assert entry["unread_count_at_export"] == unread
    assert entry["messages_exported"] == len(expected_ids)
    assert [msg["id"] for msg in entry["messages"]] == expected_ids


@pytest.mark.asyncio
async def test_export_unread_new_arrival_between_pages(tmp_path, monkeypatch):
    chat_id = -100123
    expected_ids = list(range(202, 0, -2))
    history = [_fake_message(i) for i in expected_ids]

    class BusyClient(FakeExportClient):
        async def get_messages(self, entity, **kwargs):
            page = await super().get_messages(entity, **kwargs)
            if len(self.get_messages_calls) == 1:
                history.insert(0, _fake_message(203))
            return page

    client = BusyClient(
        dialogs=[_dialog(chat_id, unread_count=len(history))],
        messages_by_chat={chat_id: history},
    )
    _patch_export(monkeypatch, client, tmp_path)
    out = tmp_path / "out.json"
    result = await messages.export_unread_messages(chat_ids=[chat_id], output_path=str(out))

    assert _summary(result)["messages_exported"] == len(expected_ids)
    entry = json.loads(out.read_text(encoding="utf-8"))["chats"][str(chat_id)]
    assert [msg["id"] for msg in entry["messages"]] == expected_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("include_media_metadata", [True, False])
async def test_export_creates_output_file_with_messages(
    tmp_path, monkeypatch, include_media_metadata
):
    chat_id = -100123
    msgs = [_fake_message(1, "first"), _fake_message(2, "second")]
    msgs[0].photo = object()
    client = FakeExportClient(
        dialogs=[_dialog(chat_id, unread_count=2)],
        messages_by_chat={chat_id: msgs},
    )
    _patch_export(monkeypatch, client, tmp_path)

    out = tmp_path / "out.json"
    result = await messages.export_unread_messages(
        chat_ids=[chat_id], output_path=str(out), include_media_metadata=include_media_metadata
    )
    summary = _summary(result)

    assert out.exists()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert "chats" in data
    chat_entry = data["chats"][str(chat_id)]
    assert chat_entry["messages_exported"] == 2
    assert len(chat_entry["messages"]) == 2
    if include_media_metadata:
        assert chat_entry["messages"][0]["media"] == "photo"
    else:
        assert "media" not in chat_entry["messages"][0]
    assert summary["messages_exported"] == 2
    assert summary["chats_processed"] == 1


@pytest.mark.asyncio
async def test_export_resume_skips_already_exported_chats(tmp_path, monkeypatch):
    existing_chat = -100123
    new_chat = -100456
    out = tmp_path / "out.json"
    prior = {
        "chats": {
            str(existing_chat): {
                "chat_id": existing_chat,
                "unread_count_at_export": 1,
                "messages_exported": 1,
                "messages": [{"id": 99, "text": "already-exported"}],
                "unique_marker": "keep-me",
            }
        }
    }
    out.write_text(json.dumps(prior), encoding="utf-8")

    client = FakeExportClient(
        dialogs=[
            _dialog(existing_chat, unread_count=5),
            _dialog(new_chat, unread_count=1),
        ],
        messages_by_chat={
            existing_chat: [_fake_message(1, "should-not-be-fetched")],
            new_chat: [_fake_message(10, "new-chat-msg")],
        },
    )
    _patch_export(monkeypatch, client, tmp_path)

    result = await messages.export_unread_messages(
        chat_ids=[existing_chat, new_chat],
        output_path=str(out),
        resume=True,
    )
    summary = _summary(result)

    assert summary["chats_skipped"] == 1
    assert summary["chats_processed"] == 1
    assert summary["messages_exported"] == 1

    data = json.loads(out.read_text(encoding="utf-8"))
    skipped = data["chats"][str(existing_chat)]
    assert skipped["unique_marker"] == "keep-me"
    assert skipped["messages"] == [{"id": 99, "text": "already-exported"}]

    processed = data["chats"][str(new_chat)]
    assert processed["messages_exported"] == 1
    assert processed["messages"][0]["text"] == "new-chat-msg"

    fetched_ids = [call["entity"].id for call in client.get_messages_calls]
    assert existing_chat not in fetched_ids
    assert new_chat in fetched_ids


@pytest.mark.asyncio
async def test_export_no_resume_overwrites(tmp_path, monkeypatch):
    chat_id = -100123
    out = tmp_path / "out.json"
    prior = {
        "chats": {
            str(chat_id): {
                "chat_id": chat_id,
                "unread_count_at_export": 99,
                "messages_exported": 1,
                "messages": [{"id": 999, "text": "PRIOR_DATA_SHOULD_NOT_SURVIVE"}],
                "unique_marker": "old-export",
            }
        }
    }
    out.write_text(json.dumps(prior), encoding="utf-8")

    client = FakeExportClient(
        dialogs=[_dialog(chat_id, unread_count=2)],
        messages_by_chat={chat_id: [_fake_message(1, "fresh-one"), _fake_message(2, "fresh-two")]},
    )
    _patch_export(monkeypatch, client, tmp_path)

    result = await messages.export_unread_messages(
        chat_ids=[chat_id],
        output_path=str(out),
        resume=False,
    )
    summary = _summary(result)

    assert summary["chats_skipped"] == 0
    assert summary["chats_processed"] == 1
    assert summary["messages_exported"] == 2

    data = json.loads(out.read_text(encoding="utf-8"))
    chat_entry = data["chats"][str(chat_id)]
    assert "unique_marker" not in chat_entry
    texts = [m.get("text") for m in chat_entry["messages"]]
    assert "PRIOR_DATA_SHOULD_NOT_SURVIVE" not in texts
    assert texts == ["fresh-one", "fresh-two"]
    assert chat_entry["messages_exported"] == 2
    assert {m["id"] for m in chat_entry["messages"]} == {1, 2}


@pytest.mark.asyncio
async def test_export_returns_json_summary(tmp_path, monkeypatch):
    chat_id = -100123
    client = FakeExportClient(
        dialogs=[_dialog(chat_id, unread_count=2)],
        messages_by_chat={
            chat_id: [_fake_message(1, "a"), _fake_message(2, "b")],
        },
    )
    _patch_export(monkeypatch, client, tmp_path)

    out = tmp_path / "out.json"
    result = await messages.export_unread_messages(chat_ids=[chat_id], output_path=str(out))
    summary = _summary(result)

    assert summary["status"] == "ok"
    assert "chats_processed" in summary
    assert "messages_exported" in summary
    assert "output_path" in summary
    assert summary["chats_processed"] == 1
    assert summary["messages_exported"] == 2
    assert summary["output_path"] == str(out.resolve())


@pytest.mark.asyncio
async def test_export_creates_parent_directories(tmp_path, monkeypatch):
    chat_id = -100123
    client = FakeExportClient(
        dialogs=[_dialog(chat_id, unread_count=1)],
        messages_by_chat={chat_id: [_fake_message(1, "nested")]},
    )
    _patch_export(monkeypatch, client, tmp_path)

    out = tmp_path / "nested" / "dir" / "out.json"
    assert not out.parent.exists()

    result = await messages.export_unread_messages(chat_ids=[chat_id], output_path=str(out))
    summary = _summary(result)

    assert out.parent.is_dir()
    assert out.exists()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert str(chat_id) in data["chats"]
    assert summary["status"] == "ok"
    assert summary["output_path"] == str(out.resolve())


@pytest.mark.asyncio
async def test_export_rejects_path_outside_allowed_roots(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    client = FakeExportClient()
    _patch_export(monkeypatch, client, root)

    outside = tmp_path / "outside.json"
    outside.write_text('{"marker": "fixture"}', encoding="utf-8")

    result = await messages.export_unread_messages(
        chat_ids=[], output_path=str(outside), resume=True
    )

    assert result == "Path is outside allowed roots."
    assert outside.read_text(encoding="utf-8") == '{"marker": "fixture"}'
    assert client.get_messages_calls == []


@pytest.mark.asyncio
async def test_export_disabled_without_allowed_roots(tmp_path, monkeypatch):
    client = FakeExportClient()
    _patch_export(monkeypatch, client, tmp_path)
    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [])

    out = tmp_path / "out.json"
    result = await messages.export_unread_messages(chat_ids=[], output_path=str(out))

    assert "disabled until allowed roots are configured" in result
    assert not out.exists()


@pytest.mark.asyncio
async def test_export_relative_path_resolves_under_first_root(tmp_path, monkeypatch):
    client = FakeExportClient()
    _patch_export(monkeypatch, client, tmp_path)

    result = await messages.export_unread_messages(chat_ids=[], output_path="exports/out.json")
    summary = _summary(result)

    out = tmp_path / "exports" / "out.json"
    assert out.exists()
    assert summary["output_path"] == str(out.resolve())


@pytest.mark.asyncio
async def test_export_passes_numeric_string_ids_to_resolver_as_int(tmp_path, monkeypatch):
    # Numeric chat_ids sent as strings must reach resolve_entity as ints:
    # Telethon treats a str as a username/phone and fails to find the chat.
    chat_id = -100123
    client = FakeExportClient(dialogs=[_dialog(chat_id, unread_count=0)])
    _patch_export(monkeypatch, client, tmp_path)
    seen = []

    async def strict_resolve(raw_id, cl):
        seen.append(raw_id)
        return SimpleNamespace(id=raw_id)

    monkeypatch.setattr(messages, "resolve_entity", strict_resolve)

    summary = _summary(
        await messages.export_unread_messages(
            chat_ids=[str(chat_id)], output_path=str(tmp_path / "out.json")
        )
    )

    assert seen and all(value == chat_id and isinstance(value, int) for value in seen)
    assert summary["chats_processed"] == 1
