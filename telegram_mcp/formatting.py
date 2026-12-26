"""Canonical Telegram message formatting for MCP message records.

Telegram reports message formatting as ``MessageEntity`` ranges counted in
UTF-16 code units on the text it sent. MCP sanitizes and truncates that text
before returning it, so raw offsets cannot be copied verbatim. This module
projects the entities onto the emitted text:

- entity types use the canonical Bot API names (``bold``, ``text_link``,
  ``custom_emoji``, ``expandable_blockquote``, ``date_time`` ...) because
  consumers of the MCP result speak Bot API, not MTProto;
- offsets and lengths are UTF-16 code units of the emitted string, the same
  counters the Bot API uses;
- metadata keeps the Telegram field names (``url``, ``language``, ``user_id``,
  ``document_id`` plus Bot API ``custom_emoji_id``, ``unix_time``,
  ``date_time_format``);
- anything that cannot be mapped (unknown type, range split by sanitization,
  range clipped by truncation, a surrogate-pair boundary) is reported, never
  silently shifted. The exposed text is always kept.

Full matrix and rationale: README "Message formatting and structure".
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence

from sanitize import sanitize_user_content, sanitize_user_content_with_offsets

# Telethon class name -> canonical Bot API MessageEntity type where Bot API
# defines one. ``MessageEntityBlockquote(collapsed=True)`` becomes
# ``expandable_blockquote`` at projection time; the names below are the only
# values the contract emits for these classes.
ENTITY_TYPES = {
    "MessageEntityBold": "bold",
    "MessageEntityItalic": "italic",
    "MessageEntityUnderline": "underline",
    "MessageEntityStrike": "strikethrough",
    "MessageEntitySpoiler": "spoiler",
    "MessageEntityCode": "code",
    "MessageEntityPre": "pre",
    "MessageEntityBlockquote": "blockquote",
    "MessageEntityTextUrl": "text_link",
    "MessageEntityMention": "mention",
    "MessageEntityMentionName": "text_mention",
    "MessageEntityHashtag": "hashtag",
    "MessageEntityCashtag": "cashtag",
    "MessageEntityBotCommand": "bot_command",
    "MessageEntityUrl": "url",
    "MessageEntityEmail": "email",
    "MessageEntityPhone": "phone_number",
    "MessageEntityCustomEmoji": "custom_emoji",
    "MessageEntityFormattedDate": "date_time",
    "MessageEntityBankCard": "bank_card_number",
    # MTProto-only edit markers (no Bot API entity): kept under their TL names.
    "MessageEntityDiffInsert": "diff_insert",
    "MessageEntityDiffDelete": "diff_delete",
    "MessageEntityDiffReplace": "diff_replace",
    "MessageEntityUnknown": "unknown",
}

# Bot API MessageEntity types, used by the schema test to catch a renamed or
# mistyped value (see README for the source).
BOT_API_ENTITY_TYPES = frozenset(
    {
        "mention",
        "hashtag",
        "cashtag",
        "bot_command",
        "url",
        "email",
        "phone_number",
        "bank_card_number",
        "ton_address",
        "bold",
        "italic",
        "underline",
        "strikethrough",
        "spoiler",
        "blockquote",
        "expandable_blockquote",
        "code",
        "pre",
        "text_link",
        "text_mention",
        "custom_emoji",
        "date_time",
    }
)

_CAMEL_BOUNDARY = re.compile(r"(?<!^)(?=[A-Z])")


def utf16_boundary(text: str, offset: int) -> Optional[int]:
    """Index of the character boundary at UTF-16 ``offset``, or None.

    None means the offset points inside a surrogate pair or outside the text;
    an entity with such a boundary cannot be projected without guessing.
    """
    if offset < 0:
        return None
    units = 0
    if offset == 0:
        return 0
    for index, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units == offset:
            return index + 1
        if units > offset:
            return None
    return None


def _class_name(entity) -> str:
    return type(entity).__name__


def _snake(name: str) -> str:
    return _CAMEL_BOUNDARY.sub("_", name).lower()


def entity_type(entity) -> tuple[str, bool]:
    """Canonical type of one entity and whether its class is in the matrix.

    A class Telegram adds after this Telethon build falls back to its TL name
    in snake_case (e.g. ``MessageEntityTonAddress`` -> ``ton_address``), which
    is the Bot API convention, but stays marked unverified.
    """
    name = _class_name(entity)
    if name == "MessageEntityUnknown":
        return "unknown", False
    mapped = ENTITY_TYPES.get(name)
    if mapped == "blockquote" and getattr(entity, "collapsed", False):
        return "expandable_blockquote", True
    if mapped is not None:
        return mapped, True
    suffix = name[len("MessageEntity") :] if name.startswith("MessageEntity") else name
    return _snake(suffix) or "unknown", False


def date_time_format(entity) -> tuple[str, bool]:
    """Bot API ``date_time_format`` from Telethon's format flags.

    Order follows the documented grammar ``r|w?[dD]?[tT]?``. Two formats of the
    same kind cannot both be represented; the long form wins and the conflict is
    reported instead of hidden.
    """
    if getattr(entity, "relative", False):
        return "r", not (
            getattr(entity, "day_of_week", False)
            or getattr(entity, "short_date", False)
            or getattr(entity, "long_date", False)
            or getattr(entity, "short_time", False)
            or getattr(entity, "long_time", False)
        )
    conflict = bool(getattr(entity, "short_date", False) and getattr(entity, "long_date", False))
    conflict = conflict or bool(
        getattr(entity, "short_time", False) and getattr(entity, "long_time", False)
    )
    parts = []
    if getattr(entity, "day_of_week", False):
        parts.append("w")
    if getattr(entity, "long_date", False):
        parts.append("D")
    elif getattr(entity, "short_date", False):
        parts.append("d")
    if getattr(entity, "long_time", False):
        parts.append("T")
    elif getattr(entity, "short_time", False):
        parts.append("t")
    return "".join(parts), not conflict


def _add_date_metadata(entity, meta, issues) -> None:
    date = getattr(entity, "date", None)
    if date is None:
        issues.append("date_time_missing_unix_time")
    else:
        if isinstance(date, datetime):
            meta["unix_time"] = int(date.timestamp())
        else:
            meta["unix_time"] = int(date)
    fmt, consistent = date_time_format(entity)
    meta["date_time_format"] = fmt
    if not consistent:
        issues.append("date_time_format_conflict")


def _add_unknown_metadata(entity, meta) -> None:
    # Preserve what a future entity carries instead of dropping it. Only
    # scalars are exposed; ranges are replaced by the projected ones.
    for field, value in getattr(entity, "__dict__", {}).items():
        if field in ("offset", "length") or value is None:
            continue
        if isinstance(value, str):
            meta.setdefault(field, sanitize_user_content(value))
        elif isinstance(value, (int, float, bool)):
            meta.setdefault(field, value)


def _entity_metadata(entity) -> tuple[Dict[str, Any], List[str]]:
    """Type-specific fields of one entity, in Telegram's own field names."""
    type_name, known = entity_type(entity)
    meta: Dict[str, Any] = {"type": type_name}
    issues: List[str] = []
    if not known:
        _add_unknown_metadata(entity, meta)
        return meta, ["unknown_entity_type:" + _class_name(entity)]

    if type_name in ("text_link", "diff_replace"):
        field = "url" if type_name == "text_link" else "old_text"
        value = getattr(entity, field, None)
        if value:
            meta[field] = value if type_name == "text_link" else sanitize_user_content(value)
    elif type_name == "pre":
        meta["language"] = getattr(entity, "language", "") or ""
    elif type_name == "text_mention":
        user_id = getattr(entity, "user_id", None)
        if user_id is not None:
            meta["user_id"] = int(user_id)
    elif type_name == "custom_emoji":
        document_id = getattr(entity, "document_id", None)
        if document_id is not None:
            value = str(document_id)
            # MTProto field and its Bot API alias; strings keep 64-bit ids exact.
            meta["document_id"] = value
            meta["custom_emoji_id"] = value
    elif type_name == "date_time":
        _add_date_metadata(entity, meta, issues)
    return meta, issues


