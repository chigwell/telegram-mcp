"""Sending the way a person does: open the chat, read, compose with the matching status, send."""

import math
import mimetypes
import random
import re
import time
from contextlib import asynccontextmanager
from typing import Literal

from telegram_mcp import video as video_tools
from telegram_mcp.runtime import *
from telegram_mcp.tools import media as _media
from telegram_mcp.tools import messages as _messages
from telegram_mcp.tools import stickers as _stickers

# All waiting of one call fits into the tool timeout, with this much left for the send itself:
# a call that times out leaves the caller unsure whether the message went out.
SEND_RESERVE_SECONDS = 15.0
WAIT_MAX_SECONDS = 540.0
READ_MAX_SECONDS = 45.0
STATUS_MAX_SECONDS = 45.0

STATUS_REFRESH_SECONDS = 4.0  # Telegram drops a status after about 6 s
SECONDS_PER_LETTER = 0.22  # median of a phone typist
FASTEST_SECONDS_PER_LETTER = 0.16
SLOWEST_SECONDS_PER_LETTER = 0.32
STRETCH_SECONDS = 20.0  # typing without a longer stop
READ_LETTERS_PER_SECOND = 20.0
UPLOAD_BYTES_PER_SECOND = 1_500_000

Status = Literal[
    "typing",
    "recording_voice",
    "sending_voice",
    "recording_video",
    "sending_video",
    "recording_round",
    "sending_round",
    "sending_photo",
    "sending_file",
    "choosing_sticker",
    "choosing_contact",
    "choosing_location",
    "playing_game",
]
Kind = Literal["text", "voice", "round", "photo", "video", "file", "sticker", "gif"]

_ACTIONS = {
    "typing": types.SendMessageTypingAction,
    "recording_voice": types.SendMessageRecordAudioAction,
    "sending_voice": types.SendMessageUploadAudioAction,
    "recording_video": types.SendMessageRecordVideoAction,
    "sending_video": types.SendMessageUploadVideoAction,
    "recording_round": types.SendMessageRecordRoundAction,
    "sending_round": types.SendMessageUploadRoundAction,
    "sending_photo": types.SendMessageUploadPhotoAction,
    "sending_file": types.SendMessageUploadDocumentAction,
    "choosing_sticker": types.SendMessageChooseStickerAction,
    "choosing_contact": types.SendMessageChooseContactAction,
    "choosing_location": types.SendMessageGeoLocationAction,
    "playing_game": types.SendMessageGamePlayAction,
}
_BUSY = "Error: another status is active in this chat. Send one message at a time."
_offline_tasks = {}


class _CallerLeft(Exception):
    """The client gave up on the call, so it must not send: the client may call again."""


class _Pace:
    """The waiting one call can afford."""

    def __init__(self, ctx):
        left = tool_time_left()
        budget = WAIT_MAX_SECONDS
        if left is not None:
            budget = max(0.0, min(budget, left - SEND_RESERVE_SECONDS))
        self._end = time.monotonic() + budget
        self._request = getattr(ctx.request_context, "request", None) if ctx else None

    def keep(self, seconds: float) -> None:
        """Leave this much more of the call for the send itself."""
        self._end -= seconds

    def left(self) -> float:
        return max(0.0, self._end - time.monotonic())

    async def wait(self, seconds: float) -> None:
        """Sleep, but stop as soon as the HTTP client that made this call is gone.

        A stdio client cancels the call itself; over stateless HTTP nothing else tells.
        """
        end = time.monotonic() + min(seconds, self.left())
        while True:
            if self._request is not None and await self._request.is_disconnected():
                raise _CallerLeft
            left = end - time.monotonic()
            if left <= 0:
                return
            await asyncio.sleep(min(2.0, left))


