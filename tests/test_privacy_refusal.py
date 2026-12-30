"""A chat or topic outside the access policies is refused with the policy's reason.

Every tool that refuses this way answers with the same reason text (not a generic
error). This pins the shared refusal format used by the read and write paths and
by tools in different modules.
"""

import pytest

from telegram_mcp.tools import chats, events, humanize, messages

REASON = "Access to chat '42' is restricted by privacy policy (TELEGRAM_ALLOWED_CHAT_IDS)."


def _deny_via_policy(monkeypatch, module):
    async def resolve(chat_id, client):
        return "entity"

    monkeypatch.setattr(module, "get_client", lambda account=None: object())
    monkeypatch.setattr(module, "resolve_entity", resolve)
    monkeypatch.setattr(module, "is_chat_allowlist_enabled", lambda: True)
    monkeypatch.setattr(module, "is_chat_allowed", lambda chat_id, entity=None: False)
    monkeypatch.setattr(module, "check_chat_access", lambda chat_id, entity=None: REASON)


@pytest.fixture(autouse=True)
def _no_policy_env(monkeypatch):
    """Keep the validate_id decorator from refusing first with its own reason."""
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.delenv("TELEGRAM_BLOCKED_CHAT_IDS", raising=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module,tool,kwargs",
    [
        (messages, "get_messages", {}),
        (messages, "send_typing", {"seconds": 0.5}),
        (humanize, "show_chat_status", {"seconds": 0.5}),
        (humanize, "send_like_human", {"text": "hi"}),
        (chats, "get_chat", {}),
        (events, "get_messages_after", {}),
    ],
)
async def test_refusal_shows_the_policy_reason(monkeypatch, module, tool, kwargs):
    _deny_via_policy(monkeypatch, module)

    result = await getattr(module, tool)(chat_id=42, **kwargs)

    assert result == REASON


def test_topic_refusal_shows_the_topic_reason():
    reason = messages.topic_outside_message(42, frozenset({7}), "Message 5")

    assert messages.topic_refusal("get_messages", 42, frozenset({7}), "Message 5") == reason
