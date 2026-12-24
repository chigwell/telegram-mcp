"""Both join tools find the hash in every form of an invite link."""

import pytest
from telethon import errors, functions, types

from telegram_mcp.tools import groups

HASH = "AbC-dEf_123"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [groups.join_chat_by_link, groups.import_chat_invite])
@pytest.mark.parametrize(
    "link",
    [
        f"https://t.me/+{HASH}",
        f"https://t.me/joinchat/{HASH}",
        f"t.me/+{HASH}",
        f"https://t.me/+{HASH}/",
        f"https://t.me/+{HASH}?utm_source=mail",
        f"tg://join?invite={HASH}",
        f"  https://t.me/+{HASH}\n",
        f"+{HASH}",
        HASH,
    ],
)
async def test_hash_sent_to_telegram(monkeypatch, tool, link):
    requests = []

    class FakeClient:
        async def __call__(self, request):
            requests.append(request)
            if isinstance(request, functions.messages.CheckChatInviteRequest):
                return types.ChatInvite(title="Team", photo=None, participants_count=2, color=1)
            raise errors.InviteRequestSentError(None)

    async def connected(cl):
        return None

    monkeypatch.setattr(groups, "get_client", lambda account=None: FakeClient())
    monkeypatch.setattr(groups, "ensure_connected", connected)

    assert (await tool(link)).startswith("Join request sent.")
    assert [request.hash for request in requests] == [HASH, HASH]