@asynccontextmanager
async def _status(cl, peer, topic_id, name, expected=10.0):
    """Show one status until the block ends. Yields the task that repeats it."""
    started = time.monotonic()

    async def repeat():
        while True:
            if name.startswith("sending_"):
                done = (time.monotonic() - started) / max(expected, 0.1)
                action = _ACTIONS[name](progress=min(95, int(100 * done)))
            else:
                action = _ACTIONS[name]()
            request = functions.messages.SetTypingRequest(
                peer=peer, action=action, top_msg_id=topic_id
            )
            if not await cl(request, flood_sleep_threshold=0):
                raise RuntimeError("Telegram did not accept the status")
            await asyncio.sleep(STATUS_REFRESH_SECONDS)

    task = asyncio.create_task(repeat())
    try:
        yield task
    finally:
        task.cancel()
        outcome = (await asyncio.gather(task, return_exceptions=True))[0]
        if isinstance(outcome, Exception):
            # A status is decoration: the message still goes out without it.
            logger.warning("Could not show a chat status")
        cancel = functions.messages.SetTypingRequest(
            peer=peer, action=types.SendMessageCancelAction(), top_msg_id=topic_id
        )
        try:
            await asyncio.wait_for(cl(cancel, flood_sleep_threshold=0), timeout=3)
        except Exception:
            logger.warning("Could not clear a chat status; Telegram drops it by itself")


@asynccontextmanager
async def _online(cl):
    """Be online for the block and a little after it, like a person who then leaves the app.

    Leaving matters: Telegram holds back phone notifications while another session is online.
    """
    if leaving := _offline_tasks.pop(id(cl), None):
        leaving.cancel()

    async def show(offline):
        try:
            await cl(functions.account.UpdateStatusRequest(offline=offline))
        except Exception:
            logger.warning("Could not change the online status")

    async def leave():
        await asyncio.sleep(random.uniform(15, 40))
        await show(True)

    await show(False)
    try:
        yield
    finally:
        # It outlives the call, so it must not keep the call's policy and timeout state.
        _offline_tasks[id(cl)] = asyncio.create_task(leave(), context=contextvars.Context())


async def _read_chat(cl, entity, peer) -> float:
    """Mark the unread messages read and return how long a person needs for them."""
    chat_id = get_marked_id(entity)
    if getattr(entity, "forum", False) or getattr(entity, "monoforum", False):
        return 0.0
    if read_status_policy_error(chat_id):
        return 0.0
    try:
        dialog = await _messages._get_read_dialog(cl, peer, chat_id)
        if not dialog.unread_count:
            return 0.0
        seconds = 1.0
        for message in await cl.get_messages(entity, limit=min(dialog.unread_count, 30)):
            seconds += len(message.message or "") / READ_LETTERS_PER_SECOND
            if message.voice or message.video_note:
                seconds += message.file.duration or 0
        # Up to the message that was the last one when the chat was opened.
        await cl.send_read_acknowledge(peer, max_id=dialog.top_message)
        return seconds
    except Exception:
        logger.warning("Could not read the chat before sending")
        return 0.0


def _typing_stretches(text: str, limit: float) -> List[float]:
    """Seconds of typing, cut at the sentence ends where a person stops to think.

    Every message has its own speed and every sentence differs a little from it. Typing takes
    at most 80% of the limit; the stops between the stretches (up to 5 s each, after more than
    20 s of typing) fit into the rest.
    """
    speed = random.lognormvariate(math.log(SECONDS_PER_LETTER), 0.2)
    speed = min(SLOWEST_SECONDS_PER_LETTER, max(FASTEST_SECONDS_PER_LETTER, speed))
    sentences = [
        len(sentence) * speed * random.uniform(0.9, 1.2) + random.uniform(0.3, 1.2)
        for sentence in re.findall(r"[^.!?\n]+[.!?\n]*|[.!?\n]+", text)
    ]
    shrink = min(1.0, 0.8 * limit / sum(sentences))
    stretches = [0.0]
    for seconds in sentences:
        if stretches[-1] > STRETCH_SECONDS:
            stretches.append(0.0)
        stretches[-1] += seconds * shrink
    return stretches


