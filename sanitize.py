"""
Sanitization utilities for telegram-mcp.

All user-controlled content (message text, display names, chat titles,
button labels, etc.) returned in MCP tool results MUST be sanitized
before inclusion. This prevents prompt injection attacks where malicious
Telegram content could manipulate the LLM consuming these tool results.

Defence strategy:
1. Structural boundary — tool results use JSON, so user content sits
   inside JSON string values and cannot be confused with field names
   or tool-level instructions.
2. Content sanitization (this module) — strips control characters,
   zero-width characters, and truncates excessively long content as
   defence-in-depth inside JSON values.
"""

import json
import re
import unicodedata
from datetime import datetime
from typing import Any, Dict, List, Optional

# Message bodies are read back by tools that already bound the result size, so
# the generic 4 KiB limit only cut long posts and hid the end of the message (#452).
# Keep it in one place so every read path agrees.
MESSAGE_BODY_MAX_LENGTH = 16384

# Zero-width and invisible Unicode characters that can be used to hide content
_INVISIBLE_CHARS = re.compile(
    "["
    "\u200b"  # zero width space
    "\u200c"  # zero width non-joiner
    "\u200d"  # zero width joiner
    "\u200e"  # left-to-right mark
    "\u200f"  # right-to-left mark
    "\u2028"  # line separator
    "\u2029"  # paragraph separator
    "\u202a-\u202e"  # bidi embedding/override
    "\u2060"  # word joiner
    "\u2061-\u2064"  # invisible operators
    "\ufeff"  # zero width no-break space / BOM
    "\ufff9-\ufffb"  # interlinear annotations
    "]"
)

# Three or more consecutive newlines → collapse to two
_EXCESSIVE_NEWLINES = re.compile(r"\n{3,}")


# Scripts whose words need U+200C (ZWNJ): Arabic/Persian and the Indic blocks.
_ZWNJ_SCRIPT_RANGES = ((0x0600, 0x08FF), (0x0900, 0x0DFF), (0xFB50, 0xFDFF), (0xFE70, 0xFEFF))


def _in_zwnj_script(ch: str) -> bool:
    return any(low <= ord(ch) <= high for low, high in _ZWNJ_SCRIPT_RANGES)


def _is_emoji_part(ch: str) -> bool:
    """A symbol that can sit next to a ZWJ inside an emoji sequence."""
    return (
        unicodedata.category(ch) == "So"
        or ch == "\ufe0f"  # emoji presentation selector
        or "\U0001f3fb" <= ch <= "\U0001f3ff"  # skin tone modifiers
    )


def _joiner_glues_text(text: str, index: int) -> bool:
    """True for a ZWJ/ZWNJ that is part of a word or emoji rather than a hidden character.

    A ZWJ between two emoji parts builds one composite emoji (family, flag, profession);
    a ZWJ/ZWNJ between two letters of a joining script (Persian, Hindi ...) is spelling.
    Anywhere else - e.g. between Latin letters, where it could split a word to hide it -
    they stay stripped.
    """
    if index == 0 or index + 1 >= len(text):
        return False
    before, after = text[index - 1], text[index + 1]
    if text[index] == "\u200d" and _is_emoji_part(before) and _is_emoji_part(after):
        return True
    return (
        _in_zwnj_script(before)
        and _in_zwnj_script(after)
        and unicodedata.category(before)[0] in "LM"
        and unicodedata.category(after)[0] in "LM"
    )


def _keep_character(text: str, index: int, ch: str, preserve_emoji: bool) -> bool:
    if ch in ("\u200c", "\u200d") and _joiner_glues_text(text, index):
        return True
    if unicodedata.category(ch) not in ("Cc", "Cf"):
        return not _INVISIBLE_CHARS.match(ch)
    return ch in ("\n", "\t") or (
        preserve_emoji and (ch == "\u200d" or "\U000e0020" <= ch <= "\U000e007f")
    )


def _visible_characters(text: str, preserve_emoji: bool) -> list[tuple[int, str]]:
    # Collapse excessive newlines exactly as _EXCESSIVE_NEWLINES would, but keep
    # each surviving newline paired with its raw index.
    collapsed = []
    run = 0
    for i, ch in enumerate(text):
        if not _keep_character(text, i, ch, preserve_emoji):
            continue
        if ch == "\n":
            run += 1
            if run > 2:
                continue
        else:
            run = 0
        collapsed.append((i, ch))

    # Strip leading/trailing whitespace exactly as str.strip() would.
    low, high = 0, len(collapsed)
    while low < high and collapsed[low][1].isspace():
        low += 1
    while high > low and collapsed[high - 1][1].isspace():
        high -= 1
    return collapsed[low:high]


