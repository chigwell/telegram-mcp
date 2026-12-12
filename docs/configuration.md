# Configuration

Set options in `.env` at the repository root or in the environment of the MCP process. The [example environment file](https://github.com/chigwell/telegram-mcp/blob/main/.env.example) describes available variables.

## Transports

- **stdio** starts a local server process for the MCP client. This is the default transport.
- **Streamable HTTP** allows multiple clients to use a long-running server. Start it with `uv run telegram-mcp --transport http` and configure `TELEGRAM_MCP_HTTP_TOKEN` for clients connecting remotely.
- **SSE** supports clients that still use the legacy HTTP transport. Select it with `--transport sse`.

See the [transport configuration](https://github.com/chigwell/telegram-mcp#transports) for the endpoint and client setup.

## Tool and data access

| Variable | What it controls |
| --- | --- |
| `TELEGRAM_EXPOSED_TOOLS` | The set of tools available to the MCP client. Use `read-only` for a read-only tool set or specify an explicit allowlist. |
| `TELEGRAM_ALLOWED_CHAT_IDS` | Which chats tools may read or modify. |
| `TELEGRAM_ALLOWED_ROOTS` | Which directories file tools may access. |
| `TELEGRAM_ALLOW_PRIVATE_WEBHOOKS` | Set to `1` to let MCP Events webhook callbacks target LAN/private hosts (plain `http` or `https` on any port). Off by default: callbacks must be public HTTPS on port 443. Only enable on trusted networks. |

The [tool reference](reference/index.md) lists the tools registered by the server. Your client sees the subset permitted by the server configuration.