async def _peer(chat_id, cl, tool_name):
    """(entity, input peer, refusal) of a chat the server may write to."""
    entity = await resolve_entity(chat_id, cl)
    if is_chat_allowlist_enabled() and not is_chat_allowed(chat_id, entity):
        refusal = privacy_refusal(tool_name, chat_id, check_chat_access(chat_id, entity))
        return entity, None, refusal
    return entity, await resolve_input_entity(chat_id, cl), None


@asynccontextmanager
async def _only_one(cl, peer, topic_id):
    """One status at a time in a chat, shared with send_typing. Yields False when it is busy."""
    key = (id(cl), str(peer), topic_id)
    if key in _messages._active_typing:
        yield False
        return
    _messages._active_typing.add(key)
    try:
        yield True
    finally:
        _messages._active_typing.discard(key)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Show Chat Status", openWorldHint=True, destructiveHint=False, idempotentHint=True
    )
)
@with_account(readonly=False)
@validate_id("chat_id")
@flood_category("send")
async def show_chat_status(
    chat_id: Union[int, str],
    status: Status = "typing",
    seconds: float = 5.0,
    topic_id: Optional[int] = None,
    account: Optional[str] = None,
) -> str:
    """
    Show any Telegram status in a chat ("recording a voice message", "choosing a sticker", ...)
    for a number of seconds, then clear it. Sends no message.
    To send something, use send_like_human: it picks the status and its length itself.

    Args:
        chat_id: The ID or username of the chat.
        status: What the other side sees.
        seconds: How long to show it, 0.5 to 45 (default 5). The call lasts that long.
        topic_id: Forum topic ID, so the status shows inside that topic only.
    """
    try:
        if not 0.5 <= seconds <= STATUS_MAX_SECONDS:
            return f"seconds must be between 0.5 and {STATUS_MAX_SECONDS:g}."
        if topic_id is not None and topic_id <= 0:
            return "Error: topic_id must be a positive integer."
        cl = get_client(account)
        _, peer, refusal = await _peer(chat_id, cl, "show_chat_status")
        if refusal:
            return refusal
        async with _only_one(cl, peer, topic_id) as free:
            if not free:
                return _BUSY
            async with _status(cl, peer, topic_id, status, expected=seconds) as task:
                await asyncio.wait({task}, timeout=seconds)
                if task.done():
                    task.result()  # only a failed request ends the loop: report it
        return f"Showed '{status}' in chat {chat_id} for {seconds:g}s."
    except Exception as e:
        return log_and_format_error("show_chat_status", e, chat_id=chat_id, status=status)


def _argument_error(kind, text, file_path, gif_id, sticker, reply_to, topic_id) -> Optional[str]:
    for name, value in (("reply_to", reply_to), ("topic_id", topic_id)):
        if value is not None and value <= 0:
            return f"Error: {name} must be a positive integer. Nothing was sent."
    needs_file = kind in ("voice", "round", "photo", "video", "file")
    if needs_file != bool(file_path) and not (kind == "sticker" and file_path):
        return f"kind '{kind}' {'needs' if needs_file else 'takes no'} file_path."
    if kind == "text" and not (text and text.strip()):
        return "kind 'text' needs text."
    if kind in ("voice", "round", "sticker", "gif") and text:
        return f"kind '{kind}' takes no text. Send the text with its own call."
    if (kind == "gif") != (gif_id is not None):
        return "gif_id (from get_gif_search) goes with kind 'gif', and only with it."
    if kind != "sticker" and sticker:
        return "The sticker arguments go with kind 'sticker'."
    if kind == "sticker" and not (sticker or file_path):
        return "kind 'sticker' needs sticker_id, sticker_pack with sticker_index, or file_path."
    return None


