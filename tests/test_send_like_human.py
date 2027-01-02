"""send_like_human reads, shows the fitting status for a human time, then sends once."""

import asyncio
import re
import struct
from types import SimpleNamespace

import pytest
from telethon.tl import functions, types

from telegram_mcp.tools import humanize

CHAT = 123456


class FakeClient:
    """Records what the other side would see, in order."""

    def __init__(self, unread=0, accept_status=True):
        self.seen = []
        self.unread = unread
        self.accept_status = accept_status

    async def __call__(self, request, **kwargs):
        if isinstance(request, functions.account.UpdateStatusRequest):
            self.seen.append("offline" if request.offline else "online")
        elif isinstance(request, functions.messages.GetPeerDialogsRequest):
            dialog = types.Dialog(
                peer=types.PeerUser(CHAT),
                top_message=900,
                read_inbox_max_id=0,
                read_outbox_max_id=0,
                unread_count=self.unread,
                unread_mentions_count=0,
                unread_reactions_count=0,
                unread_poll_votes_count=0,
                notify_settings=types.PeerNotifySettings(),
            )
            return SimpleNamespace(dialogs=[dialog])
        else:
            assert isinstance(request, functions.messages.SetTypingRequest)
            self.seen.append(type(request.action))
            return self.accept_status
        return True

    async def get_messages(self, entity, limit):
        return [
            SimpleNamespace(message="x" * 100, voice=None, video_note=None) for _ in range(limit)
        ]

    async def send_read_acknowledge(self, peer, max_id):
        self.seen.append(f"read to {max_id}")

    async def send_file(self, entity, file, **kwargs):
        self.seen.append(("send_file", kwargs))
        return SimpleNamespace(id=55)


@pytest.fixture(autouse=True)
def _no_policy_env(monkeypatch):
    for name in ("ALLOWED_CHAT_IDS", "BLOCKED_CHAT_IDS", "READ_STATUS_CHAT_IDS"):
        monkeypatch.delenv(f"TELEGRAM_{name}", raising=False)


@pytest.fixture
def install(monkeypatch):
    """Install a client; its `waits` are the seconds each step would have taken."""

    def _install(client):
        client.waits = []

        async def resolve(chat_id, cl):
            return types.InputPeerUser(CHAT, 1)

        async def wait(pace, seconds):
            seconds = min(seconds, pace.left())
            pace._end -= seconds
            client.waits.append(seconds)
            await asyncio.sleep(0)  # let the status task run

        def sender(name):
            async def send(**kwargs):
                client.seen.append((name, kwargs))
                return "sent"

            return send

        monkeypatch.setattr(humanize, "get_client", lambda account=None: client)
        monkeypatch.setattr(humanize, "resolve_entity", resolve)
        monkeypatch.setattr(humanize, "resolve_input_entity", resolve)
        monkeypatch.setattr(humanize, "get_marked_id", lambda entity: CHAT)
        monkeypatch.setattr(humanize._Pace, "wait", wait)
        monkeypatch.setattr(humanize._messages, "send_message", sender("send_message"))
        monkeypatch.setattr(humanize._stickers, "send_sticker", sender("send_sticker"))
        monkeypatch.setattr(humanize._media, "send_gif", sender("send_gif"))
        monkeypatch.setattr(humanize._media, "send_voice", sender("send_voice"))
        monkeypatch.setattr(humanize._media, "send_file", sender("send_file"))
        return client

    yield _install
    for task in humanize._offline_tasks.values():
        task.cancel()
    humanize._offline_tasks.clear()


@pytest.fixture
def client(install):
    return install(FakeClient())


def _sends(client):
    return [item for item in client.seen if isinstance(item, tuple)]


@pytest.mark.asyncio
async def test_text_is_online_read_typing_then_one_message(install):
    client = install(FakeClient(unread=3))

    result = await humanize.send_like_human(CHAT, text="on my way", reply_to=7)

    [(name, kwargs)] = _sends(client)
    assert (name, kwargs["message"], kwargs["reply_to"]) == ("send_message", "on my way", 7)
    assert client.seen == [
        "online",
        "read to 900",  # not later messages, which nobody has looked at
        types.SendMessageTypingAction,
        (name, kwargs),
        types.SendMessageCancelAction,
    ]
    assert result.startswith("sent\nShown before it: online, read 16s, typing ")