def project_entities(
    entities: Iterable[Any],
    raw_text: str,
    offsets: Sequence[int],
    covered: int,
    *,
    truncated: bool = False,
) -> tuple[List[Dict[str, Any]], List[str]]:
    """Project Telegram entities onto the sanitized ``raw_text``.

    ``offsets``/``covered`` come from
    :func:`sanitize.sanitize_user_content_with_offsets` for the same raw text.
    Returns ``(projected, issues)``; ``issues`` is empty only when every
    entity addresses the emitted text exactly.
    """
    projected: List[Dict[str, Any]] = []
    issues: List[str] = []
    if truncated:
        issues.append("text_truncated")

    for entity in entities or []:
        try:
            start = int(getattr(entity, "offset"))
            length = int(getattr(entity, "length"))
        except (AttributeError, TypeError, ValueError):
            issues.append("invalid_entity_range")
            continue
        if start < 0 or length <= 0:
            issues.append("invalid_entity_range")
            continue
        end = start + length

        start_index = utf16_boundary(raw_text, start)
        end_index = utf16_boundary(raw_text, end)
        if start_index is None or end_index is None or end_index <= start_index:
            issues.append("invalid_entity_range")
            continue
        if end_index > covered:
            issues.append("entity_clipped")

        out_start = offsets[start_index]
        out_end = offsets[end_index]
        if out_end <= out_start:
            issues.append("entity_sanitized_away")
            continue

        # Remapping the start alone is lossless. A shorter UTF-16 span
        # means some characters inside the entity did not survive.
        if end_index <= covered and out_end - out_start < length:
            issues.append("entity_partially_sanitized")

        meta, meta_issues = _entity_metadata(entity)
        issues.extend(meta_issues)
        meta["offset"] = out_start
        meta["length"] = out_end - out_start
        projected.append(meta)

    projected.sort(key=lambda item: (item["offset"], -item["length"], item["type"]))
    return projected, list(dict.fromkeys(issues))