def _round_video(path):
    """The attributes of a file Telegram shows as a round video, else None."""
    video = _media._mp4_video_attributes(str(path))
    if video is None or video.w != video.h or not 0 < video.duration <= 60:
        return None
    video.round_message = True
    return video


async def _voice_seconds(path) -> float:
    try:
        return (await video_tools.probe(str(path), timeout=10.0)).duration or 5.0
    except (
        video_tools.VideoToolUnavailable,
        video_tools.OutputTooLarge,
        asyncio.TimeoutError,
        ValueError,
    ):
        return 5.0


async def _file_facts(kind, path):
    """(recording seconds, error) of a file, checked before anything is shown."""
    mime = mimetypes.guess_type(str(path))[0] or ""
    if kind in ("photo", "video") and not mime.startswith(
        {"photo": "image/", "video": "video/"}[kind]
    ):
        return 0.0, f"kind '{kind}' does not fit {path.name}. Use kind 'file'."
    if kind == "voice":
        if path.suffix.lower() not in (".ogg", ".opus"):
            return 0.0, "Voice file must be .ogg or .opus format."
        return await _voice_seconds(path), None
    if kind == "round":
        video = _round_video(path)
        if video is None:
            return 0.0, "A round video must be a square MP4 of at most 60 seconds."
        return float(video.duration), None
    return 0.0, None


async def _send_round(cl, entity, chat_id, file_path, reply_to, silent, ctx):
    # Checked again: the file may have changed while the status was shown.
    path, error = await _resolve_readable_file_path(
        raw_path=file_path, ctx=ctx, tool_name="send_like_human"
    )
    if error:
        return error
    video = _round_video(path)
    if video is None:
        return "Nothing was sent: the file is no longer a round video."
    sent = await cl.send_file(
        entity, str(path), video_note=True, attributes=[video], reply_to=reply_to, silent=silent
    )
    return _media._append_message_ids(f"Round video sent to chat {chat_id}.", sent)


