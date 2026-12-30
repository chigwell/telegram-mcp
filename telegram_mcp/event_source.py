"""Shared MCP Events filters and bounded reads of the existing Telegram event log."""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, timezone

EVENT_NAME = "telegram.message.created"
READ_EVENT_NAME = "telegram.message.read"
EVENT_NAMES = (EVENT_NAME, READ_EVENT_NAME)
_FLAGS = {EVENT_NAME: "include_outgoing", READ_EVENT_NAME: "include_own_reads"}

_CURSOR_PREFIX = "v1."
_CURSOR_PATTERN = re.compile(re.escape(_CURSOR_PREFIX) + r"([0-9a-f]{16})\.([0-9]{1,20})")


class EventError(Exception):
    def __init__(self, message, code=-32602, reason=None, data=None):
        super().__init__(message)
        self.code = code
        self.reason = reason
        self.data = data if data is not None else ({"reason": reason} if reason else None)


def utc_timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def check_event_name(name):
    """Return a known event name, or raise the protocol's unknown-event error."""
    if not isinstance(name, str):
        raise EventError("Select an event name.")
    if name not in EVENT_NAMES:
        raise EventError("Unknown event name.", -32023, data={"kind": "event"})
    return name


def event_definitions(delivery=("poll", "push")):
    return [event_definition(delivery), read_event_definition(delivery)]


def read_event_definition(delivery=("poll", "push")):
    definition = event_definition(delivery, READ_EVENT_NAME)
    definition["description"] = (
        "Read markers in a selected Telegram chat, or explicitly all chats of one "
        "account: by default, the other side has read your messages up to max_id. "
        "With include_own_reads, also your own reads from other devices "
        "(outgoing=false). In groups, any member's read moves the marker."
    )
    definition["payloadSchema"] = {
        "type": "object",
        "properties": {
            "account": {"type": "string"},
            "chat_id": {"type": "integer"},
            "max_id": {"type": "integer"},
            "outgoing": {"type": "boolean"},
            "timestamp": {"type": "string", "format": "date-time"},
        },
        "required": ["account", "chat_id", "max_id", "outgoing", "timestamp"],
        "additionalProperties": False,
    }
    return definition


def event_definition(delivery=("poll", "push"), name=EVENT_NAME):
    return {
        "name": name,
        "description": (
            "New message metadata in a selected Telegram chat, "
            "or explicitly all chats of one account."
        ),
        "delivery": list(delivery),
        "inputSchema": {
            "type": "object",
            "oneOf": [
                {
                    "type": "object",
                    "properties": {
                        **_common_properties(name),
                        "chat_id": {
                            "type": ["integer", "string"],
                            "description": "Chat ID, username or saved alias.",
                        },
                        "all_chats": {"const": False, "default": False},
                    },
                    "required": ["chat_id"],
                    "additionalProperties": False,
                },
                {
                    "type": "object",
                    "properties": {
                        **_common_properties(name),
                        "all_chats": {
                            "const": True,
                            "description": "Explicitly monitor all allowed chats of this account.",
                        },
                    },
                    "required": ["all_chats"],
                    "additionalProperties": False,
                },
            ],
        },
        "payloadSchema": {
            "type": "object",
            "properties": {
                "account": {"type": "string"},
                "chat_id": {"type": "integer"},
                "message_id": {"type": "integer"},
                "timestamp": {"type": "string", "format": "date-time"},
            },
            "required": ["account", "chat_id", "message_id", "timestamp"],
            "additionalProperties": False,
        },
    }


def _common_properties(name=EVENT_NAME):
    return {
        "account": {
            "type": "string",
            "description": "Account label; required with multiple accounts.",
        },
        _FLAGS[name]: {"type": "boolean", "default": False},
    }


