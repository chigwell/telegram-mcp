"""edit_scheduled_message and send_scheduled_messages_now, offline with Telethon's real requests."""

from datetime import datetime, timedelta, timezone

import pytest
from telethon import errors
from telethon.tl import functions, types

from telegram_mcp import runtime
from telegram_mcp.tools import messages

PEER = types.InputPeerUser(22, 202)
NOW = datetime(2099, 5, 1, 12, 0, tzinfo=timezone.utc)
DUE = NOW + timedelta(hours=2)
NEW = NOW + timedelta(hours=5)


def _scheduled(message_id=7, date=DUE, text="old", **kwargs):
    return types.Message(
        id=message_id, peer_id=types.PeerUser(22), date=date, message=text, out=True, **kwargs
    )


def _updates(*updates):
    return types.Updates(list(updates), [], [], NOW, 1)


class RecordingClient:
    def __init__(self):
        self.requests = []
        self.queue = [_scheduled()]
        self.edit_result = None
        self.send_result = _updates()
        self.edit_error = None

    async def __call__(self, request):
        self.requests.append(request)
        bytes(request)  # Exercise the real SDK serializer, not a fake TL schema.
        if isinstance(request, functions.messages.GetScheduledMessagesRequest):
            found = [m for m in self.queue if m.id in request.id]
            return types.messages.Messages(found, [], [], [])
        if isinstance(request, functions.messages.EditMessageRequest):
            if self.edit_error:
                raise self.edit_error
            if self.edit_result is not None:
                return self.edit_result
            echoed = _scheduled(
                request.id, request.schedule_date, request.message or self.queue[0].message
            )
            return _updates(types.UpdateNewScheduledMessage(echoed))
        if isinstance(request, functions.messages.SendScheduledMessagesRequest):
            return self.send_result
        raise AssertionError(f"unexpected request {request!r}")

    def edits(self):
        return [r for r in self.requests if isinstance(r, functions.messages.EditMessageRequest)]


@pytest.fixture
def client(monkeypatch):
    client = RecordingClient()

    async def fake_ensure(cl=None):
        pass

    async def fake_resolve(chat_id, cl=None):
        assert cl is client
        return PEER

    monkeypatch.setattr(runtime, "clients", {"default": client})
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "ensure_connected", fake_ensure)
    monkeypatch.setattr(messages, "resolve_entity", fake_resolve)
    _clock(monkeypatch, NOW)
    return client


def _clock(monkeypatch, *times):
    """Make messages._utcnow return times in order, then keep the last one."""
    queue = list(times)
    monkeypatch.setattr(messages, "_utcnow", lambda: queue.pop(0) if len(queue) > 1 else queue[0])


# --- edit_scheduled_message ---------------------------------------------------


@pytest.mark.asyncio
async def test_text_edit_keeps_the_scheduled_time(client):
    result = await messages.edit_scheduled_message(22, 7, new_text="new")

    assert (
        result == f"Scheduled message 7 in chat 22 edited (text); scheduled for {DUE.isoformat()}."
    )
    lookup, edit = client.requests
    assert isinstance(lookup, functions.messages.GetScheduledMessagesRequest)
    assert lookup.peer is PEER and lookup.id == [7]
    assert isinstance(edit, functions.messages.EditMessageRequest)
    assert edit.peer is PEER and edit.id == 7
    assert edit.message == "new"
    # Without a schedule date Telegram would look the ID up among regular messages.
    assert edit.schedule_date == DUE


@pytest.mark.asyncio
async def test_reschedule_only_leaves_the_text_alone(client):
    result = await messages.edit_scheduled_message(22, 7, schedule_date=NEW.isoformat())

    assert (
        result == f"Scheduled message 7 in chat 22 edited (time); scheduled for {NEW.isoformat()}."
    )
    (edit,) = client.edits()
    assert edit.schedule_date == NEW
    assert edit.message is None and edit.entities is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "schedule_date", [NEW.isoformat(), int(NEW.timestamp()), NEW.replace(tzinfo=None).isoformat()]
)
async def test_text_and_time_in_one_edit(client, schedule_date):
    result = await messages.edit_scheduled_message(
        22, 7, new_text="new", schedule_date=schedule_date
    )

    assert result == (
        f"Scheduled message 7 in chat 22 edited (text and time); scheduled for {NEW.isoformat()}."
    )
    (edit,) = client.edits()
    assert edit.message == "new" and edit.schedule_date == NEW


