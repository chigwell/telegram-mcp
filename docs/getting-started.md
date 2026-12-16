# Getting started

You need Python 3.11 or later, [uv](https://docs.astral.sh/uv/getting-started/installation/), and a Telegram account. Get your API ID and API hash from [Telegram's developer portal](https://my.telegram.org/apps).

## Install the server

```sh
git clone https://github.com/chigwell/telegram-mcp.git
cd telegram-mcp
uv sync
cp .env.example .env
```

Set `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` in `.env`. Generate a session string and add it as `TELEGRAM_SESSION_STRING`.

```sh
uv run telegram-mcp-generate-session
```

Keep the session string private. It grants access to your Telegram account.

## Connect an MCP client

For a local stdio client, configure the command and arguments below. Replace the directory with the absolute path to the checkout.

```json
{
  "mcpServers": {
    "telegram": {
      "command": "uv",
      "args": ["--directory", "/path/to/telegram-mcp", "run", "telegram-mcp"]
    }
  }
}
```

See the [repository README](https://github.com/chigwell/telegram-mcp#readme) for Claude Desktop extensions, Codex, Docker, and persistent sessions.
