"""Offline contract tests for the RichMessage Markdown renderer."""

import re
from types import SimpleNamespace

import pytest
from telethon.tl import types as tl

from sanitize import MESSAGE_BODY_MAX_LENGTH
from telegram_mcp.rich_format import render_rich


def paragraph(value):
    return tl.PageBlockParagraph(tl.TextPlain(value))


def render(*blocks, part=False, partial=False, truncated=False, unsupported=()):
    rich = tl.RichMessage(blocks=list(blocks), photos=[], documents=[], part=part)
    result = render_rich(SimpleNamespace(message="", rich_message=rich))
    assert isinstance(result, dict)
    assert result["rich"] is True
    assert result["partial"] is partial
    assert result["truncated"] is truncated
    assert result["unsupported_blocks"] == list(unsupported)
    text = result["text"]
    assert isinstance(text, str)
    assert len(text) <= MESSAGE_BODY_MAX_LENGTH
    return text


@pytest.mark.parametrize("level", range(1, 7))
def test_heading_level(level):
    heading = getattr(tl, f"PageBlockHeading{level}")(tl.TextPlain("Итог"))
    text = render(heading)
    assert re.findall(r"(?m)^[ \t]*(#+)[ \t]+Итог\b", text) == ["#" * level]


def test_heading_and_eleven_distinct_items():
    labels = [f"item{i}" for i in range(1, 12)]
    items = [tl.PageListItemText(tl.TextPlain(label)) for label in labels]
    text = render(tl.PageBlockHeading1(tl.TextPlain("Plan")), tl.PageBlockList(items))
    assert text.lstrip().startswith("# Plan")
    assert re.findall(r"(?m)^[ \t]*[-+*][ \t]+(item\d+)\b", text) == labels


def test_details_nested_list_and_quote():
    child = tl.PageBlockList([tl.PageListItemText(tl.TextPlain("inner"))])
    outer = tl.PageBlockOrderedList([tl.PageListOrderedItemBlocks([paragraph("outer"), child])])
    quote = tl.PageBlockBlockquote(tl.TextPlain("quoted"), tl.TextEmpty())
    text = render(tl.PageBlockDetails([outer, quote], tl.TextPlain("Summary")))
    assert text.index("Summary") < text.index("outer") < text.index("inner") < text.index("quoted")
    assert re.search(r"(?m)^\s*\d+[.)][ \t]+outer", text)
    assert re.search(r"(?m)^[ \t]+[-+*][ \t]+inner", text)
    assert re.search(r"(?m)^\s*>[ \t]*quoted", text)


def table(label):
    headers = [tl.PageTableCell(header=True, text=tl.TextPlain(x)) for x in "ABC"]
    cells = [
        tl.PageTableCell(text=tl.TextPlain(label)),
        tl.PageTableCell(),
        tl.PageTableCell(text=tl.TextPlain("left|right\nnext")),
    ]
    return tl.PageBlockTable(tl.TextEmpty(), [tl.PageTableRow(headers), tl.PageTableRow(cells)])


def test_two_tables_preserve_empty_column_and_escape_cell_contents():
    text = render(table("first"), paragraph("between"), table("second"))
    assert text.index("first") < text.index("between") < text.index("second")
    for label in ("first", "second"):
        row = next(line for line in text.splitlines() if label in line)
        cells = re.split(r"(?<!\\)\|", row.strip().strip("|"))
        assert len(cells) == 3
        assert cells[0].strip() == label
        assert not cells[1].strip()
        assert re.search(r"left(?:\\\||&#124;|&vert;)right.*next", cells[2])


def test_merged_cell_signals_loss():
    cell = tl.PageTableCell(text=tl.TextPlain("merged"), colspan=2)
    block = tl.PageBlockTable(tl.TextEmpty(), [tl.PageTableRow([cell])])
    assert "merged" in render(block, partial=True)


def test_code_preserves_indentation_blank_lines_and_embedded_fence():
    code = "  first()\n\n\n    second()\n```\n  last()"
    text = render(tl.PageBlockPreformatted(tl.TextPlain(code), "python"))
    opening = re.search(r"(?m)^(`{4,}|~{3,})[ \t]*python[ \t]*$", text)
    assert opening and code in text
    assert text.index(code) > opening.start()
    assert text.split(code, 1)[1].strip().startswith(opening.group(1))


class PageBlockFuture(SimpleNamespace):
    pass


def test_unknown_blocks_keep_neighbors_and_deduplicate_in_encounter_order():
    future = PageBlockFuture(text=tl.TextPlain("visible"), private="DO_NOT_PRINT")
    text = render(
        paragraph("before"),
        tl.PageBlockUnsupported(),
        future,
        tl.PageBlockUnsupported(),
        paragraph("after"),
        partial=True,
        unsupported=("PageBlockUnsupported", "PageBlockFuture"),
    )
    assert "DO_NOT_PRINT" not in text
    assert re.findall(r"before|after|visible|\[unsupported: (?:PageBlock\w+)\]", text) == [
        "before",
        "[unsupported: PageBlockUnsupported]",
        "[unsupported: PageBlockFuture]",
        "visible",
        "[unsupported: PageBlockUnsupported]",
        "after",
    ]


def test_only_unknown_block_still_has_visible_output():
    text = render(tl.PageBlockUnsupported(), partial=True, unsupported=("PageBlockUnsupported",))
    assert "[unsupported: PageBlockUnsupported]" in text


def test_input_part_is_not_server_truncation():
    assert "fragment" in render(paragraph("fragment"), part=True, partial=True)


@pytest.mark.parametrize("size", [MESSAGE_BODY_MAX_LENGTH + n for n in (-1, 0, 1)])
def test_body_budget(size):
    value = "x" * size
    over = size > MESSAGE_BODY_MAX_LENGTH
    text = render(paragraph(value), partial=over, truncated=over)
    if over:
        assert text.startswith("xxx")
    else:
        assert text == value


def test_markup_counts_towards_budget():
    block = tl.PageBlockHeading2(tl.TextPlain("x" * MESSAGE_BODY_MAX_LENGTH))
    assert "xxx" in render(block, partial=True, truncated=True)


@pytest.mark.parametrize("depth", [8, 64])
def test_nested_text_depth(depth):
    node = tl.TextPlain("leaf")
    for _ in range(depth):
        node = tl.TextConcat([node])
    over = depth > 32
    text = render(paragraph("start"), tl.PageBlockParagraph(node), partial=over, truncated=over)
    assert "start" in text
    assert ("leaf" in text) is not over


def test_node_budget_independent_of_character_budget():
    nodes = [tl.TextPlain("x") for _ in range(4096)] + [tl.TextPlain("unvisited")]
    block = tl.PageBlockParagraph(tl.TextConcat(nodes))
    text = render(block, partial=True, truncated=True)
    assert "x" in text and "unvisited" not in text