async def normalize_arguments(arguments, *, resolve=True, name=EVENT_NAME):
    from telegram_mcp import runtime as rt
    from telegram_mcp.account_labels import canonical_account_label

    flag = _FLAGS[name]
    if not isinstance(arguments, dict) or set(arguments) - {
        "account",
        "chat_id",
        "all_chats",
        flag,
    }:
        raise EventError("Invalid event arguments.")
    args = dict(arguments)
    if any(type(args.get(key, False)) is not bool for key in ("all_chats", flag)):
        raise EventError(f"all_chats and {flag} must be booleans.")
    account = args.get("account")
    if resolve and account is None and len(rt.clients) == 1:
        account = next(iter(rt.clients))
    if account is not None and not isinstance(account, str):
        raise EventError("account must be a label.")
    args["account"] = canonical_account_label(account) if account is not None else None
    if resolve and args["account"] not in rt.clients:
        raise EventError("Select a configured account label.")
    args.setdefault("all_chats", False)
    args.setdefault(flag, False)
    if name != EVENT_NAME:
        # Stored subscriptions without _event predate read events: they follow messages.
        args["_event"] = name
    if args["all_chats"]:
        if "chat_id" in args:
            raise EventError("Choose chat_id or all_chats, not both.")
    else:
        chat_id = args.get("chat_id")
        if (
            isinstance(chat_id, bool)
            or not isinstance(chat_id, (int, str))
            or not str(chat_id).strip()
        ):
            raise EventError("Select chat_id, or explicitly set all_chats=true.")
        if not resolve:
            return args
        args["chat_id"], username = await _resolve_chat(chat_id, args["account"])
        args["_chat_username"] = username
    return args


async def _resolve_chat(chat_id, account):
    from telegram_mcp import runtime as rt
    from telegram_mcp.tools import events

    entity = await rt.resolve_entity(rt.apply_alias(chat_id), rt.get_client(account))
    with rt.as_account(account):
        if not rt.is_chat_allowed(chat_id, entity):
            raise EventError("Chat access denied.", -32024)
    if events._chat_kind(entity) is None:
        raise EventError("Only private chats, groups and supergroups are supported.")
    return rt.get_marked_id(entity), getattr(entity, "username", None)


def event_allowed(args, record):
    from telegram_mcp import runtime as rt

    if args["account"] not in rt.clients:
        return False
    if record.get("account") != args["account"]:
        return False
    if not args["all_chats"] and record["chat_id"] != args["chat_id"]:
        return False
    reads = args.get("_event") == READ_EVENT_NAME
    if (record.get("type") == "read") != reads:
        return False
    if reads:
        if not record["outgoing"] and not args["include_own_reads"]:
            return False
    elif record.get("out") and not args["include_outgoing"]:
        return False
    chat = record.get("_chat")
    if chat is None and any(isinstance(x, str) for x in rt.get_blocked_chat_ids()):
        return False
    with rt.as_account(args["account"]):
        if not rt.is_chat_allowed(record["chat_id"], chat):
            return False
    topics = rt.get_allowed_topics(record["chat_id"], chat)
    if reads:
        # A chat-wide read marker would reveal activity outside the allowed topics.
        return topics is None
    return topics is None or record.get("topic") in topics


def log_event(record, position=None):
    """The protocol event for one log record, message or read marker."""
    if record.get("type") == "read":
        return read_event(record, position)
    return message_event(record, position)


def read_event(record, position=None):
    stamp = record.get("date") or utc_timestamp(time.time())
    direction = "outbox" if record["outgoing"] else "inbox"
    identity = f"{record['account']}:{record['chat_id']}:read:{direction}:{record['max_id']}"
    return {
        "eventId": "evt_" + hashlib.sha256(identity.encode()).hexdigest(),
        "name": READ_EVENT_NAME,
        "timestamp": stamp,
        "data": {
            "account": record["account"],
            "chat_id": record["chat_id"],
            "max_id": record["max_id"],
            "outgoing": record["outgoing"],
            "timestamp": stamp,
        },
        "cursor": position if position is not None else cursor(record["seq"]),
    }


