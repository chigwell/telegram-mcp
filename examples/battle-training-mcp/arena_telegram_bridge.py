"""Zero-dependency Streamable HTTP MCP bridge: battle.training -> telegram-mcp.

Connects to https://api.battle.training/mcp, discovers arena tools and optional
leaderboard data, and formats a `send_message` tool invocation payload for
`chigwell/telegram-mcp`.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from typing import Any

DEFAULT_ARENA_MCP_URL = "https://api.battle.training/mcp"
MCP_PROTOCOL_VERSION = "2025-06-18"
MAX_TELEGRAM_TEXT_LEN = 3800


def parse_mcp_body(body_text: str, content_type: str = "") -> dict[str, Any]:
    """Parse a Streamable HTTP MCP response body (JSON or SSE data frames)."""
    trimmed = body_text.strip()
    if not trimmed:
        raise ValueError("Empty MCP response body")

    is_sse = "text/event-stream" in content_type or trimmed.startswith(("event:", "data:"))
    if is_sse:
        frames = [
            line[5:].strip()
            for line in trimmed.splitlines()
            if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]")
        ]
        if not frames:
            raise ValueError("SSE response contained no JSON data frames")
        return json.loads(frames[-1])

    return json.loads(trimmed)


class StreamableMcpClient:
    """Minimal stdlib Streamable HTTP MCP client supporting JSON and SSE."""

    def __init__(self, url: str = DEFAULT_ARENA_MCP_URL, timeout_s: float = 15.0) -> None:
        self.url = url
        self.timeout_s = timeout_s
        self.session_id: str | None = None
        self._next_id = 1

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send a single JSON-RPC 2.0 request to the MCP server."""
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id,
            "method": method,
            "params": params or {},
        }
        self._next_id += 1

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
            "User-Agent": "telegram-mcp-battle-training-example/1.0",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id

        req = urllib.request.Request(
            self.url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self.session_id = sid
            raw = resp.read().decode("utf-8", errors="replace")
            ctype = resp.headers.get("Content-Type", "")

        data = parse_mcp_body(raw, ctype)
        if data.get("error"):
            raise RuntimeError(f"MCP error on {method}: {data['error']}")
        return data.get("result", {})

    def initialize(self) -> dict[str, Any]:
        """Perform the MCP initialize handshake."""
        return self.rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "telegram-mcp-battle-bridge", "version": "1.0.0"},
            },
        )

    def list_tools(self) -> list[dict[str, Any]]:
        """List available tools exposed by the remote MCP server."""
        result = self.rpc("tools/list", {})
        tools = result.get("tools", [])
        return tools if isinstance(tools, list) else []

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Invoke a remote MCP tool by name."""
        return self.rpc("tools/call", {"name": name, "arguments": arguments or {}})


def extract_text_blocks(tool_result: dict[str, Any]) -> str:
    """Concatenate text content blocks returned by an MCP tools/call response."""
    blocks = tool_result.get("content", [])
    if not isinstance(blocks, list):
        return ""
    parts = [
        str(item.get("text", "")).strip()
        for item in blocks
        if isinstance(item, dict) and item.get("type") == "text" and item.get("text")
    ]
    return "\n".join(parts)


def format_telegram_digest(
    server_name: str,
    tools: list[dict[str, Any]],
    overview_snippet: str = "",
) -> str:
    """Format a compact Telegram-ready arena status digest."""
    tool_names = [str(t.get("name", "")) for t in tools if t.get("name")]
    preview = ", ".join(tool_names[:8])
    if len(tool_names) > 8:
        preview = f"{preview} (+{len(tool_names) - 8} more)"

    lines = [
        f"Battle Training MCP Digest ({server_name})",
        f"Endpoint: {DEFAULT_ARENA_MCP_URL}",
        f"Discovered tools ({len(tool_names)}): {preview or 'none'}",
    ]
    cleaned = " ".join(overview_snippet.split())
    if cleaned:
        lines.append(f"Brief: {cleaned[:320]}")

    text = "\n".join(lines)
    return text[:MAX_TELEGRAM_TEXT_LEN]


def build_telegram_mcp_call(chat_id: str | int, message: str) -> dict[str, Any]:
    """Build a JSON-RPC `tools/call` payload targeting telegram-mcp `send_message`."""
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "send_message",
            "arguments": {
                "chat_id": chat_id,
                "message": message[:MAX_TELEGRAM_TEXT_LEN],
            },
        },
    }


def collect_arena_digest(
    mcp_url: str = DEFAULT_ARENA_MCP_URL,
    chat_id: str | int = "me",
) -> dict[str, Any]:
    """Run MCP discovery against battle.training and build a telegram-mcp send_message call."""
    client = StreamableMcpClient(url=mcp_url)
    init = client.initialize()
    server_name = str(init.get("serverInfo", {}).get("name") or "battle.training")
    tools = client.list_tools()

    snippet = ""
    tool_names = {str(t.get("name", "")) for t in tools}
    if "get_started" in tool_names:
        snippet = extract_text_blocks(client.call_tool("get_started", {}))

    digest_text = format_telegram_digest(server_name, tools, snippet)
    return {
        "server_name": server_name,
        "tool_count": len(tools),
        "digest_text": digest_text,
        "telegram_mcp_request": build_telegram_mcp_call(chat_id, digest_text),
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for inspecting live battle.training MCP and previewing Telegram payloads."""
    parser = argparse.ArgumentParser(
        description="Fetch battle.training MCP digest and build a telegram-mcp send_message call."
    )
    parser.add_argument("--mcp-url", default=DEFAULT_ARENA_MCP_URL)
    parser.add_argument("--chat-id", default="me")
    parser.add_argument("--live", action="store_true", help="Query the remote MCP server.")
    args = parser.parse_args(argv)

    if not args.live:
        sample = format_telegram_digest(
            "battle.training",
            [{"name": "get_started"}, {"name": "get_rules"}, {"name": "create_bot"}],
            "Offline preview. Pass --live to query https://api.battle.training/mcp.",
        )
        print(json.dumps(build_telegram_mcp_call(args.chat_id, sample), indent=2))
        return 0

    result = collect_arena_digest(mcp_url=args.mcp_url, chat_id=args.chat_id)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
