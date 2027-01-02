# Send like a human

Two tools make the account behave like a person in the Telegram app.

| Tool | What it does |
| --- | --- |
| `send_like_human` | Sends one message with everything a person's app shows before it |
| `show_chat_status` | Shows one status for some seconds and sends nothing |

Use `send_like_human` in personal chats. Use `send_message`, `send_file` and the other plain tools where speed matters: bots, reports, channels.

## What the other side sees

1. The account goes online.
2. The unread messages become read. The tool then waits as long as a person needs to read them, or to listen to unread voice messages (up to 45 seconds).
3. The status that fits the message appears and stays until the message arrives.
4. The message arrives.
5. The account goes offline 15 to 40 seconds later, unless another message follows. Telegram holds back phone notifications while another session is online, so it does not stay online.

| `kind` | Status | How long |
| --- | --- | --- |
| `text` | typing | About 0.22 seconds a letter, a little different in every message and sentence. After about 20 seconds of typing the status stops for 2 to 5 seconds, as when a person thinks |
| `voice` | recording a voice message, then sending it | The length of the recording (5 seconds when ffmpeg is not installed) |
| `round` | recording a video message, then sending it | The length of the video, up to 60 seconds |
| `photo`, `video`, `file` | sending a photo, video or file | 1 second and the whole upload |
| `sticker` | choosing a sticker | 2 to 6 seconds |
| `gif` | none, Telegram has no status for it | 2 to 6 seconds |

```text
send_like_human(chat_id=123, text="I'll be there in an hour")
send_like_human(chat_id=123, kind="voice", file_path="answer.ogg", reply_to=456)
send_like_human(chat_id=123, kind="photo", file_path="cat.jpg", text="look")
send_like_human(chat_id=123, kind="sticker", sticker_pack="HotCherry", sticker_index=3)
show_chat_status(chat_id=123, status="choosing_location", seconds=4)
```

## Longer messages

All waiting ends 15 seconds before the server's tool timeout, and earlier for a large file, so the send itself still has time. With the default timeout of 55 seconds that leaves 40 seconds: enough for about 150 letters at normal speed. Longer texts are typed faster to fit.

To give long texts their natural time, raise both limits:

1. Set `TELEGRAM_TOOL_TIMEOUT_SECONDS=600` on the server. One message then takes up to 9 minutes: 30 seconds for 120 letters, 2 minutes for 500.
2. Set the tool timeout of your MCP client to 10 minutes or more.

## Rules

- One call is one message. For several messages, wait for each result and call again. A second call in the same chat at the same time is refused.
- If the client cancels the call or closes its HTTP request before the message is ready, nothing is sent. Look at the chat before you send again all the same: the client may have left at the very moment of sending.
- `read_first=False` leaves the unread messages unread. `TELEGRAM_READ_STATUS_CHAT_IDS` applies here too. Forum chats are never marked read by this tool.
- A status that Telegram refuses does not stop the message.
