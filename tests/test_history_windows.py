import asyncio
import inspect
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from telegram_mcp.tools import chats, messages

_get_dialogs_snapshot = inspect.unwrap(chats.get_dialogs_snapshot)
_get_messages = inspect.unwrap(messages.get_messages)


def _entity(entity_id=123):
    return SimpleNamespace(id=entity_id, first_name=f"Chat {entity_id}", bot=False)


def _dialog(entity_id, message_id, *, pinned=False, archived=False):
    entity = _entity(entity_id)
    message = SimpleNamespace(
        id=message_id,
        date=datetime(2026, 9, 11, 8, message_id % 60, tzinfo=timezone.utc),
    )
    return SimpleNamespace(
        entity=entity,
        message=message,
        pinned=pinned,
        archived=archived,
        folder_id=1 if archived else 0,
        dialog=SimpleNamespace(pinned=pinned, folder_id=1 if archived else 0),
    )


@pytest.mark.asyncio
async def test_dialog_snapshot_fetches_once_and_keeps_pages_stable(monkeypatch):
    source = [_dialog(1, 11, pinned=True), _dialog(2, 22, archived=True), _dialog(3, 33)]

    class Client:
        calls = 0
        entered_at = None

        def iter_dialogs(self, *, limit):
            assert limit is None
            return SimpleNamespace(collect=self.collect)

        async def collect(self):
            self.calls += 1
            self.entered_at = datetime.now(timezone.utc)
            await asyncio.sleep(0)
            return list(source)

    client = Client()

    async def connected(cl):
        assert cl is client

    monkeypatch.setattr(chats, "get_client", lambda account=None: client)
    monkeypatch.setattr(chats, "ensure_connected", connected)
    chats._dialog_snapshots.clear()

    first = json.loads(await _get_dialogs_snapshot(page=1, page_size=2, account="Work"))
    source.insert(0, _dialog(99, 99))
    second = json.loads(
        await _get_dialogs_snapshot(
            snapshot_id=first["snapshot_id"], page=2, page_size=2, account="work"
        )
    )
    mismatch = json.loads(
        await _get_dialogs_snapshot(
            snapshot_id=first["snapshot_id"], page=1, page_size=2, account="other"
        )
    )

    monkeypatch.setattr(chats, "get_blocked_chat_ids", lambda: {2})
    denied = json.loads(
        await _get_dialogs_snapshot(snapshot_id=first["snapshot_id"], account="work")
    )
    assert denied == {"error": "snapshot_access_changed"}
    assert client.calls == 1
    assert first["account_key"] == "work"
    assert datetime.fromisoformat(first["collected_at"]) <= client.entered_at
    assert datetime.fromisoformat(first["completed_at"]) >= client.entered_at
    assert first["complete"] is True
    assert first["total"] == 3
    assert [item["id"] for item in first["dialogs"]] == [1, 2]
    assert first["dialogs"][0]["pinned"] is True
    assert first["dialogs"][1]["archived"] is True
    assert [item["id"] for item in second["dialogs"]] == [3]
    assert second["has_more"] is False
    assert mismatch["error"] == "snapshot_account_mismatch"


def _history_message(message_id, *, text=None, attachment=False):
    file = SimpleNamespace(name="evidence.pdf", size=4) if attachment else None
    return SimpleNamespace(
        id=message_id,
        date=datetime(2026, 9, 11, 9, 0, tzinfo=timezone.utc),
        message=text if text is not None else f"message {message_id}",
        sender=None,
        sender_id=900 + message_id,
        media=object() if attachment else None,
        document=object() if attachment else None,
        file=file,
    )


@pytest.mark.asyncio
async def test_cursor_history_filters_topics_and_advances_past_hidden_rows(monkeypatch):
    newest = _history_message(5)
    allowed = _history_message(4)
    allowed.reply_to = SimpleNamespace(forum_topic=True, reply_to_top_id=42)
    client = SimpleNamespace(get_messages=AsyncMock(return_value=[newest, allowed]))
    chat = _entity()
    chat.forum = True
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", AsyncMock(return_value=chat))
    monkeypatch.setattr(messages, "get_allowed_topics", lambda *_: frozenset({42, 43}))

    result = json.loads(await _get_messages(123, after_id=0, page_size=1))

    assert result["messages"] == []
    assert result["next_before_id"] == 5
    assert result["top_message_id"] == 5
    assert result["exhausted"] is False


