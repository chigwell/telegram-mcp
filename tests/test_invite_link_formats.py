"""Both join tools find the hash in every form of an invite link, and refuse other links."""

import pytest
from telethon import errors, functions, types

from telegram_mcp.tools import groups

HASH = "AbC-dEf_123"
OTHER = "Zyx-wVu_987"

TOOLS = pytest.mark.parametrize("tool", [groups.join_chat_by_link, groups.import_chat_invite])


@pytest.fixture
def requests(monkeypatch):
    sent = []

    class FakeClient:
        async def __call__(self, request):
            sent.append(request)
            if isinstance(request, functions.messages.CheckChatInviteRequest):
                return types.ChatInvite(title="Team", photo=None, participants_count=2, color=1)
            raise errors.InviteRequestSentError(None)

    async def connected(cl):
        return None

    monkeypatch.setattr(groups, "get_client", lambda account=None: FakeClient())
    monkeypatch.setattr(groups, "ensure_connected", connected)
    return sent


@pytest.mark.asyncio
@TOOLS
@pytest.mark.parametrize(
    "link",
    [
        f"https://t.me/+{HASH}",
        f"https://t.me/joinchat/{HASH}",
        f"https://telegram.me/joinchat/{HASH}",
        f"t.me/+{HASH}",
        f"https://t.me/+{HASH}/",
        f"https://t.me/+{HASH}?utm_source=mail",
        f"tg://join?invite={HASH}",
        f"tg:join?invite={HASH}",
        f"  https://t.me/+{HASH}\n",
        f"+{HASH}",
        HASH,
    ],
)
async def test_hash_sent_to_telegram(requests, tool, link):
    assert (await tool(link)).startswith("Join request sent.")
    assert [request.hash for request in requests] == [HASH, HASH]


@pytest.mark.asyncio
@TOOLS
@pytest.mark.parametrize(
    "link",
    [
        f"https://t.me/+{HASH}?invite={OTHER}",
        f"https://t.me/joinchat/{HASH}?invite={OTHER}",
        f"https://t.me/+{HASH}#/+{OTHER}",
        f"tg://join?invite={HASH}&next=/+{OTHER}",
        f"tg://join?source=/+{OTHER}&invite={HASH}",
        f"tg://join?invited_by={OTHER}&invite={HASH}&",
    ],
)
async def test_only_the_place_of_the_link_form_counts(requests, tool, link):
    await tool(link)

    assert [request.hash for request in requests] == [HASH, HASH]


@pytest.mark.asyncio
@TOOLS
@pytest.mark.parametrize(
    "link",
    [
        "",
        "https://t.me/",
        "https://t.me/+",
        "https://t.me/public_name",
        f"https://t.me/public_name?invite={HASH}",
        f"https://t.me/addlist/{HASH}",
        f"https://t.me/joinchat?invite={HASH}",
        f"https://example.com/+{HASH}",
        f"https://example.com/?next=t.me/+{HASH}",
        f"tg://resolve?domain=public_name&invite={HASH}",
        f"tg://join/{HASH}",
    ],
)
async def test_other_links_are_not_sent(requests, tool, link):
    assert (await tool(link)).startswith("Error: This is not a valid invite link.")
    assert requests == []


@pytest.mark.asyncio
@TOOLS
@pytest.mark.parametrize(
    "query",
    [
        f"invite={HASH}&invite={OTHER}",
        f"invite={HASH}&source=mail&INVITE={OTHER}",
        f"invite={HASH}&invite=",
        f"invite&invite={HASH}",
        f"invite={HASH}&invite={HASH}",
    ],
)
async def test_link_with_a_second_invite_parameter_is_not_sent(requests, tool, query):
    result = await tool(f"tg://join?{query}")

    assert result.startswith("Error: This is not a valid invite link.")
    assert requests == []