@pytest.mark.asyncio
async def test_default_parse_mode_is_markdown(client):
    await messages.edit_scheduled_message(22, 7, new_text="**hi**")
    (edit,) = client.edits()
    assert edit.message == "hi"
    assert [type(e) for e in edit.entities] == [types.MessageEntityBold]


@pytest.mark.asyncio
async def test_html_parse_mode(client):
    await messages.edit_scheduled_message(22, 7, new_text="<i>hi</i>", parse_mode="html")
    (edit,) = client.edits()
    assert edit.message == "hi"
    assert [type(e) for e in edit.entities] == [types.MessageEntityItalic]


@pytest.mark.asyncio
async def test_plain_parse_mode_keeps_text_verbatim(client):
    await messages.edit_scheduled_message(22, 7, new_text="2 * 3 = **6**", parse_mode="plain")
    (edit,) = client.edits()
    assert edit.message == "2 * 3 = **6**"
    assert edit.entities is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["rich", "rich_html", "bbcode"])
async def test_unsupported_parse_mode_is_rejected_before_any_request(client, mode):
    result = await messages.edit_scheduled_message(22, 7, new_text="x", parse_mode=mode)
    assert result.startswith(f"parse_mode='{mode}' is not supported for scheduled messages.")
    assert client.requests == []


@pytest.mark.asyncio
async def test_nothing_to_change_is_rejected(client):
    result = await messages.edit_scheduled_message(22, 7)
    assert result == "Error: pass new_text, schedule_date or both. Nothing was changed."
    assert client.requests == []


@pytest.mark.asyncio
async def test_repeat_period_is_kept(client):
    client.queue = [_scheduled(schedule_repeat_period=86400)]
    await messages.edit_scheduled_message(22, 7, new_text="new")
    (edit,) = client.edits()
    assert edit.schedule_repeat_period == 86400


@pytest.mark.asyncio
async def test_unknown_id_is_never_edited(client):
    # The ID may name a regular message; it must not be edited as one.
    client.queue = []
    result = await messages.edit_scheduled_message(22, 7, new_text="new")
    assert result.startswith("Scheduled message 7 not found in chat 22")
    assert "Nothing was changed." in result
    assert client.edits() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("lead", [0.5, 5, 9.9])
async def test_new_time_too_close_is_rejected_before_any_request(client, monkeypatch, lead):
    _clock(monkeypatch, NEW - timedelta(seconds=lead))
    result = await messages.edit_scheduled_message(22, 7, schedule_date=NEW.isoformat())
    assert "at least 10 seconds in the future" in result
    assert "sends sooner dates immediately" in result
    assert result.endswith("Nothing was changed.")
    assert client.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule_date", ["not a date", (NOW - timedelta(minutes=1)).isoformat()])
async def test_invalid_or_past_time_is_rejected_before_any_request(client, schedule_date):
    result = await messages.edit_scheduled_message(22, 7, schedule_date=schedule_date)
    assert "schedule_date" in result
    assert client.requests == []


@pytest.mark.asyncio
async def test_new_time_ten_seconds_ahead_is_accepted(client, monkeypatch):
    _clock(monkeypatch, NEW - timedelta(seconds=10))
    client.queue = [_scheduled(date=NEW + timedelta(hours=1))]
    result = await messages.edit_scheduled_message(22, 7, schedule_date=NEW.isoformat())
    assert "edited (time)" in result
    assert client.edits()[0].schedule_date == NEW