def _utf16_offsets(length: int, visible: list[tuple[int, str]]) -> list[int]:
    offsets = [0] * (length + 1)
    seen = 0
    units = 0
    for boundary in range(length + 1):
        offsets[boundary] = units
        if seen < len(visible) and visible[seen][0] == boundary:
            ch = visible[seen][1]
            units += 2 if ord(ch) > 0xFFFF else 1
            seen += 1

    return offsets


def sanitize_user_content_with_offsets(
    text: Optional[str], max_length: int = 4096, *, preserve_emoji: bool = False
) -> tuple[str, List[int], int, bool]:
    """Sanitize text and map raw character boundaries onto the result.

    Returns ``(result, offsets, covered, truncated)``:

    - ``result`` is exactly what :func:`sanitize_user_content` returns.
    - ``offsets`` has ``len(text) + 1`` entries; ``offsets[i]`` is the boundary
      before raw character ``i`` measured in UTF-16 code units of ``result``
      (the unit Telegram entities count in). Boundaries whose character was
      dropped map to the next surviving boundary.
    - ``covered`` is the raw index one past the last character that survived
      sanitization, stripping and truncation. An entity ending beyond it lost
      part of its range to the sanitizer.
    - ``truncated`` says whether the length limit was hit and the marker added.

    Used to project Telegram entity ranges without shifting them: the raw text
    keeps its offsets, the emitted text may have fewer characters. The
    truncation marker itself is not addressable and is excluded from the map.
    """
    if not text:
        return "[empty]", [0], 0, False

    visible = _visible_characters(text, preserve_emoji)

    if not visible:
        return "[empty]", [0] * (len(text) + 1), 0, False

    truncated = len(visible) > max_length
    visible = visible[:max_length]
    covered = visible[-1][0] + 1 if visible else 0
    result = "".join(ch for _, ch in visible)
    if truncated:
        result += "... [truncated]"

    return result, _utf16_offsets(len(text), visible), covered, truncated


def sanitize_user_content(
    text: Optional[str], max_length: int = 4096, *, preserve_emoji: bool = False
) -> str:
    """Sanitize user-controlled text content before returning in tool results.

    - Returns "[empty]" for None / empty input
    - Strips Unicode control characters (Cc, Cf) except newline and tab
    - Strips zero-width / invisible characters, except a ZWJ inside an emoji sequence or a
      ZWNJ inside a word of a joining script, which would otherwise break the text
    - Collapses excessive consecutive newlines (>2) to 2
    - Truncates to max_length with a marker
    - With preserve_emoji, retains every ZWJ and subdivision-flag tag characters

    This does NOT attempt keyword-based injection detection (too brittle).
    The real defence is the structural JSON boundary in tool results.
    """
    result, _offsets, _covered, _truncated = sanitize_user_content_with_offsets(
        text, max_length=max_length, preserve_emoji=preserve_emoji
    )
    return result


def sanitize_name(text: Optional[str], max_length: int = 256) -> str:
    """Sanitize a display name (username, chat title, sender name).

    Names should be single-line, so whitespace controls are replaced by a space
    in addition to the standard sanitization: a tab would otherwise break the
    " | " field layout of a formatted line.
    """
    result = sanitize_user_content(text, max_length=max_length)
    # Names must be single-line
    result = result.replace("\n", " ").replace("\r", " ").replace("\t", " ")
    # Collapse multiple spaces that might result from newline replacement
    result = re.sub(r" {2,}", " ", result).strip()
    return result


def sanitize_dict(data: Any) -> Any:
    """Recursively sanitize all string and bytes values in a nested dict/list structure.

    Use this for raw Telegram API responses (e.g. to_dict()) where
    user-controlled content can appear at any nesting depth. Bytes are
    decoded (UTF-8, replacing errors) and sanitized as text, matching how
    they are later serialized to JSON. Tuples are walked too and come back as
    lists: they serialize to JSON arrays, so leaving them untouched would let a
    nested string skip sanitization entirely.
    """
    if isinstance(data, dict):
        return {k: sanitize_dict(v) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [sanitize_dict(item) for item in data]
    if isinstance(data, bytes):
        # Decode at the sanitization point: _json_default only decodes at
        # serialization time, which would let control bytes slip through raw.
        return sanitize_user_content(data.decode("utf-8", errors="replace"), max_length=4096)
    if isinstance(data, str):
        return sanitize_user_content(data, max_length=4096)
    return data


def _json_default(obj: Any) -> Any:
    """JSON serializer for objects not serializable by default json code."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    raise TypeError(f"Object of type {type(obj)} is not JSON serializable")


def format_tool_result(
    records: List[Dict[str, Any]],
    metadata: Optional[Dict[str, Any]] = None,
) -> str:
    """Format tool output as a JSON string.

    All tool functions that return user-controlled content should use
    this formatter. The JSON structure provides an unambiguous boundary
    between trusted field names and untrusted user-generated values.
    """
    payload: Dict[str, Any] = {"results": records}
    if metadata:
        payload.update(metadata)
    return json.dumps(payload, ensure_ascii=False, default=_json_default)
