"""get_messages(message_ids=...) splits the request at Telegram's 100-ID cap.

messages.getMessages accepts at most 100 IDs per request; the delete path already
walks the same batches (DELETE_MESSAGES_CHUNK). A read of a longer list went out as
one request, Telegram rejected it, and the whole tool answered with a generic error.
"""

from types import SimpleNamespace

import pytest

from telegram_mcp import runtime
from telegram_mcp.tools import messages


class _BatchClient:
    def __init__(self):
        self.calls = []

    async def get_messages(self, entity, **kwargs):
        ids = list(kwargs["ids"])
        self.calls.append(ids)
        if len(ids) > 100:
            raise RuntimeError("Telegram rejects more than 100 IDs in one getMessages request")
        return [SimpleNamespace(id=i) for i in ids]


@pytest.fixture
def batch_client(monkeypatch):
    client = _BatchClient()
    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)

    async def _resolve_entity(chat_id, cl):
        return SimpleNamespace(forum=False)

    async def _noop(*args, **kwargs):
        return None

    async def _no_topics(*args, **kwargs):
        return {}

    monkeypatch.setattr(messages, "resolve_entity", _resolve_entity)
    monkeypatch.setattr(messages, "get_marked_id", lambda entity: -100)
    monkeypatch.setattr(messages.transcription, "prefetch_transcripts", _noop)
    monkeypatch.setattr(messages, "topics_for_messages", _no_topics)
    monkeypatch.setattr(messages, "format_message_line", lambda m, cid, forum: f"ID: {m.id}")
    return client


@pytest.mark.asyncio
async def test_get_messages_splits_a_long_id_list_into_telegram_batches(batch_client):
    ids = list(range(1, 151))

    result = await messages.get_messages(-100, message_ids=ids)

    assert [len(call) for call in batch_client.calls] == [100, 50]
    assert [i for call in batch_client.calls for i in call] == ids
    assert result.splitlines() == [f"ID: {i}" for i in ids]