@pytest.mark.asyncio
async def test_new_time_is_checked_again_just_before_the_edit(client, monkeypatch):
    # Fine when the call starts, too close once the message is looked up.
    _clock(monkeypatch, NEW - timedelta(minutes=5), NEW - timedelta(seconds=3))
    client.queue = [_scheduled(date=NEW + timedelta(hours=1))]
    result = await messages.edit_scheduled_message(22, 7, schedule_date=NEW.isoformat())
    assert "at least 10 seconds in the future" in result
    assert result.endswith("Nothing was changed.")
    assert client.edits() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("lead", [0, 5, 9.9])
@pytest.mark.parametrize("change", [{"new_text": "new"}, {"schedule_date": NEW.isoformat()}])
async def test_message_due_too_soon_is_not_edited(client, monkeypatch, lead, change):
    client.queue = [_scheduled(date=NOW + timedelta(seconds=lead))]
    result = await messages.edit_scheduled_message(22, 7, **change)
    assert result.startswith("Error: scheduled message 7 is due at")
    assert "it may be sent before the edit lands. Nothing was changed." in result
    assert client.edits() == []


@pytest.mark.asyncio
async def test_message_due_in_ten_seconds_is_edited(client):
    client.queue = [_scheduled(date=NOW + timedelta(seconds=10))]
    result = await messages.edit_scheduled_message(22, 7, new_text="new")
    assert "edited (text)" in result


@pytest.mark.asyncio
async def test_immediate_send_is_reported(client):
    client.edit_result = _updates(
        types.UpdateNewMessage(_scheduled(message_id=501, date=NOW), 1, 1)
    )
    result = await messages.edit_scheduled_message(22, 7, schedule_date=NEW.isoformat())
    assert result == (
        "Scheduled message 7 was sent immediately in chat 22 instead of staying scheduled. "
        "Sent message IDs: [501]."
    )


@pytest.mark.asyncio
async def test_reported_time_follows_telegram(client):
    # Telegram may round the date; the result names the one it stored.
    stored = NEW.replace(second=0) + timedelta(minutes=1)
    client.edit_result = _updates(types.UpdateNewScheduledMessage(_scheduled(date=stored)))
    result = await messages.edit_scheduled_message(22, 7, schedule_date=NEW.isoformat())
    assert result.endswith(f"scheduled for {stored.isoformat()}.")


@pytest.mark.asyncio
async def test_unchanged_edit_is_explained(client):
    client.edit_error = errors.MessageNotModifiedError(request=None)
    result = await messages.edit_scheduled_message(22, 7, new_text="old")
    assert result == (
        "Scheduled message 7 not modified: the new text and time are the same as the current ones."
    )


@pytest.mark.asyncio
async def test_telegram_error_is_formatted(client):
    client.edit_error = errors.ScheduleDateInvalidError(request=None)
    result = await messages.edit_scheduled_message(22, 7, schedule_date=NEW.isoformat())
    assert result.startswith("An error occurred (code: ")
    assert result.endswith("Telegram returned SCHEDULE_DATE_INVALID (ScheduleDateInvalidError).")


# --- send_scheduled_messages_now ----------------------------------------------


UNKNOWN_HINT = "check get_scheduled_messages and the chat history before retrying."


@pytest.mark.asyncio
async def test_send_now_reports_confirmed_sends(client):
    client.send_result = _updates(
        types.UpdateDeleteScheduledMessages(types.PeerUser(22), [7, 8], [501, 502])
    )
    result = await messages.send_scheduled_messages_now(22, [7, 8])

    assert result == (
        "Sent 2 of 2 scheduled message(s) in chat 22 now, as confirmed by Telegram. "
        'Sent message IDs (scheduled ID: sent ID): {"7": 501, "8": 502}.'
    )
    (request,) = client.requests
    assert isinstance(request, functions.messages.SendScheduledMessagesRequest)
    assert request.peer is PEER and request.id == [7, 8]


