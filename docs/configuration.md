# Configuration

Set options in `.env` at the repository root or in the environment of the MCP process. The [example environment file](https://github.com/chigwell/telegram-mcp/blob/main/.env.example) describes available variables.

## Separate server configurations

Set `TELEGRAM_ENV_FILE` in the server process environment to select a specific
UTF-8 environment file. For example, run each command in a separate terminal:

```sh
TELEGRAM_ENV_FILE=.env.personal uv run main.py
TELEGRAM_ENV_FILE=.env.work uv run main.py
```

Use an absolute path or a path relative to the process working directory.
The server reads `TELEGRAM_ENV_FILE` before loading dotenv, so setting it inside
`.env` has no effect. If the path is blank or the server cannot read the file
as UTF-8, startup stops. Leave the variable unset for normal `.env` discovery.

The selected file replaces implicit `.env` discovery. Existing process
environment variables still take precedence over values in the file, so clear
inherited Telegram variables when you need isolated configurations. With
`PYTHON_DOTENV_DISABLED` enabled, python-dotenv does not load file values;
the selected file must still be readable. Relative session names resolve against
the selected file's directory, including for sessions that do not yet exist.
Absolute session paths and `:memory:` remain unchanged.

For separate HTTP or SSE server processes, select a different environment file
for each process and configure a separate listening port for each one.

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
| `TELEGRAM_ALLOWED_FOLDERS` | Comma-separated folder IDs from `list_folders`. Chats added to those folders by name are allowed in addition to `TELEGRAM_ALLOWED_CHAT_IDS`, per account, and folder edits apply when Telegram reports them. Chat-type rules are not expanded, and a folder that hides muted, read or archived chats allows no chat. While set, chats outside both lists are refused. If reading folders fails, the next access check schedules a background retry. Until it succeeds, only explicitly allowed chats are available. |
| `TELEGRAM_ALLOWED_ROOTS` | Which directories file tools may access. |
| `TELEGRAM_DIALOG_METADATA` | Set to `1` to include message ID, timestamps, direction and sender ID in `list_chats` without fetching history or returning text. Explicit `include_last_message` values keep their usual behavior. Chats limited to specific topics never expose the unfiltered last message. |
| `TELEGRAM_LOCAL_STREAM_GRANT` | Absolute path to a private, short-lived grant for [local media transfers](#local-media-transfers). Leave unset to disable transfers. |
| `TELEGRAM_ALLOW_PRIVATE_WEBHOOKS` | Set to `1` to let MCP Events webhook callbacks target LAN/private hosts (plain `http` or `https` on any port). Off by default: callbacks must be public HTTPS on port 443. Only enable on trusted networks. |

The [tool reference](reference/index.md) lists the tools registered by the server. Your client sees the subset permitted by the server configuration.

## Mini Apps

`press_inline_button` returns a signed `web_app_url` for the browser.
Keep this URL private. If the result includes `web_app_query_id`, the
client that owns the browser must call `prolong_web_view` every 60 seconds
with the same account and bot chat. Pass the ID as a string in `query_id`.
Stop when the view closes or Telegram reports that it expired. Simple
keyboard Mini Apps do not need renewal.

`open_mini_app` opens an app from a bot and returns JSON with the same kind of
`web_app_url` and `web_app_query_id`, plus `bot_id` and `account_id`. Its
`source` is `main` (default), `menu`, `app` (with the `app` short name) or
`button` (with `button_text` or `button_index`). The `chat_id` is the bot.

For `app`, the server reads the app's details first. An app that the account has
not used yet is refused until the call has `confirm_first_use=true`. If the app
asks to let the bot send messages, that stays off unless the call has
`allow_write_access=true`. The result reports both sides as
`write_access_requested` and `write_access_allowed`.

## Local media transfers

Use a trusted local client and a server bound to loopback. Keep the grant in a
directory accessible only to the server's user. One grant authorizes either
a set of incoming message IDs or one outgoing document. Serialize access
to the grant file across clients and remove it when finished.

### Download a video or voice note

For a local importer, set `TELEGRAM_LOCAL_STREAM_GRANT` to an absolute path
outside every shared file root. Both transfer tools reject grants inside
server file roots. Regular file tools cannot target the grant even when
a client supplies a broader root. The importer atomically creates a private,
owner-only JSON file containing `account`, numeric `chat_id`, a list of
`message_ids` and an `expires` Unix timestamp at most one hour ahead. Remove
the file on exit. Without a grant the stream is disabled. Normal chat and
account restrictions still apply.

`prepare_media_stream` accepts a single incoming video or voice note from the
named private chat, up to 4 GiB. Each request checks both participants'
content protection settings, including on resume. Limit the importer to three
concurrent downloads and queue additional files before requesting a bearer.
Each bearer is valid for one use within 60 seconds.
Send `Authorization: Bearer <token>` in a local HTTP POST to `/media/stream`. Keep credentials out of URLs and logs. A new request for
the same message invalidates the previous bearer. Resume only if the
fingerprint still matches, using an offset aligned to the returned block size.
The client owns staging and verification. This transport never accepts a
filesystem destination or changes the limits of `download_media`.
If Telegram pauses an active stream, the response ends early. Keep the
partial file and respect the wait returned by `prepare_media_stream`
before resuming. A stream requested during a pause returns HTTP 429 with
`Retry-After` in seconds. Both local transfer tools report rate limits as MCP errors.

### Send an MP4 document

A local client can use the same private grant path for one outgoing document.
After approval, write an owner-only grant atomically with `action` set to
`send_document`, the exact `account`, positive numeric `chat_id`, canonical
absolute MP4 `path`, byte `size`, lowercase `sha256` and an `expires` Unix
timestamp at most 30 minutes ahead. The grant authorizes the named file even if it is outside normal file roots. The `send_file` extension policy still applies.
Call `send_local_document` with that account, chat ID and checksum over loopback.
For large files the server checks the account's Telegram upload limit
before consuming the grant. It then checks the file, uploads bounded batches on
the existing Telegram session, verifies the bytes again, sends the document
without a caption and reads the message back. The default 30-minute deadline
is specific to this tool. Explicit server timeout settings still apply.
Record a pending operation before calling. Only an MCP error with
`_meta["telegram_mcp/delivery"] == "not_sent"` confirms that the send did
not start. It permits a new explicit attempt. On a timeout, missing receipt
or any other error, keep the pending record and check the destination
before considering a retry. The ordinary file roots and limits are unchanged.
