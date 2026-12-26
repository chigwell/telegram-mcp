"""Offline unit tests for examples/battle-training-mcp/arena_telegram_bridge.py."""

from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from arena_telegram_bridge import (
    build_telegram_mcp_call,
    collect_arena_digest,
    format_telegram_digest,
    parse_mcp_body,
)


class _MockMcpHandler(BaseHTTPRequestHandler):
    """Minimal Streamable HTTP MCP mock returning SSE for initialize and JSON for tools."""

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id", 1)

        if method == "initialize":
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2025-06-18",
                    "serverInfo": {"name": "mock-battle-arena", "version": "1.0"},
                },
            }
            sse = f"event: message\ndata: {json.dumps(resp)}\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Mcp-Session-Id", "sess-test-42")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)
            return

        if method == "tools/list":
            result = {
                "tools": [
                    {"name": "get_started", "description": "Arena quickstart"},
                    {"name": "get_rules", "description": "Season rules"},
                ]
            }
        elif method == "tools/call":
            result = {
                "content": [
                    {"type": "text", "text": "Season 3 tactical arena ready."},
                ]
            }
        else:
            result = {}

        raw = json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class ArenaTelegramBridgeTests(unittest.TestCase):
    """Verify SSE/JSON MCP parsing, digest formatting, and telegram-mcp payload shape."""

    def test_parse_mcp_body_json(self) -> None:
        parsed = parse_mcp_body('{"jsonrpc":"2.0","id":1,"result":{"ok":true}}')
        self.assertTrue(parsed["result"]["ok"])

    def test_parse_mcp_body_sse(self) -> None:
        sse = 'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":[]}}\n\n'
        parsed = parse_mcp_body(sse, "text/event-stream")
        self.assertEqual(parsed["result"]["tools"], [])

    def test_format_and_build_telegram_payload(self) -> None:
        digest = format_telegram_digest(
            "battle.training",
            [{"name": "get_started"}, {"name": "get_rules"}],
            "Live tactical arena",
        )
        self.assertIn("battle.training", digest)
        self.assertIn("get_started", digest)
        req = build_telegram_mcp_call("@arena_updates", digest)
        self.assertEqual(req["method"], "tools/call")
        self.assertEqual(req["params"]["name"], "send_message")
        self.assertEqual(req["params"]["arguments"]["chat_id"], "@arena_updates")

    def test_collect_arena_digest_against_local_mock(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), _MockMcpHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
            out = collect_arena_digest(mcp_url=url, chat_id=123456)
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(out["server_name"], "mock-battle-arena")
        self.assertEqual(out["tool_count"], 2)
        self.assertIn("Season 3 tactical arena ready.", out["digest_text"])
        self.assertEqual(
            out["telegram_mcp_request"]["params"]["arguments"]["chat_id"],
            123456,
        )


if __name__ == "__main__":
    unittest.main()
