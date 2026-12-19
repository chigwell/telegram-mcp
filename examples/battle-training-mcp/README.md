# Battle Training MCP + Telegram MCP Digest Example

Zero-dependency Python 3.11+ example that connects to the hosted
[battle.training](https://battle.training) Streamable HTTP MCP server
(`https://api.battle.training/mcp`), inspects available arena tools and
standings, formats a concise Telegram match digest, and builds a ready-to-send
`telegram-mcp` `send_message` tool call payload.

## What it demonstrates

1. **Streamable HTTP MCP client (`arena_telegram_bridge.py`)**: stdlib-only
   client supporting both `application/json` and `text/event-stream` (SSE) MCP
   responses with `Mcp-Session-Id` propagation.
2. **Telegram alert formatting**: turns live arena discovery and leaderboard
   snapshots into compact Telegram-safe markdown/text summaries ready for
   `telegram-mcp`'s `send_message` tool (`chat_id` + `message`).
3. **Deterministic offline tests (`test_arena_telegram_bridge.py`)**: local
   `http.server` mock covering JSON and SSE MCP responses, digest formatting,
   and `telegram-mcp` payload generation with zero external network calls.

## Usage

```bash
# Run offline unit tests (no credentials required)
python3 -m unittest examples/battle-training-mcp/test_arena_telegram_bridge.py -v

# Run live discovery against https://api.battle.training/mcp and preview the Telegram payload
python3 examples/battle-training-mcp/arena_telegram_bridge.py --live --chat-id @my_alerts_channel
```