def message_entities(
    msg, raw_text: str, max_length: int = 4096
) -> tuple[str, List[Dict[str, Any]], Dict[str, Any]]:
    """Sanitize a message body and project its entities onto the result.

    Returns ``(text, projected_entities, fields)`` where ``fields`` is ready to
    merge into the message record: it carries ``entities`` when Telegram sent
    any, ``caption_entities`` for media captions (the caption is emitted as
    ``text``), and the explicit ``formatting_incomplete`` markers when needed.
    """
    text, offsets, covered, truncated = sanitize_user_content_with_offsets(raw_text, max_length)
    source = list(getattr(msg, "entities", None) or [])
    fields: Dict[str, Any] = {}
    if not source:
        return text, [], fields

    projected, issues = project_entities(source, raw_text, offsets, covered, truncated=truncated)
    fields["entities"] = projected
    if _body_is_caption(msg):
        # MCP has one emitted body; for media Telegram puts the caption there,
        # so the same ranges also describe the caption.
        fields["caption_entities"] = [dict(item) for item in projected]
    if issues:
        fields["formatting_incomplete"] = True
        fields["formatting_incomplete_reasons"] = issues[:8]
    return text, projected, fields


def _body_is_caption(msg) -> bool:
    """Whether the emitted body is a media caption rather than message text.

    A link preview is MessageMediaWebPage in Telethon, but it is not an
    attachment and its text is ordinary message text, not a caption.
    """
    if getattr(msg, "media", None) is None:
        return False
    return getattr(msg, "web_preview", None) is None