@pytest.mark.asyncio
@pytest.mark.parametrize("read_first, allowed", [(False, None), (True, "999")])
async def test_unread_messages_stay_unread(install, monkeypatch, read_first, allowed):
    client = install(FakeClient(unread=3))
    if allowed:
        monkeypatch.setenv("TELEGRAM_READ_STATUS_CHAT_IDS", allowed)

    await humanize.send_like_human(CHAT, text="hi", read_first=read_first)

    assert not [item for item in client.seen if str(item).startswith("read")]
    assert len(_sends(client)) == 1


@pytest.mark.asyncio
async def test_typing_time_follows_the_length_of_the_text(client):
    await humanize.send_like_human(CHAT, text="ok")
    short = sum(client.waits)
    client.waits.clear()
    await humanize.send_like_human(CHAT, text="A sentence of thirty letters. " * 20)

    assert short < 5
    assert sum(client.waits) > 600 * humanize.FASTEST_SECONDS_PER_LETTER * 0.9
    # Long typing has stops in it, so the status disappears and comes back.
    assert client.seen.count(types.SendMessageTypingAction) >= 4


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [5, 55, 600])
@pytest.mark.parametrize(
    "text", ["word " * 5000, "a.\n" * 3000], ids=["one sentence", "many short lines"]
)
async def test_waiting_fits_into_the_tool_timeout(install, monkeypatch, timeout, text):
    client = install(FakeClient(unread=30))
    monkeypatch.setattr(humanize, "tool_time_left", lambda: float(timeout))

    await humanize.send_like_human(CHAT, text=text)

    budget = max(0, min(humanize.WAIT_MAX_SECONDS, timeout - humanize.SEND_RESERVE_SECONDS))
    assert sum(client.waits) <= budget + 0.01
    # The last wait is the typing right before the message, not a pause cut off by the limit.
    assert timeout == 5 or client.waits[-1] > 0
    assert len(_sends(client)) == 1


@pytest.mark.asyncio
async def test_nothing_is_sent_when_the_http_client_is_gone(install, monkeypatch):
    real_wait = humanize._Pace.wait
    client = install(FakeClient())
    monkeypatch.setattr(humanize._Pace, "wait", real_wait)

    class Request:
        async def is_disconnected(self):
            return types.SendMessageTypingAction in client.seen

    ctx = SimpleNamespace(request_context=SimpleNamespace(request=Request()))
    monkeypatch.setattr(humanize.random, "uniform", lambda low, high: 0.05)

    result = await humanize.send_like_human(CHAT, text="hi there", ctx=ctx)

    assert result.startswith("Nothing was sent")
    assert _sends(client) == []
    assert client.seen[-1] is types.SendMessageCancelAction


@pytest.mark.asyncio
async def test_a_cancelled_call_sends_nothing_and_frees_the_chat(client, monkeypatch):
    typing = asyncio.Event()

    async def forever(pace, seconds):
        typing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(humanize._Pace, "wait", forever)
    task = asyncio.create_task(humanize.send_like_human(CHAT, text="hi"))
    await typing.wait()

    assert "another status is active" in await humanize.send_like_human(CHAT, text="second")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _sends(client) == []
    assert not humanize._messages._active_typing


@pytest.mark.asyncio
async def test_a_refused_status_does_not_stop_the_message(install):
    client = install(FakeClient(accept_status=False))

    await humanize.send_like_human(CHAT, text="hi")

    assert len(_sends(client)) == 1