@pytest.mark.asyncio
async def test_message_id_window_is_strict_stable_and_keeps_full_text(monkeypatch):
    long_text = "Ж" * 6000
    history = [
        _history_message(5, text=long_text, attachment=True),
        _history_message(4, text="", attachment=True),
        _history_message(3),
        _history_message(2),
        _history_message(1),
    ]

    class Client:
        async def get_messages(self, entity, **kwargs):
            result = sorted(history, key=lambda item: item.id, reverse=True)
            if "max_id" in kwargs:
                result = [item for item in result if item.id < kwargs["max_id"]]
            if "min_id" in kwargs:
                result = [item for item in result if item.id > kwargs["min_id"]]
            return result[: kwargs["limit"]]

    client = Client()

    async def resolve(chat_id, cl):
        assert chat_id == 77
        assert cl is client
        return _entity(77)

    async def no_transcripts(*args, **kwargs):
        raise AssertionError("cursor history must not download or transcribe media")

    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", resolve)
    monkeypatch.setattr(messages.transcription, "prefetch_transcripts", no_transcripts)

    first = json.loads(await _get_messages(chat_id=77, page_size=2, after_id=0, top_message_id=5))
    history.insert(0, _history_message(6, text="arrived later"))
    second = json.loads(
        await _get_messages(
            chat_id=77,
            page_size=2,
            before_id=first["next_before_id"],
            after_id=0,
            top_message_id=first["top_message_id"],
        )
    )

    assert [item["id"] for item in first["messages"]] == [5, 4]
    assert first["messages"][0]["text"] == long_text
    assert first["messages"][0]["media"] == "document: evidence.pdf"
    assert "text" not in first["messages"][1]
    assert first["next_before_id"] == 4
    assert first["exhausted"] is False
    assert [item["id"] for item in second["messages"]] == [3, 2]
    assert 6 not in [item["id"] for item in second["messages"]]
    assert second["next_before_id"] == 2
    assert second["exhausted"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("block_second_page", [False, True])
async def test_snapshot_sweep_and_page_budgets(monkeypatch, block_second_page):
    from telegram_mcp import runtime
    from telethon import TelegramClient
    from telethon.sessions import MemorySession
    from telethon.tl import functions, types

    client = TelegramClient(MemorySession(), 12345, "dummy_hash")

    async def page(request, **kwargs):
        assert isinstance(request, functions.messages.GetDialogsRequest)
        if request.exclude_pinned:
            return types.messages.Dialogs([], [], [], [])
        users = [types.User(id=i, first_name="User", access_hash=i) for i in range(1, 101)]
        dialogs = [
            types.Dialog(
                peer=types.PeerUser(u.id),
                top_message=1,
                read_inbox_max_id=0,
                read_outbox_max_id=0,
                unread_count=0,
                unread_mentions_count=0,
                unread_reactions_count=0,
                unread_poll_votes_count=0,
                notify_settings=types.PeerNotifySettings(),
            )
            for u in users
        ]
        return types.messages.DialogsSlice(101, dialogs, [], [], users)

    client._sender.send = AsyncMock(side_effect=page)
    monkeypatch.setattr(chats, "ensure_connected", AsyncMock())
    monkeypatch.setattr(chats, "get_client", lambda account: client)
    monkeypatch.setenv("TELEGRAM_FLOODGATE", "1")
    calls = []

    def reserve(account, category):
        calls.append((account, category))
        if block_second_page and len(calls) == 3:
            return 4
        return runtime.try_floodgate_budget_admission(account, category)

    monkeypatch.setattr(chats, "try_floodgate_budget_admission", reserve)
    chats._dialog_snapshots.clear()
    first = json.loads(await _get_dialogs_snapshot(account="Work", page_size=10))
    if block_second_page:
        assert first == {"error": "rate_limited", "retry_after_seconds": 4}
        assert not chats._dialog_snapshots
    else:
        assert first["total"] == 100
        cached = json.loads(
            await _get_dialogs_snapshot(
                account="Work", page_size=10, page=2, snapshot_id=first["snapshot_id"]
            )
        )
        assert cached["page"] == 2
    repeat = json.loads(await _get_dialogs_snapshot(account="Work"))
    assert repeat["error"] == "rate_limited"
    assert client._sender.send.await_count == (1 if block_second_page else 2)
    assert calls == [
        ("work", key) for key in ("dialogs", "dialogs_page", "dialogs_page", "dialogs")
    ]
