"""Opt-in, offline RichMessage rendering. No Telegram requests or object dumps."""

import re
from sanitize import MESSAGE_BODY_MAX_LENGTH as LIMIT, sanitize_user_content

MAX_RESPONSE = 65536
MAX_NODES = 4096
MAX_DEPTH = 32
MARK = "[truncated]"


def response(lines):
    """Never return half a serialized line."""
    out = []
    size = 0
    for line in lines:
        size += len(line) + bool(out)
        if size > MAX_RESPONSE:
            note = "partial | truncated | Request fewer messages."
            size -= len(line) + bool(out)
            while out and size + 1 + len(note) > MAX_RESPONSE:
                size -= len(out.pop()) + bool(out)
            out.append(note)
            break
        out.append(line)
    return "\n".join(out)


def _fence(text, minimum):
    return "`" * max(minimum, 1 + max(map(len, re.findall("`+", text)), default=0))


class _Writer:
    def __init__(self):
        self.partial = False
        self.cut = False
        self.unknown = {}
        self.count = 0
        self.left = LIMIT

    def read(self, s):
        if not isinstance(s, str):
            self.partial = True
            return ""
        if len(s) > self.left:
            s = s[: self.left]
            self.cut = True
        self.left -= len(s)
        return s

    def children(self, seq, depth):
        for item in seq or ():
            if self.cut:
                break
            yield self.walk(item, depth + 1)

    def walk(self, n, d):
        if n is None or self.cut:
            return ""
        if d > MAX_DEPTH or self.count >= MAX_NODES:
            self.cut = True
            return ""
        self.count += 1
        kind = type(n).__name__
        try:
            value = self.format(n, kind, d)
        except (ValueError, TypeError, AttributeError, IndexError):
            value = self.unsupported(kind)
        if len(value) > LIMIT:
            self.cut = True
        return value[:LIMIT]

    def unsupported(self, kind):
        self.partial = True
        kind = re.sub("[^A-Za-z0-9_]", "_", kind[:64]) or "unknown"
        self.unknown[kind] = None
        return f"[unsupported: {kind}]"

    def format(self, n, k, d):
        def field(name):
            v = getattr(n, name, None)
            if isinstance(v, str):
                return self.read(v)
            if isinstance(v, (list, tuple)):
                return "\n".join(self.children(v, d))
            return self.walk(v, d + 1)

        def fields(*names):
            return "\n".join(filter(None, map(field, names)))

        if k == "TextEmpty":
            return ""
        if k == "TextPlain":
            return self.read(n.text)
        if k == "TextConcat":
            return "".join(self.children(n.texts, d))
        if k == "TextCustomEmoji":
            return field("alt")
        if k in ("TextMath", "PageBlockMath"):
            return field("source")
        if k in ("TextBold", "TextItalic", "TextStrike", "TextFixed"):
            body = field("text")
            sign = {"TextBold": "**", "TextItalic": "*", "TextStrike": "~~"}.get(k) or _fence(
                body, 1
            )
            return sign + body + sign
        if k == "TextUrl":
            body = field("text")
            url = field("url")
            if re.fullmatch(r"https?://[^\s<>]+", url):
                return f"[{body}](<{url}>)"
            return body + " " + self.unsupported(k)
        if re.fullmatch("PageBlockHeading[1-6]", k):
            return "#" * int(k[-1]) + " " + field("text")
        if k in (
            "PageBlockTitle",
            "PageBlockHeader",
            "PageBlockSubtitle",
            "PageBlockSubheader",
            "PageBlockParagraph",
            "PageBlockFooter",
            "PageBlockKicker",
        ):
            return field("text")
        if k == "PageBlockDivider":
            return "---"
        if k == "PageBlockAnchor":
            return field("name")
        if k == "PageBlockPreformatted":
            body = field("text")
            body = sanitize_user_content(body, max_length=LIMIT, preserve_layout=True)
            fence = _fence(body, 3)
            lang = re.sub("[^A-Za-z0-9_+.-]", "", (n.language or "")[:48])
            return f"{fence}{lang}\n{body}\n{fence}"
        if k in ("PageBlockList", "PageBlockOrderedList"):
            lines = []
            step = -1 if getattr(n, "reversed", False) else 1
            start = getattr(n, "start", None)
            if start is None:
                start = len(n.items) if step < 0 else 1
            for i, body in enumerate(self.children(n.items, d)):
                prefix = "- " if k == "PageBlockList" else f"{start+i*step}. "
                lines.append(prefix + body.replace("\n", "\n" + " " * len(prefix)))
            return "\n".join(lines)
        if k in (
            "PageListItemBlocks",
            "PageListOrderedItemBlocks",
            "PageListItemText",
            "PageListOrderedItemText",
        ):
            check = ("[x] " if n.checked else "[ ] ") if getattr(n, "checkbox", False) else ""
            return check + fields("text", "blocks")
        if k == "PageBlockDetails":
            return fields("title", "blocks")
        if k in ("PageBlockBlockquote", "PageBlockBlockquoteBlocks"):
            return "> " + fields("text", "blocks", "caption").replace("\n", "\n> ")
        if k == "PageBlockTable":
            title = field("title")
            rows = list(self.children(n.rows, d))
            if rows:
                rows.insert(
                    1, "| " + " | ".join(["---"] * min(MAX_NODES, len(n.rows[0].cells))) + " |"
                )
            return "\n".join(filter(None, [title, *rows]))
        if k == "PageTableRow":
            return "| " + " | ".join(self.children(n.cells, d)) + " |"
        if k == "PageTableCell":
            if (n.colspan or 1) > 1 or (n.rowspan or 1) > 1:
                self.partial = True
            return field("text").replace("|", r"\|").replace("\n", "<br>")
        if k in (
            "PageBlockPhoto",
            "PageBlockVideo",
            "PageBlockAudio",
            "PageBlockDocument",
            "PageBlockSlideshow",
            "PageBlockCollage",
            "PageBlockCover",
            "PageCaption",
        ):
            return fields("cover", "items", "caption", "text", "credit")
        marker = self.unsupported(k)
        return (
            marker
            + " "
            + fields(
                "title",
                "subtitle",
                "author",
                "text",
                "alt",
                "source",
                "caption",
                "credit",
                "blocks",
                "items",
                "old_text",
            )
        ).rstrip()


def render_rich(msg):
    writer = _Writer()
    rich = msg.rich_message
    body = "\n\n".join(filter(None, writer.children(rich.blocks, 0)))
    # Preserve whitespace inside code while retaining the shared character policy.
    body = sanitize_user_content(body, max_length=len(body) + 1, preserve_layout=True)
    if not body.strip():
        writer.partial = True
        body = "[no rich text]"
    if len(body) > LIMIT:
        writer.cut = True
    if writer.cut:
        # Avoid leaving an unterminated code fence in a shortened body.
        body = body.replace("`", "ˋ")[: LIMIT - len(MARK) - 1] + " " + MARK
    return dict(
        text=body,
        rich=True,
        partial=bool(writer.partial or writer.cut or getattr(rich, "part", False)),
        truncated=writer.cut,
        unsupported_blocks=list(writer.unknown),
    )
