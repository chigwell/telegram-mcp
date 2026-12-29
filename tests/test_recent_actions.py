"""get_recent_actions returns the raw admin log, which holds IDs past 2^53."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from telethon.tl import types

from telegram_mcp.tools import groups

DATE = datetime(2026, 9, 16, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_recent_actions_keep_large_ids_for_javascript_clients(
    monkeypatch, javascript_client
):
    photo = types.Photo(
        id=5390871221226233431,
        access_hash=-7123456789012345677,
        file_reference=b"",
        date=DATE,
        sizes=[],
        dc_id=2,
    )
    message = types.Message(
        id=17,
        peer_id=types.PeerChannel(3),
        date=DATE,
        message="bye",
        media=types.MessageMediaPhoto(photo=photo),
        grouped_id=13987654321098765,
    )
    event = types.ChannelAdminLogEvent(
        id=41,
        date=DATE,
        user_id=7,
        action=types.ChannelAdminLogEventActionDeleteMessage(message=message),
    )
    log = types.channels.AdminLogResults(events=[event], chats=[], users=[])
    monkeypatch.setattr(groups, "get_client", lambda account=None: AsyncMock(return_value=log))
    monkeypatch.setattr(groups, "ensure_connected", AsyncMock())

    (entry,) = await javascript_client("get_recent_actions", chat_id=-1000000000003)

    deleted = entry["action"]["message"]
    assert deleted["media"]["photo"]["id"] == "5390871221226233431"
    assert deleted["media"]["photo"]["access_hash"] == "-7123456789012345677"
    assert deleted["grouped_id"] == "13987654321098765"
    # Small numbers stay numbers.
    assert (entry["id"], entry["user_id"], deleted["id"]) == (41, 7, 17)
