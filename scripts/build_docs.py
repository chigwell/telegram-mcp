"""Build the guides and reference from the MCP tool registry in this checkout."""

import argparse
import asyncio
from inspect import cleandoc
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


async def tool_metadata() -> list[dict[str, Any]]:
    for key in list(os.environ):
        if key.startswith("TELEGRAM_"):
            del os.environ[key]
    os.environ.update(
        PYTHON_DOTENV_DISABLED="1",
        TELEGRAM_API_ID="12345",
        TELEGRAM_API_HASH="docs-placeholder",
        TELEGRAM_SESSION_NAME=":memory:",
    )

    from telegram_mcp import runtime, tools  # noqa: F401 (registers the tools)

    registered = await runtime.mcp.list_tools()
    names = {tool.name for tool in registered}
    if not names or len(names) != len(registered):
        raise RuntimeError("Expected a nonempty MCP registry with unique tool names.")
    return [
        tool.model_dump(by_alias=True, exclude_none=True)
        for tool in sorted(registered, key=lambda tool: tool.name)
    ]


def cell(value: str) -> str:
    return " ".join(value.strip().splitlines()).replace("|", "&#124;")


def json_block(schema: dict[str, Any]) -> str:
    return "````json\n" + json.dumps(schema, indent=2, ensure_ascii=False) + "\n````"


def render_tool(tool: dict[str, Any]) -> str:
    name = tool["name"]
    schema = tool["inputSchema"]
    required = set(schema.get("required", []))
    sections = [
        f"# `{name}`",
        "[← All MCP tools](index.md)",
        cleandoc(tool.get("description", "")),
    ]

    annotations = tool.get("annotations", {})
    hints = (
        ("readOnlyHint", "Read-only"),
        ("destructiveHint", "Potentially destructive"),
        ("idempotentHint", "Idempotent"),
        ("openWorldHint", "Interacts with Telegram or another external service"),
    )
    labels = [label for key, label in hints if annotations.get(key) is True]
    if labels:
        sections.append(" · ".join(labels))

    if schema.get("properties"):
        rows = [
            "## Parameters",
            "",
            "| Name | Required | Default |",
            "| --- | --- | --- |",
        ]
        for parameter, details in schema["properties"].items():
            default = "—"
            if "default" in details:
                default = f"`{cell(json.dumps(details['default'], ensure_ascii=False))}`"
            rows.append(
                f"| `{parameter}` | {'Yes' if parameter in required else 'No'} | {default} |"
            )
        sections.append("\n".join(rows))

    sections.extend(["## Input schema", json_block(schema)])
    if "outputSchema" in tool:
        sections.extend(["## Output schema", json_block(tool["outputSchema"])])
    return "\n\n".join(sections) + "\n"


def write_reference(docs: Path, tools: list[dict[str, Any]], tag: str, commit: str) -> None:
    reference = docs / "reference"
    reference.mkdir()
    revision_url = f"https://github.com/chigwell/telegram-mcp/tree/{commit}"
    version = (
        f"[`{tag}`](https://github.com/chigwell/telegram-mcp/releases/tag/{tag})"
        if tag
        else "Development snapshot"
    )
    index = [
        "# MCP tools",
        "",
        f"{version} · [source `{commit[:7]}`]({revision_url}) · {len(tools)} tools",
        "",
        "[Download the MCP tool schemas](tools.json)",
        "",
    ]
    for tool in tools:
        name = tool["name"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ValueError(f"Unexpected MCP tool name: {name!r}")
        (reference / f"{name}.md").write_text(render_tool(tool), encoding="utf-8")
        description = cleandoc(tool.get("description", "")).partition("\n")[0]
        index.append(f"- [`{name}`]({name}.md) {description}")
    (reference / "index.md").write_text("\n".join(index) + "\n", encoding="utf-8")
    (reference / "tools.json").write_text(
        json.dumps({"tools": tools}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (docs / "release.json").write_text(
        json.dumps({"tag": tag, "commit": commit, "tool_count": len(tools)}) + "\n",
        encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default="", help="GitHub Release tag for the site.")
    args = parser.parse_args()
    if args.tag and not re.fullmatch(r"v\d+\.\d+\.\d+", args.tag):
        parser.error("--tag must have the form vMAJOR.MINOR.PATCH")

    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    tools = asyncio.run(tool_metadata())
    with TemporaryDirectory(prefix=".docs-build-", dir=ROOT) as temporary:
        staging = Path(temporary)
        shutil.copytree(ROOT / "docs", staging / "docs")
        shutil.copytree(ROOT / "docs_theme", staging / "docs_theme")
        shutil.copyfile(ROOT / "mkdocs.yml", staging / "mkdocs.yml")
        write_reference(staging / "docs", tools, args.tag, commit)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "mkdocs",
                "build",
                "--strict",
                "--config-file",
                str(staging / "mkdocs.yml"),
                "--site-dir",
                str(ROOT / "site"),
            ],
            cwd=ROOT,
            check=True,
        )


if __name__ == "__main__":
    main()
