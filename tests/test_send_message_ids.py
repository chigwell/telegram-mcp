"""send_voice, send_gif, create_poll and send_contact name the sent message's id.

send_file and send_album already end with "MessageIDs: [...]"; without the id an agent
cannot vote in, pin, edit or delete the message it just sent.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.tl import types

from telegram_mcp import runtime
from telegram_mcp.tools import contacts, media, messages

NOW = datetime(2026, 11, 30, tzinfo=timezone.utc)
CHANNEL = 1234567890


def _updates(*updates):
    return types.Updates(updates=list(updates), users=[], chats=[], date=NOW, seq=0)


def _channel_message(msg_id):
    return types.Message(id=msg_id, peer_id=types.PeerChannel(CHANNEL), date=NOW, message="")


def _raw_client(monkeypatch, module, answer):
    async def call(request):
        return answer

    async def connected(cl=None):
        pass

    async def resolve(chat_id, cl=None):
        return "entity"

    monkeypatch.setattr(module, "get_client", lambda account=None: call)
    monkeypatch.setattr(module, "ensure_connected", connected)
    monkeypatch.setattr(module, "resolve_entity", resolve)
    monkeypatch.setattr(module, "is_chat_allowlist_enabled", lambda: False)


async def _poll():
    return await messages.create_poll(
        chat_id=-1001234567890, question="Lunch?", options=["Y", "N"]
    )


async def _contact():
    return await contacts.send_contact(
        chat_id=-1001234567890, phone_number="+10000000000", first_name="Ann"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module, send, text",
    [
        (messages, _poll, "Poll created successfully in chat -1001234567890."),
        (contacts, _contact, "Contact sent to chat -1001234567890."),
    ],
)
async def test_raw_media_sends_name_the_new_message(monkeypatch, module, send, text):
    answer = _updates(
        types.UpdateMessageID(id=77, random_id=1),
        types.UpdateNewChannelMessage(message=_channel_message(77), pts=1, pts_count=1),
    )
    _raw_client(monkeypatch, module, answer)

    assert await send() == f"{text}\nMessageIDs: [77]"


@pytest.mark.asyncio
async def test_poll_id_comes_from_the_message_when_no_id_update(monkeypatch):
    answer = _updates(
        types.UpdateNewChannelMessage(message=_channel_message(78), pts=1, pts_count=1)
    )
    _raw_client(monkeypatch, messages, answer)

    assert (await _poll()).endswith("\nMessageIDs: [78]")


@pytest.mark.asyncio
async def test_unknown_id_is_null_like_send_file(monkeypatch):
    _raw_client(monkeypatch, contacts, _updates())

    assert await _contact() == "Contact sent to chat -1001234567890.\nMessageIDs: [null]"


@pytest.mark.asyncio
async def test_send_voice_names_the_new_message(tmp_path, monkeypatch):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    (root / "note.ogg").write_bytes(b"OggS")
    sent_kwargs = {}

    class _Client:
        async def send_file(self, entity, file, **kwargs):
            sent_kwargs.update(kwargs)
            return SimpleNamespace(id=55)

    client = _Client()

    async def resolve(chat_id, cl):
        return "entity"

    monkeypatch.setattr(runtime, "SERVER_ALLOWED_ROOTS", [root])
    monkeypatch.setattr(media, "clients", {"default": client})
    monkeypatch.setattr(media, "get_client", lambda account=None: client)
    monkeypatch.setattr(media, "resolve_entity", resolve)

    result = await media.send_voice(chat_id=101, file_path=str(root / "note.ogg"))

    assert result.startswith("Voice message sent to chat 101 from ")
    assert result.endswith("\nMessageIDs: [55]")
    assert sent_kwargs["voice_note"] is True
