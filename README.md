<div align="center">
  <img src="https://capsule-render.vercel.app/api?type=waving&color=gradient&height=200&section=header&text=Telegram%20MCP%20Server&fontSize=50&fontAlignY=35&animation=fadeIn&fontColor=FFFFFF&descAlignY=55&descAlign=62" alt="Telegram MCP Server" width="100%" />
</div>

![MCP Badge](https://badge.mcpx.dev)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-green?style=flat-square)](https://opensource.org/licenses/Apache-2.0)
[![Python Lint & Format Check](https://github.com/chigwell/telegram-mcp/actions/workflows/python-lint-format.yml/badge.svg)](https://github.com/chigwell/telegram-mcp/actions/workflows/python-lint-format.yml)
[![Docker Build & Compose Validation](https://github.com/chigwell/telegram-mcp/actions/workflows/docker-build.yml/badge.svg)](https://github.com/chigwell/telegram-mcp/actions/workflows/docker-build.yml)

# Telegram MCP

Connect an MCP client to your Telegram account through Telethon. Search conversations, draft or send replies, inspect media, and manage chats, contacts, and folders.

[Quick start](#quick-start) · [Transports](#transports) · [Configuration](#configuration) · [Tools and workflows](#tools-and-workflows) · [Development](#development)

<details>
<summary>MCP in Action (3 screenshots)</summary>

![Using Telegram MCP in Claude](screenshots/1.png)

![Asking Claude to analyze chat history and send a reply](screenshots/2.png)

![Confirmation that the Telegram message was sent](screenshots/3.png)

</details>

## Quick start

Use Python 3.11+ and [uv](https://docs.astral.sh/uv/getting-started/installation/). Install from this repository. The `telegram-mcp` package on PyPI belongs to a different project.

```sh
git clone https://github.com/chigwell/telegram-mcp.git
cd telegram-mcp
uv sync
cp .env.example .env
```

Set `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` in `.env` using the credentials from [Telegram’s developer portal](https://my.telegram.org/apps). Run the session generator.

```sh
uv run telegram-mcp-generate-session
```

Leave the account label blank for a single account, choose QR or phone login, and let the generator save `TELEGRAM_SESSION_STRING` to `.env`. Keep the string private. Anyone holding it can use your account.

For Claude Desktop or Cursor, add this entry to the client’s MCP configuration, replacing the path with your checkout’s absolute path. Restart the client and call `list_accounts` to verify the connection.

```json
{
  "mcpServers": {
    "telegram": {
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/telegram-mcp", "run", "telegram-mcp"]
    }
  }
}
```

Claude Desktop also accepts a local extension bundle. Run `npx @anthropic-ai/mcpb pack . telegram-mcp.mcpb` in the checkout, then open the bundle in Claude Desktop and enter your credentials.

## Transports

| Transport | Start the server | Connect the client |
| --- | --- | --- |
| stdio (default) | The client launches `uv run telegram-mcp` | Use the local configuration above. |
| Streamable HTTP | `uv run telegram-mcp --transport http` | Point clients at `http://127.0.0.1:8765/mcp` to share one server. |
| Legacy SSE | `uv run telegram-mcp --transport sse` | Point an SSE client at `http://127.0.0.1:8765/sse`. |

For Codex, register the running HTTP server with `codex mcp add telegram --url http://127.0.0.1:8765/mcp`. For remote access, serve HTTPS through a reverse proxy, set `MCP_ALLOWED_HOSTS` to the public hostname and configure `TELEGRAM_MCP_HTTP_TOKEN`. Clients send the token in the `Authorization: Bearer <token>` header. See the [HTTP settings](.env.example) for token and browser-origin configuration.

**Docker.** With `.env` configured, make `./transcript_cache` writable by container UID 1000 and run `docker compose up -d --build`. The [Compose file](docker-compose.yml) publishes the same HTTP endpoint on loopback.

## Configuration

Set these options in `.env` or the server process environment. The [example environment file](.env.example) also covers proxies, device identity, file extensions, and transcription engines.

| Goal | Setting |
| --- | --- |
| Limit what clients can do | `TELEGRAM_EXPOSED_TOOLS=read-only` exposes tools marked read-only. `read-only+save_draft` also permits saving drafts. The default is `all`. |
| Limit chat access | Set `TELEGRAM_ALLOWED_CHAT_IDS` to comma-separated chat IDs or usernames. Use the signed IDs returned by the tools. A `chat_id:topic_id` entry restricts access to a forum topic. |
| Limit chat access by folder | Set `TELEGRAM_ALLOWED_FOLDERS` to comma-separated folder IDs from `list_folders`. Tools may then use the chats added to those folders by name, together with any `TELEGRAM_ALLOWED_CHAT_IDS`. Each account uses its own folders, and changes apply as soon as Telegram reports them. A folder that hides muted, read or archived chats allows no chat; chat-type rules such as "all groups" are not expanded. |
| Limit local file access | File tools use directories advertised by the MCP client, or server roots such as `TELEGRAM_ALLOWED_ROOTS` for clients without root support. To enforce only the configured server roots, also set `TELEGRAM_SERVER_ROOTS_ONLY=1`. |
| Use multiple accounts | Configure a session for each label, such as `TELEGRAM_SESSION_STRING_WORK`, then select it with `account="work"` on tools that accept an account. |

### Long-running servers

- **Persist update state.** Stop processes using the session and run `uv run telegram-mcp-migrate-session`. Set `TELEGRAM_SESSION_NAME` to the printed path and remove `TELEGRAM_SESSION_STRING`, which takes precedence. Keep the resulting `.session` file private.
- **Recover an idle connection.** `TELEGRAM_CONNECTION_CHECK_INTERVAL=60` checks each account every 60 seconds and reconnects when needed. Checks are off by default. The minimum positive interval is 30 seconds.
- **Catch up on missed messages.** `TELEGRAM_CATCH_UP_INTERVAL=120` separately asks Telegram for missed updates every two minutes. Periodic catch-up is off by default.
- **Trace event webhooks.** `TELEGRAM_MCP_LOG_LEVEL=INFO` logs one console line per webhook delivery attempt (delivered, retry, refused, skipped or exhausted) with a short subscription ID, the delivery ID and the HTTP status, never the callback URL or body. The console level defaults to `ERROR`; `mcp_errors.log` keeps only errors either way.

### ChatGPT and Dot event subscriptions

The `telegram.message.created` and `telegram.message.read` events can be exposed in a
ChatGPT-compatible webhook mode. Run a long-lived Streamable HTTP server with authenticated
`/mcp`, then set `TELEGRAM_MCP_CHATGPT_EVENTS=1`. This profile is off by default;
it leaves the regular tools and legacy event clients unchanged when disabled.

- Use an HTTPS endpoint with authentication the connecting plugin can provide.
  This server's webhook registry uses `TELEGRAM_MCP_HTTP_TOKEN` to bind subscriptions
  to an owner. Do not expose an unauthenticated endpoint or enable private callbacks
  for this integration.
- Persist `${XDG_STATE_HOME:-$HOME/.local/state}/telegram-mcp` on a private writable
  volume. The directory contains callback URLs and signing secrets. Use one
  server process per subscription store; the in-memory Telegram replay window
  itself does not survive a server restart.
- Rescan the MCP server in the ChatGPT plugin and subscribe to
  `telegram.message.created` or `telegram.message.read` with a specific `account` and `chat_id`.
  Outgoing messages are excluded by default, and webhook payloads contain only
  IDs and a timestamp, not message text.

ChatGPT does not support the draft's `gap` and `terminated` notices, so this mode reports
possible event loss through `events/subscribe`, which ChatGPT calls to refresh a subscription:

- After a server restart, a replay-buffer overflow or a terminated subscription, the next
  successful refresh returns `truncated: true`. Treat it as "events may be missing" and read
  the chat's recent messages to catch up. The flag repeats for 60 seconds in case a
  response is lost.
- If access to the account or chat is still revoked, the refresh returns an error instead.
- Subscriptions last at most 15 minutes before a refresh is due, which bounds how long a
  loss can stay unreported while the client keeps refreshing.
- A callback that still fails after all retries is logged, not reported as `truncated`.

See [MCP Events](https://developers.openai.com/plugins/build/mcp-events)
for ChatGPT's subscription and callback contract. Do not turn off a fallback
monitor until the configured plugin receives a real event.

## Tools and workflows

| Task | Where to start |
| --- | --- |
| Read conversations and prepare replies | [Summarize unread messages](skills/examples/summarize-latest-unread.md) · [Draft a reply](skills/examples/draft-replies-without-sending.md) |
| Find messages and recover context | [Search a chat](skills/examples/search-chat-and-summarize-context.md) · [Browse all workflows](skills/README.md) |
| Work with media and channels | [Replace a photo in place](https://docs.telegram-mcp.com/reference/edit_message_media/) · [Inspect a video](https://docs.telegram-mcp.com/reference/view_video/) · [Read channel statistics](https://docs.telegram-mcp.com/reference/get_channel_stats/) |
| View and save stories without marking them seen | [Browse the story feed](https://docs.telegram-mcp.com/reference/get_stories_feed/) · [List a peer's stories](https://docs.telegram-mcp.com/reference/list_stories/) · [Save a story](https://docs.telegram-mcp.com/reference/download_story/) |
| Report unwanted incoming chats | [Report spam](https://docs.telegram-mcp.com/reference/report_spam/) · [Delete chat history](https://docs.telegram-mcp.com/reference/delete_chat_history/) |
| Follow new messages | [Wait for events](https://docs.telegram-mcp.com/reference/wait_for_events/) · [Enable the incoming feed](https://docs.telegram-mcp.com/reference/enable_incoming_feed/) |
| Manage Telegram Business shortcuts | [List quick replies](https://docs.telegram-mcp.com/reference/get_quick_replies/) · [Create or edit a single-message shortcut](https://docs.telegram-mcp.com/reference/set_quick_reply/) |
| Open a Mini App | [Inspect buttons](https://docs.telegram-mcp.com/reference/list_inline_buttons/) · [Open the selected app](https://docs.telegram-mcp.com/reference/press_inline_button/) · [Open a bot's app directly](https://docs.telegram-mcp.com/reference/open_mini_app/) · [Keep the view active](https://docs.telegram-mcp.com/reference/prolong_web_view/) |
| Transfer large media over loopback HTTP | [Configure local transfers](docs/configuration.md#local-media-transfers) · [Stream an attachment](https://docs.telegram-mcp.com/reference/prepare_media_stream/) · [Send an MP4 document](https://docs.telegram-mcp.com/reference/send_local_document/) |

The [MCP tool reference](https://docs.telegram-mcp.com/reference/) lists every registered tool with its parameters and input schema.

### Background attachment downloads

For a regular attachment, call `start_media_download(chat_id, message_id)`
and poll `get_media_download(job_id=...)` with the same account and roots.
Repeat the start call to retry an interrupted job. Completed downloads are
reused after path and size checks. For private chats, the server checks both
participants' saving restrictions before transfer, before publishing the file
and before returning its path. If Telegram cannot confirm permission, the
server withholds the file or path. A later restriction does not delete an
already saved local copy.

The server keeps job records under
`downloads/.telegram-mcp-media-jobs` in the first allowed root. Use a private
root per server. Records and downloaded files remain until removed by the
operator. Run one worker per root. Jobs do not resume automatically on restart.

Two jobs can transfer concurrently. Documents of at least 1 MiB use up to
four simultaneous part requests shared by the jobs. The existing synchronous
`download_media` workflow is unchanged.

## Development

Install the Git hooks once with `uv run --locked pre-commit install`. Commits check staged Python files with the locked versions of Black and Flake8. Dockerfile and Compose edits run their own checks. To check the whole tree, run `uv run --locked pre-commit run --all-files`.

Every PR runs the full test suite and builds the Python distributions and Docker images. To run these checks locally:

```sh
bash scripts/test_coverage.sh
uv build && uv run --locked python scripts/check_wheel.py
docker compose --env-file .env.example config --no-env-resolution --quiet
docker build --target production .
docker build --target development .
```

The PR summary shows branch coverage for all shipped Python code. The 80% minimum applies to the combined coverage of `main.py`, `sanitize.py`, and `telegram_mcp/runtime.py`.

Security checks run Bandit on shipped code and compare locked dependencies against the PR base with Trivy. Only newly introduced Critical package advisories fail the dependency check. The built production image has a separate informational report because Docker resolves `requirements.txt` independently of `uv.lock`.

After the workflows are available on the default branch, require **Check Linting & Formatting**, **Pytest With Coverage**, **Build Docker Image (Multistage)** and **Security** in the main branch ruleset. Preserve the release deploy key bypass.

Build the searchable tool reference from the registered tools with `uv run --locked --no-dev --group docs python scripts/build_docs.py`.

[Tool implementations](telegram_mcp/tools/) · [Release history](https://github.com/chigwell/telegram-mcp/releases) · [Apache 2.0 license](LICENSE) · [Vendored Floodgate license](telegram_mcp/floodgate/rate_limiter.py)

## Star History

[![Star History Chart](https://star-history.dera.page/svg?repos=chigwell/telegram-mcp&type=Date)](https://star-history.dera.page/#chigwell/telegram-mcp&Date)

## Contributors

[![Telegram MCP contributors](https://contrib.rocks/image?repo=chigwell/telegram-mcp)](https://github.com/chigwell/telegram-mcp/graphs/contributors)