def message_event(record, position=None):
    stamp = record.get("date") or utc_timestamp(time.time())
    identity = f"{record['account']}:{record['chat_id']}:{record['message_id']}"
    return {
        "eventId": "evt_" + hashlib.sha256(identity.encode()).hexdigest(),
        "name": EVENT_NAME,
        "timestamp": stamp,
        "data": {
            "account": record["account"],
            "chat_id": record["chat_id"],
            "message_id": record["message_id"],
            "timestamp": stamp,
        },
        "cursor": position if position is not None else cursor(record["seq"]),
    }


def cursor(seq):
    from telegram_mcp.tools import events

    return f"{_CURSOR_PREFIX}{events._event_boot}.{seq}"


def event_log(args=None):
    """The ring an event's records live in: read markers apart from messages."""
    from telegram_mcp.tools import events

    if args is not None and args.get("_event") == READ_EVENT_NAME:
        return events._read_log
    return events._event_log


def earliest_replay_position(event_log, head):
    """Return the position before the first supplied event, or head for an empty window."""
    return event_log[0]["seq"] - 1 if event_log else head


def position(value, args=None):
    """Null starts at head; a lost buffer restarts at its oldest retained position.

    The oldest position is that of the event's own ring (see event_log).
    """
    from telegram_mcp.tools import events

    if value is None:
        return events._event_seq, False
    match = _CURSOR_PATTERN.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise EventError("Invalid event cursor.")
    boot, number = match.groups()
    seq = int(number)
    head = events._event_seq
    records = event_log(args)
    earliest = earliest_replay_position(records, head)
    lost = bool(records and seq < records[0].get("_previous_seq", 0))
    if boot != events._event_boot or seq > head or lost:
        return earliest, True
    return seq, False


def replay_options(params):
    age = params.get("maxAgeMs")
    if age is not None and (type(age) is not int or age < 0):
        raise EventError("maxAgeMs must be a non-negative integer.")
    return age


def capture_replay_window(cursor_value=None, max_age=None):
    """Freeze the age filter for history only, leaving later events eligible."""
    from telegram_mcp.tools import events

    return {
        "max_age": max_age if cursor_value is not None else None,
        "replay_head": events._event_seq,
        "replay_time": time.time(),
    }


def read_page(args, after, limit=100, *, max_age=None, replay_head=None, replay_time=None):
    """Count matching occurrences, and never advance over an unread matching event."""
    from telegram_mcp.tools import events

    if type(limit) is not int or limit <= 0:
        raise EventError("maxEvents must be a positive integer.")
    limit = min(limit, 100)
    head = events._event_seq
    records = event_log(args)
    earliest = earliest_replay_position(records, head)
    gap = bool(records and after < records[0].get("_previous_seq", 0))
    if gap:
        after = earliest
    selected = []
    cutoff = (
        (time.time() if replay_time is None else replay_time) - max_age / 1000
        if max_age is not None
        else None
    )
    for record in records:
        seq = record["seq"]
        if seq <= after or seq > head:
            continue
        if event_allowed(args, record):
            expired = False
            if cutoff is not None and seq <= replay_head:
                stamp = datetime.fromisoformat(record["date"].replace("Z", "+00:00")).timestamp()
                expired = stamp < cutoff
            if expired:
                gap = True
            elif len(selected) == limit:
                return selected, after, gap, True
            else:
                selected.append(record)
        after = seq
    return selected, head, gap, False


def replay_start(args, after, **options):
    """Choose a safe replay boundary without advancing past an unread occurrence."""
    records, scanned, clipped, _ = read_page(args, after, **options)
    if clipped:
        return earliest_replay_position(records, scanned), True
    return after, False


def require_scope(args):
    """Recheck configured scope without reading Telegram history."""
    from telegram_mcp import runtime as rt

    if args["account"] not in rt.clients:
        raise EventError("Account access revoked.", -32024)
    if not args["all_chats"]:
        from types import SimpleNamespace

        identity = SimpleNamespace(username=args.get("_chat_username"))
        with rt.as_account(args["account"]):
            if not rt.is_chat_allowed(args["chat_id"], identity):
                raise EventError("Chat access revoked.", -32024)