@pytest.mark.asyncio
async def test_send_now_confirmations_across_updates(client):
    client.send_result = _updates(
        types.UpdateDeleteScheduledMessages(types.PeerUser(22), [8], [502]),
        types.UpdateDeleteScheduledMessages(types.PeerUser(22), [7], [501]),
    )
    result = await messages.send_scheduled_messages_now(22, [7, 8])
    assert result.startswith("Sent 2 of 2 scheduled message(s)")
    assert '{"7": 501, "8": 502}' in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updates",
    [
        # Only one mapping returned.
        [types.UpdateDeleteScheduledMessages(types.PeerUser(22), [7], [501])],
        # Both removed from the queue, but a sent ID only for the first.
        [types.UpdateDeleteScheduledMessages(types.PeerUser(22), [7, 8], [501])],
        # The second removed with no sent ID at all.
        [
            types.UpdateDeleteScheduledMessages(types.PeerUser(22), [7], [501]),
            types.UpdateDeleteScheduledMessages(types.PeerUser(22), [8]),
        ],
    ],
)
async def test_send_now_partial_result_marks_the_rest_unknown(client, updates):
    client.send_result = _updates(*updates)
    result = await messages.send_scheduled_messages_now(22, [7, 8])
    assert result == (
        "Sent 1 of 2 scheduled message(s) in chat 22 now, as confirmed by Telegram. "
        'Sent message IDs (scheduled ID: sent ID): {"7": 501}. '
        f"Unknown: Telegram did not confirm scheduled IDs [8]; {UNKNOWN_HINT}"
    )


@pytest.mark.asyncio
async def test_send_now_ignores_mappings_for_ids_not_requested(client):
    client.send_result = _updates(
        types.UpdateDeleteScheduledMessages(types.PeerUser(22), [9], [509])
    )
    result = await messages.send_scheduled_messages_now(22, [7])
    assert result.startswith("Telegram confirmed no sends for scheduled message(s) [7]")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updates",
    [
        [],
        # Removed from the queue without a sent ID: not a confirmed send.
        [types.UpdateDeleteScheduledMessages(types.PeerUser(22), [7, 8])],
        [types.UpdateDeleteScheduledMessages(types.PeerUser(22), [7, 8], [])],
    ],
)
async def test_send_now_without_confirmations_reports_unknown(client, updates):
    client.send_result = _updates(*updates)
    result = await messages.send_scheduled_messages_now(22, [7, 8])
    assert result == (
        "Telegram confirmed no sends for scheduled message(s) [7, 8] in chat 22: "
        f"their status is unknown. {UNKNOWN_HINT[0].upper()}{UNKNOWN_HINT[1:]}"
    )
    assert "Sent" not in result


@pytest.mark.asyncio
async def test_send_now_empty_updates_object_reports_unknown(client):
    client.send_result = types.UpdatesTooLong()
    result = await messages.send_scheduled_messages_now(22, [7])
    assert result.startswith("Telegram confirmed no sends for scheduled message(s) [7]")


@pytest.mark.asyncio
async def test_send_now_duplicate_ids_are_counted_once(client):
    client.send_result = _updates(
        types.UpdateDeleteScheduledMessages(types.PeerUser(22), [7], [501])
    )
    result = await messages.send_scheduled_messages_now(22, [7, 7])
    assert result.startswith("Sent 1 of 1 scheduled message(s)")


@pytest.mark.asyncio
async def test_send_now_requires_ids(client):
    result = await messages.send_scheduled_messages_now(22, [])
    assert result == "message_ids must be a non-empty list."
    assert client.requests == []


# --- schemas ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_schemas():
    import main  # noqa: F401  (registers every tool)

    tools = {tool.name: tool for tool in await runtime.mcp.list_tools()}
    edit = tools["edit_scheduled_message"].inputSchema
    assert set(edit["required"]) == {"chat_id", "message_id"}
    for name in ["new_text", "schedule_date", "parse_mode"]:
        assert edit["properties"][name]["default"] is None
    send_now = tools["send_scheduled_messages_now"].inputSchema
    assert set(send_now["required"]) == {"chat_id", "message_ids"}
    for name in ["edit_scheduled_message", "send_scheduled_messages_now"]:
        assert tools[name].annotations.destructiveHint is True