@mcp.tool(
    annotations=ToolAnnotations(title="Send Like Human", openWorldHint=True, destructiveHint=True)
)
@with_account(readonly=False)
@validate_id("chat_id")
async def send_like_human(
    chat_id: Union[int, str],
    kind: Kind = "text",
    text: Optional[str] = None,
    file_path: Optional[str] = None,
    reply_to: Optional[int] = None,
    topic_id: Optional[int] = None,
    parse_mode: Optional[str] = None,
    gif_id: Optional[Union[int, str]] = None,
    sticker_id: Optional[Union[int, str]] = None,
    sticker_pack: Optional[str] = None,
    sticker_index: Optional[int] = None,
    read_first: bool = True,
    silent: bool = False,
    ctx: Optional[Context] = None,
    account: Optional[str] = None,
) -> str:
    """
    Send one message the way a person does. The account goes online, opens and reads the chat,
    then shows the status that fits ("typing", "recording a voice message", "sending a video",
    "choosing a sticker") for as long as a person needs, sends, and goes offline a little later.
    Use it for personal chats; use send_message where speed matters (bots, reports, channels).

    One call is one message and lasts as long as a person needs: about 0.22 s a letter, but
    never longer than the server's tool timeout allows (about 40 s by default). For several
    messages, call it again after each result, never in parallel. Do not add your own pauses
    or send_typing. If the call fails or times out, check the chat before you send again.

    Args:
        chat_id: The ID or username of the chat.
        kind: text, voice (.ogg/.opus), round (square MP4, up to 60 s), photo, video, file,
            sticker or gif.
        text: The message, or the caption of a photo, video or file.
        file_path: The file to send, under the allowed roots.
        reply_to: ID of the message to answer.
        topic_id: Forum topic ID (from list_topics).
        parse_mode: As in send_message.
        gif_id: From get_gif_search.
        sticker_id: document_id of a sticker; or use sticker_pack with sticker_index.
        read_first: Mark the unread messages of the chat read and take the time to read them
            (default True). False leaves them unread.
        silent: Send without a notification sound.
    """
    try:
        pace = _Pace(ctx)
        sticker = sticker_id is not None or sticker_pack is not None or sticker_index is not None
        if error := _argument_error(kind, text, file_path, gif_id, sticker, reply_to, topic_id):
            return error
        cl = get_client(account)
        recording = uploading = 0.0
        if file_path:
            path, error = await _resolve_readable_file_path(
                raw_path=file_path, ctx=ctx, tool_name="send_like_human"
            )
            if error:
                return error
            uploading = path.stat().st_size / UPLOAD_BYTES_PER_SECOND
            pace.keep(uploading)
            recording, error = await _file_facts(kind, path)
            if error:
                return error
        entity, peer, refusal = await _peer(chat_id, cl, "send_like_human")
        if refusal:
            return refusal

        target = reply_to or topic_id
        common = {"chat_id": chat_id, "account": account, "silent": silent}
        shown = ["online"]

        def status(name, seconds):
            shown.append(f"{name} {seconds:.0f}s")
            return _status(cl, peer, topic_id, name, expected=seconds)

        async with _only_one(cl, peer, topic_id) as free:
            if not free:
                return _BUSY
            async with _online(cl):
                if read_first and topic_id is None:
                    if seconds := await _read_chat(cl, entity, peer):
                        seconds = min(seconds, READ_MAX_SECONDS, pace.left() / 4)
                        shown.append(f"read {seconds:.0f}s")
                        await pace.wait(seconds)

                if kind == "text":
                    await pace.wait(random.uniform(0.5, 2))
                    letters = re.sub(r"<[^>]+>", "", text) if parse_mode else text
                    *stretches, last = _typing_stretches(letters or text, pace.left())
                    for seconds in stretches:
                        async with status("typing", seconds):
                            await pace.wait(seconds)
                        await pace.wait(random.uniform(2, 5))
                    async with status("typing", last):
                        await pace.wait(last)
                        result = await _messages.send_message(
                            message=text, parse_mode=parse_mode, reply_to=target, **common
                        )
                elif kind == "sticker":
                    seconds = random.uniform(2, 6)
                    async with status("choosing_sticker", seconds):
                        await pace.wait(seconds)
                        result = await _stickers.send_sticker(
                            file_path=file_path,
                            pack=sticker_pack,
                            index=sticker_index,
                            document_id=sticker_id,
                            topic_id=target,
                            ctx=ctx,
                            **common,
                        )
                elif kind == "gif":  # Telegram has no status for looking for a GIF
                    await pace.wait(random.uniform(2, 6))
                    result = await _media.send_gif(gif_id=gif_id, topic_id=target, **common)
                else:
                    await pace.wait(random.uniform(1, 3))
                    if recording:
                        seconds = min(recording, pace.left())
                        async with status(f"recording_{kind}", seconds):
                            await pace.wait(seconds)
                    elif text:  # the caption is written before the upload starts, unseen
                        await pace.wait(sum(_typing_stretches(text, pace.left())))
                    async with status(f"sending_{kind}", uploading):
                        await pace.wait(1)  # the upload itself takes the rest
                        if kind == "voice":
                            result = await _media.send_voice(
                                file_path=file_path, topic_id=target, ctx=ctx, **common
                            )
                        elif kind == "round":
                            result = await _send_round(
                                cl, entity, chat_id, file_path, target, silent, ctx
                            )
                        else:
                            result = await _media.send_file(
                                file_path=file_path,
                                caption=text,
                                topic_id=target,
                                force_document=kind == "file",
                                parse_mode=parse_mode,
                                ctx=ctx,
                                **common,
                            )
        return f"{result}\nShown before it: {', '.join(shown)}."
    except _CallerLeft:
        return "Nothing was sent: the client ended the call before the message was ready."
    except Exception as e:
        return log_and_format_error("send_like_human", e, chat_id=chat_id, kind=kind)


__all__ = ["show_chat_status", "send_like_human"]