def _square_mp4(seconds=4, width=240, height=240):
    def box(name, payload):
        return struct.pack(">I4s", 8 + len(payload), name) + payload

    mvhd = box(b"mvhd", struct.pack(">IIIII", 0, 0, 0, 1000, seconds * 1000) + bytes(80))
    matrix = struct.pack(">9i", 1 << 16, 0, 0, 0, 1 << 16, 0, 0, 0, 1 << 30)
    tkhd = box(
        b"tkhd", bytes(4) + bytes(36) + matrix + struct.pack(">II", width << 16, height << 16)
    )
    return box(b"moov", mvhd + box(b"trak", tkhd))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind, file_name, content, actions",
    [
        (
            "voice",
            "note.ogg",
            b"OggS",
            [types.SendMessageRecordAudioAction, types.SendMessageUploadAudioAction],
        ),
        (
            "round",
            "round.mp4",
            _square_mp4(),
            [types.SendMessageRecordRoundAction, types.SendMessageUploadRoundAction],
        ),
        ("photo", "cat.jpg", b"jpg", [types.SendMessageUploadPhotoAction]),
        ("video", "cat.mp4", b"mp4", [types.SendMessageUploadVideoAction]),
        ("file", "cat.pdf", b"pdf", [types.SendMessageUploadDocumentAction]),
    ],
)
async def test_files_show_the_status_that_fits(
    client, monkeypatch, tmp_path, kind, file_name, content, actions
):
    path = tmp_path / file_name
    path.write_bytes(content)

    async def readable(raw_path, ctx, tool_name):
        return path, None

    monkeypatch.setattr(humanize, "_resolve_readable_file_path", readable)

    await humanize.send_like_human(CHAT, kind=kind, file_path=str(path))

    shown = [item for item in client.seen if isinstance(item, type)]
    assert [item for item in shown if item is not types.SendMessageCancelAction] == actions
    [(_, kwargs)] = _sends(client)
    if kind == "round":
        assert kwargs["video_note"] is True
        assert (kwargs["attributes"][0].duration, kwargs["attributes"][0].round_message) == (
            4,
            True,
        )
    if kind == "file":
        assert kwargs["force_document"] is True


@pytest.mark.asyncio
async def test_a_large_file_leaves_the_call_time_to_upload(client, monkeypatch, tmp_path):
    path = tmp_path / "film.mp4"
    with open(path, "wb") as film:
        film.truncate(45_000_000)  # 30 s at the assumed speed

    async def readable(raw_path, ctx, tool_name):
        return path, None

    monkeypatch.setattr(humanize, "_resolve_readable_file_path", readable)
    monkeypatch.setattr(humanize, "tool_time_left", lambda: 55.0)

    await humanize.send_like_human(CHAT, kind="video", file_path=str(path), text="word " * 200)

    assert sum(client.waits) <= 55 - humanize.SEND_RESERVE_SECONDS - 30 + 0.01
    assert len(_sends(client)) == 1


@pytest.mark.asyncio
async def test_a_sticker_is_chosen_first(client):
    await humanize.send_like_human(CHAT, kind="sticker", sticker_pack="Cats", sticker_index=0)

    [(name, kwargs)] = _sends(client)
    assert (name, kwargs["pack"], kwargs["index"]) == ("send_sticker", "Cats", 0)
    assert client.seen[1] is types.SendMessageChooseStickerAction


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments, error",
    [
        ({"text": "  "}, "kind 'text' needs text."),
        ({"kind": "voice"}, "kind 'voice' needs file_path."),
        ({"kind": "gif"}, "gif_id"),
        ({"kind": "sticker"}, "needs sticker_id"),
        ({"text": "hi", "gif_id": 1}, "gif_id"),
        ({"kind": "voice", "file_path": "a.ogg", "text": "hi"}, "takes no text"),
        ({"text": "hi", "reply_to": 0}, "reply_to must be a positive integer"),
        ({"text": "hi", "reply_to": -5}, "reply_to must be a positive integer"),
        ({"text": "hi", "topic_id": 0}, "topic_id must be a positive integer"),
    ],
)
async def test_wrong_arguments_show_nothing(client, arguments, error):
    assert error in await humanize.send_like_human(CHAT, **arguments)
    assert client.seen == []


@pytest.mark.asyncio
async def test_show_chat_status_shows_and_clears(client):
    result = await humanize.show_chat_status(CHAT, "choosing_location", 0.5, topic_id=77)

    assert client.seen == [types.SendMessageGeoLocationAction, types.SendMessageCancelAction]
    assert re.fullmatch(r"Showed 'choosing_location' in chat \d+ for 0\.5s\.", result)


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [0, 0.4, 45.1, -3, float("nan"), float("inf")])
async def test_show_chat_status_rejects_other_lengths(client, seconds):
    result = await humanize.show_chat_status(CHAT, "typing", seconds)

    assert result == "seconds must be between 0.5 and 45."
    assert client.seen == []


@pytest.mark.asyncio
async def test_show_chat_status_reports_a_refused_status(install):
    install(FakeClient(accept_status=False))

    assert "Showed" not in await humanize.show_chat_status(CHAT, "typing", 5)


@pytest.mark.asyncio
async def test_show_chat_status_rejects_an_invalid_topic(client):
    result = await humanize.show_chat_status(CHAT, "typing", 1, topic_id=0)

    assert result == "Error: topic_id must be a positive integer."
    assert client.seen == []
