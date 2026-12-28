"""Participant listings retain their shared output format."""

import json
from types import SimpleNamespace

import pytest

from telegram_mcp.tools import groups


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool", [groups.get_participants, groups.get_admins, groups.get_banned_users]
)
async def test_participant_records_are_sanitized_and_omit_missing_usernames(monkeypatch, tool):
    people = [
        SimpleNamespace(id=1, first_name="Ann\nSmith", last_name="", username="ann\u200bsmith"),
        SimpleNamespace(id=2, first_name="Bob", last_name="", username=None),
    ]

    class Client:
        def iter_participants(self, chat_id, *, limit):
            async def items():
                for person in people:
                    yield person

            return items()

        async def get_participants(self, entity, *, filter):
            return people

    client = Client()

    async def connected(cl):
        pass

    async def resolve(chat_id, cl):
        return SimpleNamespace(id=123)

    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.setattr(groups, "get_client", lambda account=None: client)
    monkeypatch.setattr(groups, "ensure_connected", connected)
    monkeypatch.setattr(groups, "resolve_entity", resolve)
    monkeypatch.setattr(groups, "resolve_input_entity", resolve)

    result = await tool(chat_id=-123)
    records = json.loads(result.split("\n\n")[0])["results"]
    assert records == [
        {"id": 1, "name": "Ann Smith", "username": "annsmith"},
        {"id": 2, "name": "Bob"},
    ]
