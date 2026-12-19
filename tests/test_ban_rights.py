"""MCP contract for setting and clearing a supergroup member's ban."""

from unittest.mock import AsyncMock, call

import pytest
from telethon.errors import ChatAdminRequiredError, UserNotMutualContactError
from telethon.tl import functions, types

from telegram_mcp.tools import groups


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "restricted", "success", "mutual_contact_error"),
    [
        (
            "ban_user",
            True,
            "User 41 banned from chat Supergroup (ID: 777).",
            "Error: Cannot ban users who are not mutual contacts.",
        ),
        (
            "unban_user",
            False,
            "User 41 unbanned from chat Supergroup (ID: 777).",
            "Error: Cannot modify status of users who are not mutual contacts.",
        ),
    ],
)
@pytest.mark.parametrize("error", [None, UserNotMutualContactError, ChatAdminRequiredError])
async def test_edit_ban_request(
    monkeypatch, tool, restricted, success, mutual_contact_error, error
):
    chat = types.Channel(id=777, title="Supergroup", photo=None, date=None, megagroup=True)
    user = types.User(id=41)
    client = AsyncMock(side_effect=error(request=None) if error else None)
    resolve = AsyncMock(side_effect=[chat, user])
    monkeypatch.setattr(groups, "get_client", lambda account: client)
    monkeypatch.setattr(groups, "resolve_entity", resolve)

    content, structured = await groups.mcp.call_tool(
        tool, {"chat_id": "777", "user_id": "41", "account": "default"}
    )

    assert resolve.await_args_list == [call(777, client), call(41, client)]
    client.assert_awaited_once()
    request = client.await_args.args[0]
    assert isinstance(request, functions.channels.EditBannedRequest)
    assert request.channel is chat and request.participant is user
    flags = request.banned_rights.to_dict()
    assert request.banned_rights.until_date is None
    assert {name for name, value in flags.items() if isinstance(value, bool)} == {
        "view_messages",
        "send_messages",
        "send_media",
        "send_stickers",
        "send_gifs",
        "send_games",
        "send_inline",
        "embed_links",
        "send_polls",
        "change_info",
        "invite_users",
        "pin_messages",
    }
    assert all(value is restricted for value in flags.values() if isinstance(value, bool))

    result = structured["result"]
    assert content[0].text == result
    if error is UserNotMutualContactError:
        assert result == (
            f"{mutual_contact_error} "
            "Please ensure the user is in your contacts and has added you back."
        )
    elif error is ChatAdminRequiredError:
        assert "Telegram returned CHAT_ADMIN_REQUIRED (ChatAdminRequiredError)." in result
    else:
        assert result == success
