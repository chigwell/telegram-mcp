# Safe refactoring of Telegram MCP

Make the message and folder tools easier to change without changing what clients
send, receive or see on disk. The first phase covers small edits within a single
module. Each pass can be reviewed and reverted on its own.

## Findings on `main` at `5373ae1`

- **Redundant condition.** In [messages.py](../telegram_mcp/tools/messages.py),
  `export_unread_messages` checks `unread_count` twice. The inner false case is
  unreachable because the loop requires a nonzero count and never reassigns it.
- **Duplicate paths.** Date chips repeat the UTF-16 calculation used by custom
  emoji. Both history exports also build nearly identical chat records and
  update the same counters, even though they page through messages differently.
- **Large modules.** `messages.py` spans 4,963 lines and mixes parsing, Telegram
  requests and file output. [runtime.py](../telegram_mcp/runtime.py) spans 3,638
  lines and exports even single-underscore names. Keep new helpers beside their
  callers. A module split would change the import surface.
- **Possible stale abstractions.** A repository search found no callers for
  `GLOBAL_RESOLVE_BACKOFF_THRESHOLD_SEC`, `UsernameResolveFloodWaitDeferredError`
  or `UsernameResolveRateLimitedError` in [rate_limiter.py](../telegram_mcp/floodgate/rate_limiter.py).
  External imports remain possible. Retain them. Also keep the unused `result`
  parameter on `_floodgate_settle`. [Event tests](../tests/test_message_events.py)
  replace that function with a three-argument callable.
- **Legacy patterns.** [main.py](../main.py) forwards patched configuration,
  [stickers.py](../telegram_mcp/tools/stickers.py) preserves old imports and
  [tool imports](../telegram_mcp/tools/__init__.py) register decorators. Keep
  these compatibility paths. Use built-in types such as `list[str]` for new
  local annotations without rewriting signatures that feed MCP schemas.

## Before changing code

On `5373ae1`, 318 tests passed across the nine files linked in the passes below,
[schema defaults](../tests/test_tool_schema_null_defaults.py) and
[side effect annotations](../tests/test_side_effect_annotations.py). This
baseline excludes the new cases proposed below and the rest of the suite.

1. Record the base SHA and run the tests linked to the pass on that revision.
   Add missing cases to the same test files first. Use fake clients and temporary
   files. The cases should pass on the original code and specify observable
   results, independent of any proposed helper.
2. Save the MCP catalog outside the checkout. Run
   `uv run --locked --no-dev --group docs python scripts/build_docs.py` on both
   revisions and compare `site/reference/tools.json`. The [builder](../scripts/build_docs.py)
   uses dummy credentials and sorts tools by name. Require identical names,
   descriptions, input and output schemas, defaults and annotations.
3. Use the cases below as the behavior spec. Attach the matching test results,
   any request traces and the catalog comparison to each pull request. Keep
   tool signatures, decorator order, Python exports and CLI targets unchanged.

## First phase

### 1. Remove the redundant unread check

**Today.** Zero unread messages means no history request. Otherwise the tool
fetches at most 100 messages per page and stops on a short or empty page or
when it has collected the unread count.

**Change.** Remove only the inner `unread_count and` guard. Keep the outer
loop, request arguments and early exits in place.

**Check.** Extend [unread export tests](../tests/test_export_unread_messages.py)
to assert the exact calls below and the exported message IDs in order. No case
should send a read receipt.

| Unread count | Messages available | Expected `(limit, add_offset)` calls |
| --- | --- | --- |
| 0 | 150 | None |
| 100 | 150 | `(100, 0)` |
| 101 | 150 | `(100, 0)`, `(1, 100)` |
| 101 | 7 | `(100, 0)` |
| 101 | 100 | `(100, 0)`, `(1, 100)` with an empty second page |

### 2. Reuse the UTF-16 length calculation

**Today.** Telegram entity positions count UTF-16 units. In `😀 13/09`, the
date starts at offset 3 and has length 5.

**Change.** Use the existing `_utf16_len` for both calculations in
`_date_entity`. Check [PR #367](https://github.com/chigwell/telegram-mcp/pull/367)
for overlap before starting. Skip this pass if the duplicate is gone.

**Check.** Run [date chip](../tests/test_date_chip.py) and
[custom emoji](../tests/test_send_custom_emojis.py) tests. Compare offsets,
lengths, date flags, entity order and overlap errors for send, reply and edit.

### 3. Separate folder limit formatting from account lookups

**Today.** In [folders.py](../telegram_mcp/tools/folders.py), an unknown account
tier yields null configuration keys. A known tier with missing configuration
keeps the keys but reports null limits.

**Change.** Extract only the conversion from `premium`, `available` and
`values` to the response dictionary in `_read_folder_limits`. Leave both
lookups, exception handling and server fallback in place.

**Check.** Run [folder organization](../tests/test_folder_organization.py) and
[folder limit](../tests/test_folder_limit.py) tests. Compare the full result
for both tiers, unknown tier and missing config. Verify the same update count
at the limit and that cancellation still propagates.

### 4. Isolate poll option normalization

**Today.** `create_poll` tries JSON first for bracketed input. If the input
remains a string, it splits on newlines if present, otherwise on commas.
Objects prefer the first non-null key in
the order `option`, `text`, `value`, `title`, `label`, then the first nonblank
value. Invalid options fail before sending.

**Change.** Extract a private helper for one option's text. Keep input parsing,
validation order, error reporting and request construction in the tool.

**Check.** Extend [poll tests](../tests/test_messages.py) with conflicting keys,
a blank preferred key, malformed JSON and mixed separators. Compare exact error
strings, zero sends on refusal, answer order and option bytes on success.

### 5. Share the final export bookkeeping

**Today.** Both exports store a record and count each completed chat once.
Unread exports include `unread_count_at_export`. History exports use `chat_title`.
Access checks run before resume checks.

**Change.** Share only record insertion and counter updates in a private
helper. Keep metadata construction, access checks, pagination and file writes
at their existing sites. Preserve the order of fields in the saved JSON.

**Check.** Use [shared output](../tests/test_export_shared_output.py),
[access](../tests/test_export_access.py), [history](../tests/test_export_chat_history.py)
and the unread tests from pass 1. Compare complete files and summaries at the
same output path for empty, resumed, aliased and denied chats. Verify that
denied and skipped chats trigger no history reads.

## Review and rollback

Run `uv run --locked pytest` with the linked test paths for each pass, then
`bash scripts/test_coverage.sh` and the repository's Black and Flake8 hooks.
The [80% coverage gate](../scripts/test_coverage.sh) covers only `main.py`,
`sanitize.py` and `runtime.py`. The focused tests cover the changed tools.
If a response, file, request trace or schema differs, stop and revert the
affected pass. Investigate any desired behavior change separately.

## Separate work

- Leave startup, session locks, connection retries and account routing for a
  later effort. First specify connection and cleanup order under partial failure.
- Treat an MCP major version change, Telethon upgrade or other dependency
  update as a migration with its own compatibility tests and lockfile review.
- Plan package splits, changes to registration or removal of import aliases
  separately. Check old import paths, console scripts and wheel contents before
  proposing any API change. New features such as date chips in captions need
  their own behavior spec.
