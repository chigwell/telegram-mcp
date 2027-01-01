"""Check the reference as Markdown without requiring MkDocs or a Telegram account."""

from html import unescape
import json
from pathlib import Path

from markdown_it import MarkdownIt
import pytest


@pytest.fixture
def builder(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import build_docs

    return build_docs


def test_reference_escapes_html_examples_and_displays_code(tmp_path, builder):
    docs = tmp_path / "docs"
    docs.mkdir()
    tool = {
        "name": "example",
        "description": (
            'Use <a href="...">text</a> and `<first_root>`, ``<x>`body` & more</x>`` '
            "or ```<z>```. A stray ` must not hide <b>tags</b>."
        ),
        "inputSchema": {"type": "object"},
    }
    commit = "1" * 40
    builder.write_reference(docs, [tool], "", commit)

    reference = docs / "reference"
    listing = (reference / "index.md").read_text(encoding="utf-8")
    assert f"https://github.com/chigwell/telegram-mcp/tree/{commit}" in listing
    assert "[`example`](example.md)" in listing
    markdown = MarkdownIt()
    for page in (listing, (reference / "example.md").read_text(encoding="utf-8")):
        assert '&lt;a href="..."&gt;text&lt;/a&gt; and `<first_root>`' in page
        html = markdown.render(page)
        assert "<code>&lt;first_root&gt;</code>" in html
        assert "<code>&lt;x&gt;`body` &amp; more&lt;/x&gt;</code>" in html
        assert "<code>&lt;z&gt;</code>" in html
        assert "&lt;b&gt;tags&lt;/b&gt;" in html
    assert json.loads((reference / "tools.json").read_text(encoding="utf-8"))["tools"] == [tool]


def test_tool_description_handles_incomplete_spans_and_paragraphs(builder):
    tool = {"description": "Use ``<a> &\n<b>`` then \\`<i>\\`.\n  \nThen `<j>`."}
    summary = MarkdownIt().render(builder.tool_description(tool, summary=True))
    assert "&lt;a&gt; &amp;" in summary
    assert unescape(summary).strip() == "<p>Use ``<a> &</p>"
    assert (
        builder.tool_description(tool)
        == "Use ``<a> &\n<b>`` then \\`&lt;i&gt;\\`.\n  \nThen `<j>`."
    )

    mismatch = builder.tool_description({"description": "Incomplete ``<b>`."})
    assert "`" not in mismatch
    assert unescape(mismatch) == "Incomplete ``<b>`."

    orphan = {"description": "A stray ` and <b>text</b>.\n  \nThen `<i>` and ``<first_root>``."}
    html = MarkdownIt().render(builder.tool_description(orphan))
    assert "&lt;b&gt;text&lt;/b&gt;" in html
    assert "<code>&lt;i&gt;</code> and <code>&lt;first_root&gt;</code>" in html
